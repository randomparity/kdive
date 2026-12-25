"""Read-only `systems.*` MCP handlers (ADR-0025, ADR-0070)."""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection, sql
from psycopg.rows import dict_row
from psycopg.sql import Composable
from psycopg_pool import AsyncConnectionPool

from kdive.db.repositories import SYSTEMS
from kdive.domain.capacity.state import RunState, SystemState
from kdive.domain.capture import capture_methods_for_arch
from kdive.domain.errors import CategorizedError, ErrorCategory, suppressed_detail
from kdive.domain.lifecycle.records import System
from kdive.domain.operations.jobs import Job
from kdive.domain.pcie import parse_match_spec
from kdive.jobs import queue
from kdive.log import bind_context
from kdive.mcp.responses import JsonValue, ToolResponse, validate_stored
from kdive.mcp.tools._common import DEFAULT_LIST_LIMIT, ConfigErrorReason, InvalidCursor
from kdive.mcp.tools._common import as_uuid as _as_uuid
from kdive.mcp.tools._common import clamp_list_limit as _clamp_list_limit
from kdive.mcp.tools._common import config_error_reason as _config_error_reason
from kdive.mcp.tools._common import decode_ts_uuid_cursor as _decode_ts_uuid_cursor
from kdive.mcp.tools._common import encode_ts_uuid_cursor as _encode_ts_uuid_cursor
from kdive.mcp.tools._common import invalid_cursor_error as _invalid_cursor_error
from kdive.mcp.tools._common import invalid_uuid_error as _invalid_uuid_error
from kdive.mcp.tools._common import not_found as _not_found
from kdive.mcp.tools._common import paginate as _paginate
from kdive.mcp.tools._common import project_filter as _project_filter
from kdive.mcp.tools.lifecycle._recovery import iso, provisioning_profile_summary
from kdive.mcp.tools.lifecycle.systems.conflict_evidence import (
    RESOLVE_CONFLICT_ACTION,
    read_conflict_evidence,
)
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import Role, require_role
from kdive.services.debug.sessions import active_session_ids_for_system
from kdive.services.effects import read_stalled_hold
from kdive.services.runs.steps import system_arch

_log = logging.getLogger(__name__)

CUSTOM_SHAPE_SENTINEL = "__custom__"
"""The ``shape`` filter value selecting full-custom Systems (``shape IS NULL``)."""

NO_JOB_SYSTEM_FAILURE_DETAIL = "System failed with no job recording a reason"
"""``detail`` for a ``failed`` System whose failing job recorded no reason (ADR-0454 §3).

Used when the attribution lookup ran and found no job, and — the commoner case — when the
attributed job carries an empty ``failure_context``. It is a **positive claim about a fact that
was checked**, so it is emitted only on a path that checked: the list path does not resolve a
failing job and must stay silent rather than assert this. Names the condition and no project,
host, or id, so it carries no resource-existence signal.
"""

UNREPORTABLE_JOB_SYSTEM_FAILURE_DETAIL = (
    "System failed for a reason this surface cannot report; read the System's jobs "
    "(`jobs.list` with this system_id) for the failing job"
)
"""``detail`` for a ``failed`` System whose job carried a no-leak category (ADR-0454 §2a).

Distinct from :data:`NO_JOB_SYSTEM_FAILURE_DETAIL` because a job *did* record a reason here — it
is simply not one the System envelope may repeat — so claiming none exists would be false and
would steer an agent away from the one place the verdict survives. Names no resource.
"""

ABANDONED_JOB_SYSTEM_FAILURE_DETAIL = (
    "System failed while its job was abandoned: the job's lease expired before it recorded a "
    "reason, so the original failure reason was not retained"
)
"""``detail`` for a ``failed`` System attributed to a lease-expired job (ADR-0454 §3).

``repair_abandoned_jobs`` dead-letters a zombie job with ``lease_expired`` and an untouched
(empty) ``failure_context``, so this is what a System failed by a worker that died — or whose
``queue.fail`` never landed — actually looks like. Saying so beats a bare ``lease_expired``,
which reads as a verdict on the System rather than on the bookkeeping. Resource-free.
"""

