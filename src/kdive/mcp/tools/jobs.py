"""The `jobs.*` MCP tools over the durable queue.

Each tool is a thin FastMCP wrapper over a plain async handler that takes its
dependencies (the pool, the request context) as arguments, so handlers are tested
directly without MCP transport. A handler that raises a domain error becomes an
error :class:`~kdive.mcp.responses.ToolResponse` (with the most specific
``ErrorCategory``), never an unhandled 500.

Every read/cancel is **project-scoped**: a job is visible only to a caller with
``viewer`` on the owning project (``authorizing->>'project'``). Cancellation requires
``contributor`` for leaseholder-lifecycle kinds — including the provision lane
(provision/reprovision) — matching ``runs.cancel``, and ``operator`` for the destructive kinds
(teardown/force_crash), keyed off the job's kind, not its enqueuing principal. A teardown needs
``admin`` once the System's Allocation has ended, because it still holds a host slot (ADR-0676).
A by-id read or cancel of a job in an ungranted project returns the same not-found-shaped error as
a missing job, so existence is not leaked (matching the ``systems``/``runs`` getters and
``allocations.wait``); ``list`` returns only readable jobs.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastmcp import FastMCP
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import Field, field_validator

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import ALLOCATIONS, JOBS, SYSTEMS, ObjectNotFound
from kdive.domain.capacity.state import IllegalTransition, JobState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import (
    CONTRIBUTOR_CANCELABLE_JOB_KINDS,
    PLATFORM_INTERNAL_JOB_KINDS,
    RETIRED_JOB_KINDS,
    Job,
    JobKind,
)
from kdive.jobs import queue
from kdive.log import bind_context
from kdive.mcp.auth import current_context
from kdive.mcp.responses import JsonValue, ToolResponse
from kdive.mcp.schema.tool_payloads import ToolPayload
from kdive.mcp.tools import _docmeta
from kdive.mcp.tools._common import (
    DEFAULT_LIST_LIMIT,
    DEFAULT_WAIT_S,
    MAX_LIST_LIMIT,
    MAX_WAIT_S,
    InvalidCursor,
)
from kdive.mcp.tools._common import as_uuid as _as_uuid
from kdive.mcp.tools._common import authorizing as _job_authorizing
from kdive.mcp.tools._common import clamp_list_limit as _clamp_list_limit
from kdive.mcp.tools._common import decode_ts_uuid_cursor as _decode_ts_uuid_cursor
from kdive.mcp.tools._common import encode_ts_uuid_cursor as _encode_ts_uuid_cursor
from kdive.mcp.tools._common import invalid_cursor_error as _invalid_cursor_error
from kdive.mcp.tools._common import invalid_uuid_error as _invalid_uuid_error
from kdive.mcp.tools._common import not_found as _not_found
from kdive.mcp.tools._common import paginate as _paginate
from kdive.security import audit
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import AuthorizationError, Role, RoleDenied, require_role
from kdive.services.allocation.occupancy import OCCUPYING_ALLOCATION_STATES
from kdive.services.effects import read_job_hold
from kdive.services.systems.authority_owned import (
    CANCELED_DURING_LEASE,
    authority_owned_preactivation_teardown_system_id,
    authority_owned_provision_system_id,
    authority_system_binding,
    enqueue_preactivation_teardown,
)

POLL_INTERVAL_S = 0.5

_TERMINAL = frozenset({JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELED})


class _JobsListPayload(ToolPayload):
    """Public payload for ``jobs.list`` filters and pagination."""

    state: JobState | None = Field(default=None, description="Only jobs in this lifecycle state.")
    kind: JobKind | None = Field(default=None, description="Only active jobs of this kind.")
    investigation_id: str | None = Field(
        default=None,
        description=(
            "Only active run-bearing jobs whose Run belongs to this Investigation. "
            "System-scoped jobs (authorize_ssh_key, check_ssh_reachable) carry no run_id "
            "and are excluded; reach them with the system_id filter instead."
        ),
    )
    system_id: str | None = Field(
        default=None,
        description=(
            "Only jobs carrying this System in their payload — the system-scoped kinds "
            "(authorize_ssh_key, check_ssh_reachable, provision, …) that no run_id filter reaches."
        ),
    )
    limit: int = Field(
        default=DEFAULT_LIST_LIMIT,
        description=f"Maximum rows returned (capped at {MAX_LIST_LIMIT}).",
    )
    cursor: str | None = Field(
        default=None, description="Opaque continuation cursor from a prior page's next_cursor."
    )

    @field_validator("kind")
    @classmethod
    def _reject_retired_kind(cls, value: JobKind | None) -> JobKind | None:
        if value in RETIRED_JOB_KINDS:
            raise ValueError(f"{value.value} is a retired job kind")
        return value


@dataclass(frozen=True, slots=True)
class JobsListRequest:
    """Filter payload for ``jobs.list``."""

    state: JobState | None = None
    kind: JobKind | None = None
    investigation_id: str | None = None
    system_id: str | None = None
    limit: int = DEFAULT_LIST_LIMIT
    cursor: str | None = None


def _error(object_id: str, category: ErrorCategory) -> ToolResponse:
    return ToolResponse.failure(object_id, category)


def _in_scope(job: Job, ctx: RequestContext) -> bool:
    """True iff ``job``'s owning project is granted to ``ctx``."""
    return job.authorizing["project"] in ctx.projects