RECORDED_SYSTEM_FAILURE_DETAIL = (
    "System failed with the category shown, recorded on the System itself; no job retained a "
    "failure message for it, so there is no further reason to read"
)
"""``detail`` for a ``failed`` System reporting its **own** recorded category (ADR-0492 §3).

Neither job-shaped string is usable here. :data:`NO_JOB_SYSTEM_FAILURE_DETAIL` says no reason was
recorded and :data:`ABANDONED_JOB_SYSTEM_FAILURE_DETAIL` says the original reason was not
retained — both are false in the same envelope that reports the retained verdict, and the second
is exactly the shape #1562's headline case produces (a real category beside a `lease_expired`
job). What was actually lost is the redacted *message*, which lives only on the job, so that is
all this claims. Names no resource.
"""

_SYSTEM_FAILURE_DETAIL: dict[ErrorCategory, str] = {
    ErrorCategory.LEASE_EXPIRED: ABANDONED_JOB_SYSTEM_FAILURE_DETAIL,
}
"""Category-derived reasons for a ``failed`` System whose job recorded no message.

Only ``lease_expired`` earns its own string: it is the one category reachable *without* a
handler having written a reason (the reconciler stamps it), so it is the one whose bare form
would actively mislead. Every other category arrives from a handler that normally supplies a
message, and falls back to :data:`NO_JOB_SYSTEM_FAILURE_DETAIL`.
"""

FAILED_SYSTEM_RECOVERY_ACTIONS = ["allocations.release", "allocations.request"]
"""Recovery actions for a ``failed`` System (ADR-0454 §5, matching ADR-0149's guidance).

``SystemState.FAILED`` is terminal — its outbound transition set is empty — so there is no
System-scoped tool to retry with, whatever ``retryable`` says. The way forward is the one
``systems.provision`` already names on this System: release the allocation and request a fresh
one. Static and unfiltered, like the success path's list in the same function.
"""

FAILED_SYSTEM_NEXT_ACTIONS = ["jobs.wait", *FAILED_SYSTEM_RECOVERY_ACTIONS]
"""Next actions when the envelope cites a ``failing_job_id`` (ADR-0454 §5).

The diagnostic read leads: this envelope deliberately withholds the structured
``failure_detail_*`` keys in favour of a pointer, so not naming the tool that follows the
pointer would send an agent straight to releasing the allocation — and a non-retryable
``configuration_error`` would then be re-hit on the fresh one, which is the loop #1550 exists to
break.
"""

FAILED_SYSTEM_UNCITED_NEXT_ACTIONS = ["jobs.list", *FAILED_SYSTEM_RECOVERY_ACTIONS]
"""Next actions when no ``failing_job_id`` is cited (ADR-0454 §2a, §3).

``jobs.list`` takes a ``system_id`` filter, so it is the read that still works when the job was
dropped for a no-leak category or when none was attributed — the concrete form of §2a's "the job
stays readable" mitigation, said to the agent rather than only to the ADR's reader.
"""

RUN_INVESTIGATIONS_LIMIT = 20
"""Cap on ``systems.get``'s ``run_investigation_ids`` (ADR-0677); ``runs.list`` reads the rest."""


@dataclass(frozen=True, slots=True)
class SystemRunHistory:
    """Distinct investigation ids with Runs on a System, newest first (ADR-0677)."""

    investigation_ids: list[str]
    truncated: bool


@dataclass(frozen=True, slots=True)
class SystemsListRequest:
    """Filter payload for ``systems.list``."""

    project: str | None = None
    allocation_id: str | None = None
    state: SystemState | None = None
    shape: str | None = None
    pcie: str | None = None
    limit: int = DEFAULT_LIST_LIMIT
    cursor: str | None = None


@dataclass(frozen=True, slots=True)
class FailureJobFound:
    """A failing-job lookup found the job that attributed the failure."""

    job: Job


@dataclass(frozen=True, slots=True)
class FailureJobNotFound:
    """A failing-job lookup completed without finding an attributing job."""


@dataclass(frozen=True, slots=True)
class FailureJobNotLookedUp:
    """The caller did not perform a failing-job lookup."""


type FailureJobLookup = FailureJobFound | FailureJobNotFound | FailureJobNotLookedUp
FAILURE_JOB_NOT_FOUND = FailureJobNotFound()
FAILURE_JOB_NOT_LOOKED_UP = FailureJobNotLookedUp()


def system_envelope(
    system: System,
    *,
    resource_kind: str | None = None,
    resource_id: str | None = None,
    active_debug_session_ids: list[str] | None = None,
    active_run: dict[str, JsonValue] | None = None,
    supports_snapshots: bool | None = None,
    hotplug_devices: list[str] | None = None,
    forced_unplug_devices: list[str] | None = None,
    supports_traffic_capture: bool | None = None,
    supported_capture_methods: list[str] | None = None,
    failure_job: FailureJobLookup = FAILURE_JOB_NOT_LOOKED_UP,
    run_history: SystemRunHistory | None = None,
    external_boot_conflict: dict[str, JsonValue] | None = None,
    recovery: dict[str, JsonValue] | None = None,
) -> ToolResponse:
    """Render a System with recovery context; ``failed`` becomes a failure envelope.

    ``resource_kind``/``resource_id`` are the backing Resource and the granted resource id
    (ADR-0169/0180). The provisioning summary, ``allocation_id``, ``shape``, and timestamps
    come from the System row (no extra query, both paths). ``active_run`` and
    ``active_debug_session_ids`` are get-only (an N+1 on the list path), omitted otherwise, and so
    is ``run_history``, which also appends ``runs.list`` to the next actions (ADR-0677).
    ``supported_capture_methods`` is get-only too; ``None`` (unknown) omits it, ``[]`` is emitted.

    ``failure_job`` explicitly distinguishes an unperformed lookup, no matching job, and a found
    attributing job (ADR-0454). The list path uses the default unperformed variant.
    """
    data: dict[str, JsonValue] = {
        "project": system.project,
        "allocation_id": str(system.allocation_id),
        "investigation_id": str(system.investigation_id) if system.investigation_id else None,
        "shape": system.shape,
        "label": system.label,
        # Host-derived accelerator resolved at admission (ADR-0339); null when not host-derived.
        "accel": system.accel,
        "created_at": iso(system.created_at),
        "updated_at": iso(system.updated_at),
        **provisioning_profile_summary(system.provisioning_profile),
    }
    # The CPU baseline the System was minted against (ADR-0368); omitted when the host advertised
    # none (local/fault/un-refreshed remote). A cheap row read — systems.get makes no libvirt call.
    if system.resolved_cpu is not None:
        data["resolved_cpu"] = system.resolved_cpu
    if resource_kind is not None:
        data["resource_kind"] = resource_kind
    if resource_id is not None:
        data["resource_id"] = resource_id
    if active_debug_session_ids is not None:
        data["active_debug_session_ids"] = list(active_debug_session_ids)
    if active_run is not None:
        data["active_run"] = active_run
    if supports_snapshots is not None:
        data["supports_snapshots"] = supports_snapshots
    if hotplug_devices is not None:
        data["hotplug_devices"] = list(hotplug_devices)
    if forced_unplug_devices is not None:
        data["forced_unplug_devices"] = list(forced_unplug_devices)
    if supports_traffic_capture is not None:
        data["supports_traffic_capture"] = supports_traffic_capture
    if supported_capture_methods is not None:
        data["supported_capture_methods"] = list(supported_capture_methods)
    if recovery is not None:
        data["recovery"] = recovery
    conflict_actions: list[str] = []
    if external_boot_conflict is not None:
        data["external_boot_conflict"] = external_boot_conflict
        conflict_actions.append(RESOLVE_CONFLICT_ACTION)
    history_actions: list[str] = []
    if run_history is not None:
        data["run_investigation_ids"] = list(run_history.investigation_ids)
        data["run_investigation_ids_truncated"] = run_history.truncated
        history_actions.append("runs.list")
    if system.state is SystemState.FAILED:
        failing_job = failure_job.job if isinstance(failure_job, FailureJobFound) else None
        return _failed_system_envelope(
            system,
            failing_job,
            data,
            attributed=not isinstance(failure_job, FailureJobNotLookedUp),
            history_actions=history_actions,
        )
    return ToolResponse.success(
        str(system.id),
        system.state.value,
        suggested_next_actions=[
            "systems.get",
            "systems.teardown",
            *conflict_actions,
            *history_actions,
        ],
        data=data,
    )