def _project(job: Job) -> str:
    project = job.authorizing["project"]
    return str(project)


def _readable_projects(ctx: RequestContext) -> list[str]:
    readable: list[str] = []
    for project in ctx.projects:
        try:
            require_role(ctx, project, Role.VIEWER)
        except AuthorizationError:
            continue
        readable.append(project)
    return readable


def _cancel_role(kind: JobKind) -> Role:
    """The role required to cancel a job of ``kind``, keyed off kind not enqueuing principal.

    A contributor may cancel a leaseholder-lifecycle job it can itself start
    (``CONTRIBUTOR_CANCELABLE_JOB_KINDS``); every other kind keeps the fail-closed operator gate.
    ``cancel_job`` raises it to admin for a teardown whose Allocation has ended.
    """
    return Role.CONTRIBUTOR if kind in CONTRIBUTOR_CANCELABLE_JOB_KINDS else Role.OPERATOR


def _require_job_role(
    job: Job,
    ctx: RequestContext,
    role: Role,
    object_id: str,
) -> ToolResponse | None:
    try:
        require_role(ctx, _project(job), role)
    except RoleDenied:
        raise
    except AuthorizationError:
        # Only the non-member arm reaches here (RoleDenied is re-raised above), so there is no
        # role to name: the caller is not in the job's project at all, and naming the role would
        # confirm the project exists (ADR-0490, ADR-0123).
        return ToolResponse.denied(object_id)
    return None