def _failed_system_envelope(
    system: System,
    failing_job: Job | None,
    data: dict[str, JsonValue],
    *,
    attributed: bool,
    history_actions: list[str],
) -> ToolResponse:
    """Build the ``failed`` System envelope from the System's recorded verdict (ADR-0492/0454).

    The category is the System's own ``failure_category`` when the handler recorded one, else
    the failing job's, defaulting to ``infrastructure_failure`` only when neither exists.

    ``detail`` is derived from the **resolved reason**, not from the presence of a job: a job
    with an empty ``failure_context`` is as reasonless as no job at all, and is in fact the
    likelier shape — ``repair_abandoned_jobs`` dead-letters a zombie job with ``lease_expired``
    and an untouched context, and the System-failing reconciler repairs run after it. Gating the
    fallback on ``failing_job is None`` would leave that path a bare category, which is the
    surface #1550 set out to remove.

    Every derived reason is nevertheless gated on ``attributed`` — did the caller run the lookup
    at all — because each one is a positive claim about a fact that was *checked*. The list path
    never looks, so it keeps its pre-existing silence; asserting "no job recorded a reason" there
    would be a confident falsehood, and worse than a bare category, since it gives an agent a
    reason **not** to call ``systems.get`` or ``jobs.list`` where the reason actually lives.

    A no-leak category (ADR-0123) is **not** forwarded at all. ``not_found`` and
    ``authorization_denied`` are reserved envelope-level meanings here — ``systems.get`` returns
    ``not_found`` for a System that is absent or invisible — so echoing a job's ``not_found``
    onto a System the caller just read successfully would tell an agent the object is gone while
    the same envelope carries its whole record. That is reachable: a `restore` job binding a
    System whose Resource row vanished dead-letters ``not_found`` without touching System state,
    and the reconciler then resolves the System to ``failed``. Such a job explains nothing the
    System surface may repeat, so it degrades to the default category and its own reason saying
    the verdict is unreportable here — not the "no job recorded a reason" string, which would be
    false — with ``failing_job_id`` withheld and ``jobs.list`` named instead.
    ``suppressed_detail(category, None) is not None`` is true exactly for a suppressed category
    (it returns the fixed constant even when ``raw`` is ``None``).

    The structured ``failure_detail_*`` keys are deliberately left on ``jobs.wait`` rather than
    duplicated here; ``failing_job_id`` is the pointer to them, and the next actions name it.
    """
    category, failing_job, fallback = _resolve_failure_verdict(system, failing_job)
    failure_data: dict[str, JsonValue] = {"current_status": system.state.value, **data}
    message = failing_job.failure_context.get("failure_message") if failing_job else None
    detail = message if isinstance(message, str) else None
    if not detail:
        detail = fallback if attributed else None
    if failing_job is not None:
        failure_data["failing_job_id"] = str(failing_job.id)
    actions = (
        FAILED_SYSTEM_NEXT_ACTIONS
        if failing_job is not None
        else FAILED_SYSTEM_UNCITED_NEXT_ACTIONS
    )
    return ToolResponse.failure(
        str(system.id),
        category,
        detail=detail,
        suggested_next_actions=[*actions, *history_actions],
        data=failure_data,
    )


def _resolve_failure_verdict(
    system: System, failing_job: Job | None
) -> tuple[ErrorCategory, Job | None, str]:
    """Resolve ``(category, citable job, fallback reason)`` for a ``failed`` System (ADR-0454).

    ``systems.failure_category`` wins over the failing job's (ADR-0492): the handler writes it
    in the same transaction as the ``failed`` transition, so it is the one statement that cannot
    be separated from the failure it explains. The job's category is the fallback for the two
    paths that still record none — a row from before the column existed, and a
    non-``CategorizedError`` escape that dead-letters the job without touching System state.
    ADR-0492 §3 listed a third, the reconciler's stalled-``restoring`` repair; ADR-0513 removed it
    by giving that repair its own ``restore_incomplete`` verdict, which is why it is the one such
    path a job lookup could never have covered — it leaves no failed job to attribute. The two
    sources agree on every normal path (both derive from the same exception); they diverge exactly
    in the window #1562 describes, where the job says ``lease_expired`` or ``succeeded`` and the
    System says what actually went wrong.

    Each flattening to the default is logged, because #1550 is a bug that survived precisely
    because the flattening was silent: an operator asking why a System still reads
    ``infrastructure_failure`` otherwise cannot tell a lookup that found nothing from a
    NULL-category row from a dropped no-leak verdict. Sibling degradations already log
    (``ops/queue.py``, ADR-0450). The no-job case needs no line — it is the expected shape.
    """
    recorded = system.failure_category
    if _is_no_leak(recorded):
        # The System's own verdict is a reserved envelope-level meaning here, exactly as a job's
        # would be — the rule is a property of the category, not of where it was written. Only
        # the category is dropped: unlike a no-leak *job*, there is nothing else to withhold,
        # and discarding a citable job that explains itself perfectly well would buy nothing.
        _log.info(
            "system %s: recorded failure category is no-leak; falling back to the job", system.id
        )
        recorded = None
    job_category = failing_job.error_category if failing_job else None
    if _is_no_leak(job_category):
        # A no-leak category is a statement the System envelope may not repeat (see above), so
        # the whole job is dropped rather than half-quoted. The System's own recorded verdict
        # survives that drop: it is a different fact, from a write this surface trusts.
        _log.info(
            "system %s: failing job %s carries no-leak category %s; reporting %s",
            system.id,
            failing_job.id if failing_job else None,
            job_category.value if job_category else None,
            recorded.value if recorded else "the default",
        )
        return (
            recorded or ErrorCategory.INFRASTRUCTURE_FAILURE,
            None,
            UNREPORTABLE_JOB_SYSTEM_FAILURE_DETAIL,
        )
    if recorded is None and job_category is None and failing_job is not None:
        _log.info(
            "system %s: failing job %s has no error_category; degraded to infrastructure_failure",
            system.id,
            failing_job.id,
        )
    category = recorded or job_category or ErrorCategory.INFRASTRUCTURE_FAILURE
    if recorded is not None:
        # The category came off the System's own row, so the reason must not repeat any of the
        # job-shaped strings: `ABANDONED_JOB_SYSTEM_FAILURE_DETAIL` says the original reason was
        # not retained and `NO_JOB_SYSTEM_FAILURE_DETAIL` says none was recorded — both false in
        # the same envelope that reports the retained verdict. Only the *message* was lost.
        return category, failing_job, RECORDED_SYSTEM_FAILURE_DETAIL
    return category, failing_job, _SYSTEM_FAILURE_DETAIL.get(category, NO_JOB_SYSTEM_FAILURE_DETAIL)