async def wait_job(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    job_id: str,
    timeout_s: float,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> ToolResponse:
    """Poll until the job is terminal or ``timeout_s`` (clamped to ``MAX_WAIT_S``) elapses.

    Each poll acquires and releases a pool connection (holds none while sleeping). A
    non-positive timeout is a **single read**: the deadline is fixed before the loop and
    tested after the first query, so ``timeout_s=0`` issues exactly one ``JOBS.get`` and
    returns — this is the point read that replaced ``jobs.get`` (ADR-0468). On a non-terminal
    timeout this returns the job's current (``queued``/``running``) envelope with
    ``jobs.wait`` in ``suggested_next_actions`` — the bounded "still running, call again"
    signal.

    The agent-facing retry contract (short waits over one long hold; a transport drop on a
    long wait is transient and retryable) lives on the ``jobs_wait`` wrapper docstring, which
    is the text serialized into the tool schema; keep the two in step. See ADR-0138.
    """
    uid = _as_uuid(job_id)
    if uid is None:
        return _invalid_uuid_error("job_id", job_id)
    if not math.isfinite(timeout_s):
        return _error(job_id, ErrorCategory.CONFIGURATION_ERROR)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + min(max(timeout_s, 0.0), MAX_WAIT_S)
    with bind_context(principal=ctx.principal, job_id=job_id):
        while True:
            async with pool.connection() as conn:
                job = await JOBS.get(conn, uid)
                hold = None if job is None else await read_job_hold(conn, job)
            if job is None or job.kind in PLATFORM_INTERNAL_JOB_KINDS or not _in_scope(job, ctx):
                return _not_found(job_id)
            denied = _require_job_role(job, ctx, Role.VIEWER, job_id)
            if denied is not None:
                return denied
            now = loop.time()
            if job.state in _TERMINAL or now >= deadline:
                response = ToolResponse.from_job(job)
                if hold is not None:
                    response.data["recovery"] = hold.recovery()
                return response
            await sleep(min(POLL_INTERVAL_S, deadline - now))


async def _locked_job_state(conn: AsyncConnection, uid: UUID) -> str | None:
    """Return the job's current state under ``FOR UPDATE``, or None if the row is gone.

    Read inside the cancel transaction so the audited ``transition`` names the exact state
    ``update_state`` transitions from. ``queued``<->``running`` are both legal non-terminal
    edges, so a worker claim/requeue between the pre-authz read and the mutation could leave a
    cancel legal yet mislabel the prior state; holding the row lock from here through the update
    closes that window (#1083).
    """
    async with conn.cursor() as cur:
        await cur.execute("SELECT state FROM jobs WHERE id = %s FOR UPDATE", (uid,))
        row = await cur.fetchone()
    return row[0] if row else None


async def _teardown_lease_is_live(conn: AsyncConnection, job: Job, *, lock: bool = False) -> bool:
    """Whether the Allocation of the System that ``job`` tears down is live; no if it is unknown.

    With ``lock`` the answer stays true until the transaction ends: a release or an expiry takes
    the same lock. The order is the Allocation, then the job row.
    """
    system_id = _as_uuid(str(job.payload.get("system_id")))
    system = None if system_id is None else await SYSTEMS.get(conn, system_id)
    if system is None:
        return False
    if lock:
        async with advisory_xact_lock(conn, LockScope.ALLOCATION, system.allocation_id):
            pass  # held until the transaction ends
    allocation = await ALLOCATIONS.get(conn, system.allocation_id)
    return allocation is not None and allocation.state in OCCUPYING_ALLOCATION_STATES


async def _fence_authority_owned_provision_cancel(
    conn: AsyncConnection,
    job: Job,
    ctx: RequestContext,
) -> None:
    """Turn a marked preactivation provision cancellation into its sole authority teardown."""
    system_id = authority_owned_provision_system_id(job)
    if system_id is None:
        return
    async with advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        system = await SYSTEMS.get(conn, system_id)
        binding = await authority_system_binding(conn, system_id)
        if system is None or binding is None:
            raise CategorizedError(
                "authority-owned provision job has no System ownership binding",
                category=ErrorCategory.CONFIGURATION_ERROR,
            )
        if binding.ownership_state == "activated":
            return
        await enqueue_preactivation_teardown(
            conn,
            system,
            binding,
            _job_authorizing(ctx, system.project),
            recycle=queue.JobRecyclePolicy.NEVER,
        )


async def cancel_job(pool: AsyncConnectionPool, ctx: RequestContext, job_id: str) -> ToolResponse:
    """Transition the job to ``canceled`` (cooperative); error on a terminal job.

    The role for a teardown depends on its Allocation, so it is checked again under the lock that a
    release takes. A teardown canceled while the Allocation is live is marked, because the
    reconciler runs it once after the end (#4017).

    An authority-owned preactivation teardown is a non-cancelable safety operation: canceling its
    stable dedup row would strand the System with no replacement teardown the queue can admit.

    Cancelling a job that has already reached a terminal state is a no-op the agent
    must be able to act on, so the error envelope carries the job's actual current
    status in ``data["current_status"]`` (the agent learns *why* without a second
    ``jobs.wait``). ``error_category`` stays paired with ``status="error"``, honoring
    the envelope's "category iff failure-status" invariant — the terminal lifecycle
    state goes in ``data``, not in ``status``.
    """
    uid = _as_uuid(job_id)
    if uid is None:
        return _invalid_uuid_error("job_id", job_id)
    with bind_context(principal=ctx.principal, job_id=job_id):
        # Authorize before mutating: a job in an ungranted project must look absent and
        # never be canceled. The owning project never changes, so the read→update gap is
        # not an authz TOCTOU (the cancel still races a concurrent transition, which
        # update_state's IllegalTransition handles below). A teardown's Allocation can end in that
        # gap, so its role is checked again below.
        async with pool.connection() as conn:
            existing = await JOBS.get(conn, uid)
            teardown = existing is not None and existing.kind is JobKind.TEARDOWN
            ended = teardown and not await _teardown_lease_is_live(conn, existing)
        if (
            existing is None
            or existing.kind in PLATFORM_INTERNAL_JOB_KINDS
            or not _in_scope(existing, ctx)
        ):
            return _not_found(job_id)
        role = Role.ADMIN if ended else _cancel_role(existing.kind)
        denied = _require_job_role(existing, ctx, role, job_id)
        if denied is not None:
            return denied
        try:
            authority_teardown = authority_owned_preactivation_teardown_system_id(existing)
        except CategorizedError as exc:
            return ToolResponse.failure_from_error(job_id, exc)
        if authority_teardown is not None:
            return ToolResponse.failure(
                job_id,
                ErrorCategory.CONFLICT,
                detail="authority-owned preactivation teardown cannot be canceled",
                suggested_next_actions=["jobs.wait", "systems.get"],
                data={"reason": "authority_system_preactivation_teardown_not_cancelable"},
            )
        try:
            async with pool.connection() as conn, conn.transaction():
                during_lease = teardown and await _teardown_lease_is_live(conn, existing, lock=True)
                if teardown and not during_lease:
                    denied = _require_job_role(existing, ctx, Role.ADMIN, job_id)
                    if denied is not None:
                        return denied
                await _fence_authority_owned_provision_cancel(conn, existing, ctx)
                # Lock the row and read the true prior state before mutating, so the audited
                # transition names the state we actually cancel from (not the stale pre-authz
                # read — see _locked_job_state).
                prior_state = await _locked_job_state(conn, uid)
                job = await JOBS.update_state(conn, uid, JobState.CANCELED)
                if during_lease:
                    await conn.execute(
                        "UPDATE jobs SET failure_context = failure_context || %s WHERE id = %s",
                        (Jsonb({CANCELED_DURING_LEASE: True}), uid),
                    )
                # Audit the transition inside the mutation's transaction (ADR-0028): both commit
                # or neither does. The job kind rides the readable `transition` column — args is
                # stored one-way as args_digest, so a kind only there is not recoverable (#1083).
                await audit.record(
                    conn,
                    ctx,
                    audit.AuditEvent(
                        tool="jobs.cancel",
                        object_kind="jobs",
                        object_id=uid,
                        transition=f"{job.kind.value}:{prior_state}->canceled",
                        args={"job_id": job_id, "kind": job.kind.value},
                        project=_project(job),
                    ),
                )
        except ObjectNotFound:
            return _not_found(job_id)
        except IllegalTransition:
            async with pool.connection() as conn:
                current = await JOBS.get(conn, uid)
            data: dict[str, JsonValue] = {"current_status": current.state.value} if current else {}
            return ToolResponse.failure(job_id, ErrorCategory.CONFIGURATION_ERROR, data=data)
        except CategorizedError as exc:
            return ToolResponse.failure_from_error(job_id, exc)
        return ToolResponse.from_job(job)


_JOBS_LIST_TAG = "jobs.list"


async def list_jobs(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    request: JobsListRequest,
) -> ToolResponse:
    """Return a page of the newest jobs (keyset-paginated) in one collection envelope.

    Follows the ADR-0192 contract: fetches one row past ``limit`` to set
    ``data.truncated`` exactly and mints ``data.next_cursor`` from the last kept job's
    ``(created_at, id)``. A ``cursor`` from a prior page resumes strictly after it; a
    malformed or wrong-tool cursor is an ``invalid_cursor`` configuration error.

    Optional server-side filters (ADR-0197, ADR-0376): ``state``/``kind`` narrow by
    lifecycle state / job kind; ``investigation_id`` narrows to the run-bearing jobs whose
    Run belongs to that Investigation; ``system_id`` narrows to the system-scoped jobs
    carrying that System in their payload — the ``authorize_ssh_key``/``check_ssh_reachable``
    kinds that no ``investigation_id`` filter reaches (they carry no ``run_id``). A malformed
    ``investigation_id``/``system_id`` is an ``invalid_uuid`` configuration error. Filters
    compose with the cursor — following ``next_cursor`` drains the full filtered set.
    """
    capped = _clamp_list_limit(request.limit)
    if request.kind in RETIRED_JOB_KINDS:
        return ToolResponse.failure(
            "jobs",
            ErrorCategory.CONFIGURATION_ERROR,
            data={"reason": "retired_job_kind", "kind": request.kind.value},
        )
    investigation_uid = None
    if request.investigation_id is not None:
        investigation_uid = _as_uuid(request.investigation_id)
        if investigation_uid is None:
            return _invalid_uuid_error("investigation_id", request.investigation_id)
    system_uid = None
    if request.system_id is not None:
        system_uid = _as_uuid(request.system_id)
        if system_uid is None:
            return _invalid_uuid_error("system_id", request.system_id)
    after = None
    # ADR-0192 treats None and empty text as the first page.
    if request.cursor:
        try:
            after = _decode_ts_uuid_cursor(_JOBS_LIST_TAG, request.cursor)
        except InvalidCursor:
            return _invalid_cursor_error("jobs")
    with bind_context(principal=ctx.principal):
        async with pool.connection() as conn:
            jobs = await queue.recent_jobs(
                conn,
                capped + 1,
                _readable_projects(ctx),
                after=after,
                state=request.state,
                kind=request.kind,
                investigation_id=investigation_uid,
                system_id=system_uid,
            )
        kept, truncated = _paginate(jobs, capped)
        next_cursor = (
            _encode_ts_uuid_cursor(_JOBS_LIST_TAG, kept[-1].created_at, kept[-1].id)
            if truncated and kept
            else None
        )
        responses = [ToolResponse.from_job(job) for job in kept]
        return ToolResponse.collection(
            "jobs",
            "ok",
            responses,
            suggested_next_actions=["jobs.wait", "jobs.cancel"],
            data={"truncated": truncated, "next_cursor": next_cursor},
        )


def register(app: FastMCP, pool: AsyncConnectionPool) -> None:
    """Register the `jobs.*` tools on ``app``, bound to ``pool``.

    Each wrapper resolves the request context (raising before the handler runs if no
    verified token reached the tool) and delegates; the handler owns its log context.
    """

    @app.tool(
        name="jobs.wait",
        annotations=_docmeta.read_only(),
        meta={"maturity": "implemented"},
    )
    async def jobs_wait(
        job_id: Annotated[
            str,
            Field(description="The Job to read, or to poll until it is terminal."),
        ],
        timeout_s: Annotated[
            float,
            Field(
                description=(
                    "Seconds to wait before returning a non-terminal 'still running' result; "
                    f"defaults to {int(DEFAULT_WAIT_S)} and is capped at {int(MAX_WAIT_S)}. "
                    "Pass timeout_s=0 for a plain point read: one lookup, return the job's "
                    "current status immediately, never block. Otherwise prefer the short "
                    "default and repeated calls over a large value: a long wait holds one "
                    "request open long enough that an intermediary proxy may sever the "
                    "stream. Re-issue short waits rather than one long hold."
                )
            ),
        ] = DEFAULT_WAIT_S,
    ) -> ToolResponse:
        """Read or poll one durable job — the single way to learn a job's status.

        Pass ``timeout_s=0`` to read the job's current status once and return immediately,
        without waiting. That is the plain point read: use it to look up, fetch, or check a
        job by id when you do not want to block.

        With a positive ``timeout_s`` (the default) this returns as soon as the job reaches
        a terminal state (succeeded/failed/canceled) or the timeout elapses, whichever comes
        first. A non-terminal return is normal, not an error: it carries the job's current
        (queued/running) status and lists ``jobs.wait`` in ``suggested_next_actions``,
        meaning "still running, call ``jobs.wait`` again". Re-issue short waits to poll a
        job to completion.

        ``data.recovery`` appears while an unfinished change to the System keeps this job waiting,
        or when this job ended and left such a change. See ``systems.get`` for its fields.

        Prefer many short waits over one long hold. An intermediary proxy can sever a
        long-held request as a raw transport drop (a socket close, not an error
        envelope). That drop is transient: retry the call. ``jobs.wait`` and the other
        ``jobs.*`` reads are idempotent, so retrying is safe.
        """
        return await wait_job(pool, current_context(), job_id, timeout_s)

    @app.tool(
        name="jobs.cancel",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def jobs_cancel(
        job_id: Annotated[str, Field(description="The Job to cancel.")],
    ) -> ToolResponse:
        """Cancel a queued or running job.

        A contributor may cancel leaseholder-lifecycle jobs (provision/reprovision/
        install/boot/power/authorize_ssh_key/…) in projects where they have contributor.
        Cancelling a destructive job (teardown/force_crash) or retired server-build job
        requires operator. Once the System's allocation has ended (released, expired or failed),
        cancelling its teardown requires admin, because the host slot stays in use until the
        System is gone. A teardown cancelled before that is queued once more when the allocation
        ends, unless a removal of the guest that began after the teardown was requested has an
        unknown result. That also deletes the disk of a failed System, so copy the disk before the
        allocation ends. An authority-owned preactivation teardown cannot be canceled; wait for it
        to finish.
        """
        return await cancel_job(pool, current_context(), job_id)

    @app.tool(
        name="jobs.list",
        annotations=_docmeta.read_only(),
        meta={"maturity": "implemented"},
    )
    async def jobs_list(
        request: Annotated[
            _JobsListPayload | None,
            Field(description="Jobs list filters and pagination request."),
        ] = None,
    ) -> ToolResponse:
        """List the caller's jobs newest first, filterable by state/kind/investigation/system_id.

        Keyset-paginated: when ``data.truncated`` is true, pass ``data.next_cursor`` back as
        ``request.cursor`` to read the next page. Filters compose with the cursor. The ``kind``
        filter accepts active job kinds only; historical retired build jobs remain readable by id.
        The ``system_id`` filter reaches the system-scoped jobs (authorize_ssh_key,
        check_ssh_reachable) that ``investigation_id`` excludes (they carry no run_id).
        """
        request = request or _JobsListPayload()
        return await list_jobs(
            pool,
            current_context(),
            JobsListRequest(
                limit=request.limit,
                cursor=request.cursor,
                state=request.state,
                kind=request.kind,
                investigation_id=request.investigation_id,
                system_id=request.system_id,
            ),
        )