def _is_no_leak(category: ErrorCategory | None) -> bool:
    """Is ``category`` one ADR-0123 suppresses (``not_found`` / ``authorization_denied``)?

    ``suppressed_detail(category, None)`` returns the fixed constant even when ``raw`` is
    ``None``, so a non-``None`` result is exactly the suppressed set.
    """
    return category is not None and suppressed_detail(category, None) is not None


async def _placement_for_system(
    conn: AsyncConnection, allocation_id: UUID
) -> tuple[str | None, str | None]:
    """Return ``(resource_id, resource_kind)`` for a System's allocation (one query)."""
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT a.resource_id, r.kind FROM allocations a "
            "LEFT JOIN resources r ON r.id = a.resource_id WHERE a.id = %s",
            (allocation_id,),
        )
        row = await cur.fetchone()
    if row is None:
        return None, None
    resource_id, kind = row
    return (str(resource_id) if resource_id is not None else None), kind


async def _active_run_for_system(
    conn: AsyncConnection, system_id: UUID
) -> dict[str, JsonValue] | None:
    """The most-recent non-terminal run holding the System, or ``None`` (#568)."""
    # SUCCEEDED is intentionally excluded from terminal: per ADR-0179 it means the build
    # succeeded and the run continues through install/boot while still holding the System.
    terminal = [RunState.FAILED.value, RunState.CANCELED.value]
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT id, state FROM runs WHERE system_id = %s AND state <> ALL(%s) "
            "ORDER BY created_at DESC, id LIMIT 1",
            (system_id, terminal),
        )
        row = await cur.fetchone()
    if row is None:
        return None
    return {"id": str(row[0]), "state": row[1]}


async def _run_history_for_system(
    conn: AsyncConnection, system_id: UUID, project: str
) -> SystemRunHistory:
    """Investigations with a Run on the System in any state, newest Run first (ADR-0677)."""
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT investigation_id FROM runs WHERE system_id = %s AND project = %s "
            "GROUP BY investigation_id ORDER BY max(created_at) DESC, investigation_id LIMIT %s",
            (system_id, project, RUN_INVESTIGATIONS_LIMIT + 1),
        )
        rows = await cur.fetchall()
    kept, truncated = _paginate(rows, RUN_INVESTIGATIONS_LIMIT)
    return SystemRunHistory([str(row[0]) for row in kept], truncated)


async def get_system(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    system_id: str,
    *,
    resolver: ProviderResolver,
) -> ToolResponse:
    """Return a System the caller's project owns, or a not-found-shaped error."""
    uid = _as_uuid(system_id)
    if uid is None:
        return _invalid_uuid_error("system_id", system_id)
    with bind_context(principal=ctx.principal):
        async with pool.connection() as conn:
            system = await SYSTEMS.get(conn, uid)
            if system is None or system.project not in ctx.projects:
                return _not_found(system_id)
            require_role(ctx, system.project, Role.VIEWER)
            resource_id, resource_kind = await _placement_for_system(conn, system.allocation_id)
            active_sessions = await active_session_ids_for_system(conn, system.id)
            active_run = await _active_run_for_system(conn, system.id)
            run_history = await _run_history_for_system(conn, system.id, system.project)
            external_boot_conflict = await read_conflict_evidence(conn, ctx, system)
            hold = await read_stalled_hold(conn, system.id)
            # In-memory capability read (no libvirt round-trip): whether this System's provider can
            # snapshot/restore, surfaced so an agent discovers support before calling the tools.
            # A System whose provider kind is no longer registered (disabled/uncomposed) cannot
            # resolve a runtime; keep systems.get resilient (its metadata still lets an agent tear
            # the System down) by omitting the field rather than failing the whole read.
            supports_snapshots: bool | None = None
            hotplug_devices: list[str] | None = None
            forced_unplug_devices: list[str] | None = None
            supports_traffic_capture: bool | None = None
            supported_capture_methods: list[str] | None = None
            try:
                runtime = await resolver.runtime_for_system(
                    conn, system.id, invocation=ProviderInvocation.synchronous()
                )
                supports_snapshots = runtime.support.supports_snapshots
                hotplug_devices = sorted(kind.value for kind in runtime.support.hotplug_devices)
                forced_unplug_devices = sorted(
                    kind.value for kind in runtime.support.forced_unplug_devices
                )
                supports_traffic_capture = runtime.support.supports_traffic_capture
            except CategorizedError:
                supports_snapshots = None
                hotplug_devices = None
                forced_unplug_devices = None
                supports_traffic_capture = None
            else:
                # The provider set narrowed by the guest profile architecture (ADR-0757), with the
                # selector vmcore.fetch admits against. An unparsable profile leaves it unknown.
                with contextlib.suppress(CategorizedError):
                    methods = capture_methods_for_arch(
                        runtime.support.capture_methods, system_arch(system)
                    )
                    supported_capture_methods = sorted(m.value for m in methods)
            # System rows normally carry their failure category; job lookup is the NULL fallback.
            # The payload ``system_id`` expression supporting this lookup is indexed (ADR-0491).
            failing_job = (
                await queue.latest_failed_job_for_system(conn, system.id)
                if system.state is SystemState.FAILED
                else None
            )
        return system_envelope(
            system,
            resource_kind=resource_kind,
            resource_id=resource_id,
            active_debug_session_ids=active_sessions,
            active_run=active_run,
            run_history=run_history,
            external_boot_conflict=external_boot_conflict,
            recovery=None if hold is None else hold.recovery(),
            supports_snapshots=supports_snapshots,
            hotplug_devices=hotplug_devices,
            forced_unplug_devices=forced_unplug_devices,
            supports_traffic_capture=supports_traffic_capture,
            supported_capture_methods=supported_capture_methods,
            failure_job=(
                FailureJobFound(failing_job)
                if failing_job is not None
                else FAILURE_JOB_NOT_FOUND
                if system.state is SystemState.FAILED
                else FAILURE_JOB_NOT_LOOKED_UP
            ),
        )


@dataclass(frozen=True, slots=True)
class _SystemFilters:
    """The validated, SQL-ready clauses and params for a :func:`list_systems` query."""

    clauses: list[Composable]
    params: list[object]


def _build_filters(
    projects: list[str],
    *,
    allocation_id: str | None,
    state: str | None,
    shape: str | None,
    pcie: str | None,
) -> _SystemFilters | ToolResponse:
    """Translate filter args into SQL clauses, or a ``configuration_error`` envelope.

    ``projects`` is the caller's readable projects, already narrowed by any ``project``
    filter (:func:`_project_filter`).
    """
    clauses: list[Composable] = [sql.SQL("s.project = ANY(%s)")]
    params: list[object] = [projects]
    if allocation_id is not None:
        uid = _as_uuid(allocation_id)
        if uid is None:
            return _invalid_uuid_error("allocation_id", allocation_id)
        clauses.append(sql.SQL("s.allocation_id = %s"))
        params.append(uid)
    if state is not None:
        try:
            resolved = SystemState(state)
        except ValueError:
            return _config_error_reason(
                state,
                ConfigErrorReason.INVALID_STATE,
                accepted_values=[s.value for s in SystemState],
                detail=f"state {state!r} is not a valid System state",
            )
        clauses.append(sql.SQL("s.state = %s"))
        params.append(resolved.value)
    if shape is not None:
        if shape == CUSTOM_SHAPE_SENTINEL:
            clauses.append(sql.SQL("s.shape IS NULL"))
        else:
            clauses.append(sql.SQL("s.shape = %s"))
            params.append(shape)
    if pcie is not None:
        pcie_clause = _pcie_clause(pcie, params)
        if isinstance(pcie_clause, ToolResponse):
            return pcie_clause
        clauses.append(pcie_clause)
    return _SystemFilters(clauses, params)


def _pcie_clause(pcie: str, params: list[object]) -> Composable | ToolResponse:
    """Build the ``pcie`` SQL predicate, or a ``configuration_error`` envelope."""
    try:
        spec = parse_match_spec(pcie.strip())
    except CategorizedError as exc:
        return ToolResponse.failure_from_error(pcie, exc)
    if spec.vendor_id is None or spec.device_id is None:
        return _config_error_reason(
            pcie,
            ConfigErrorReason.INVALID_PCIE_MATCH,
            detail="pcie match must specify both a vendor id and a device id",
        )
    params.extend([spec.vendor_id, spec.device_id])
    return sql.SQL(
        "EXISTS (SELECT 1 FROM jsonb_array_elements(a.pcie_claim) e "
        "WHERE e->>'vendor_id' = %s AND e->>'device_id' = %s)"
    )


async def list_systems(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    request: SystemsListRequest,
) -> ToolResponse:
    """List the caller's Systems, filterable by project, allocation, state, shape, and PCIe match.

    Omit ``project`` to list every readable project. A supplied project narrows within that
    set; an unreadable project returns an empty collection without revealing whether it exists
    (matches ``allocations.list``).
    """
    projects = _project_filter(ctx, request.project)
    filters = _build_filters(
        projects,
        allocation_id=request.allocation_id,
        state=request.state,
        shape=request.shape,
        pcie=request.pcie,
    )
    if isinstance(filters, ToolResponse):
        return filters
    capped = _clamp_list_limit(request.limit)
    after = None
    if request.cursor:
        try:
            after = _decode_ts_uuid_cursor(_SYSTEMS_LIST_TAG, request.cursor)
        except InvalidCursor:
            return _invalid_cursor_error("systems")
    with bind_context(principal=ctx.principal):
        if not projects:
            return _systems_collection([], truncated=False, next_cursor=None)
        clauses = list(filters.clauses)
        params: list[object] = list(filters.params)
        if after is not None:
            clauses.append(sql.SQL("(s.created_at, s.id) < (%s, %s)"))
            params.extend(after)
        query = sql.SQL(
            "SELECT s.*, r.kind AS resource_kind, a.resource_id AS resource_id FROM systems s "
            "JOIN allocations a ON a.id = s.allocation_id "
            "JOIN resources r ON r.id = a.resource_id "
            "WHERE {where} ORDER BY s.created_at DESC, s.id DESC LIMIT %s"
        ).format(where=sql.SQL(" AND ").join(clauses))
        async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(query, (*params, capped + 1))
            rows = await cur.fetchall()
        kept, truncated = _paginate(rows, capped)
        next_cursor = (
            _encode_ts_uuid_cursor(_SYSTEMS_LIST_TAG, kept[-1]["created_at"], kept[-1]["id"])
            if truncated and kept
            else None
        )
        return _systems_collection(
            [_split_placement(row) for row in kept],
            truncated=truncated,
            next_cursor=next_cursor,
        )


def _split_placement(row: dict[str, object]) -> tuple[System, str, str | None]:
    """Separate the joined resource kind + id from the System columns before validation."""
    resource_kind = str(row.pop("resource_kind"))
    resource_id = row.pop("resource_id")
    resource_id_str = str(resource_id) if resource_id is not None else None
    return validate_stored(System, row), resource_kind, resource_id_str


_SYSTEMS_LIST_TAG = "systems.list"


def _systems_collection(
    systems: list[tuple[System, str, str | None]],
    *,
    truncated: bool,
    next_cursor: str | None,
) -> ToolResponse:
    """Render Systems (each with its backing Resource kind + id) into one envelope."""
    return ToolResponse.collection(
        "systems",
        "ok",
        [
            system_envelope(system, resource_kind=resource_kind, resource_id=resource_id)
            for system, resource_kind, resource_id in systems
        ],
        suggested_next_actions=["systems.get", "runs.create"],
        data={"truncated": truncated, "next_cursor": next_cursor},
    )
