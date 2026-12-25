"""The work-conserving FIFO promotion sweep + queue_timeout reaper (ADR-0069, ADR-0506).

The reconciler half of the pending-queue scheduler. :func:`promote_pending` re-runs
selection for each queued ``requested`` allocation from its persisted inputs (PCIe-aware,
cordon-skipping — the host is chosen *at promotion*, never frozen at enqueue) and promotes
the **oldest *placeable*** request per resource to ``granted``: under
``PROJECT → RESOURCE → ALLOCATION`` it replays the **shared** admission gate
(:func:`kdive.services.allocation.admission.core.admission_gate` — no forked grant path), stamps
``resource_id``, transitions ``requested → granted``, writes the ``reserved`` debit, and
sets the lease window. Each candidate runs in its own committed transaction so a sibling's
grant is observed by the next candidate's capacity replay — the per-host cap and the
per-project grant quota can never be overshot within one pass. Both sweeps therefore need a
**transaction-free** connection and assert it per candidate (ADR-0506): on a connection
already in a transaction every ``conn.transaction()`` here is a savepoint that commits
nothing and releases no advisory lock, so each candidate's locks would accumulate to the end
of the pass and the next candidate would take PROJECT while still holding the previous one's
RESOURCE and ALLOCATION — the reverse of the order ``admit`` takes them in.

Work-conserving: scanning oldest-first and re-resolving *all* matching hosts per request, a
younger request placeable on a free host is promoted even while the global-oldest waits on a
different busy host — a free host is never idled behind a request on a busy host.

A **budget recheck failure at promotion terminates** the request (``requested → failed``),
it does not re-queue (ADR-0069 Consequences) — the unique non-queueable
``ALLOCATION_DENIED``. Every other denial (host-cap full, quota full, PCIe-busy or
PCIe-config) is a **wait** (stays ``requested``); :func:`reap_queue_timeouts` terminates the
permanently-unplaceable ones to ``failed(queue_timeout)`` past the max-wait window. The
grant audit is attributed to the queued row's **original** ``(principal, agent_session)``
(ADR-0069 §4), though the sweep itself runs under the service identity.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import psycopg
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from kdive.db.locks import LockScope, advisory_xact_lock, require_top_level_transaction
from kdive.db.repositories import ALLOCATIONS
from kdive.domain.accounting.cost import Selector
from kdive.domain.capacity.state import AllocationState, ensure_transition
from kdive.domain.catalog.resources import Resource
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import Allocation
from kdive.domain.pcie import PCIeClaim, parse_match_spec
from kdive.security import audit
from kdive.security.authz.context import RequestContext
from kdive.services.accounting import ledger as accounting
from kdive.services.allocation.admission.core import (
    BUDGET_DENIAL_REASON,
    AdmissionOutcome,
    AllocationRequest,
    admission_gate,
    price_window_and_estimate,
)
from kdive.services.allocation.admission.metrics import AdmissionMetrics
from kdive.services.allocation.admission.placement import (
    PlacementRequest,
    lock_schedulable_host,
    resolve_placement_candidates,
)

_log = logging.getLogger(__name__)

# The service principal the sweep runs under; the grant audit is re-attributed to the
# queued row's original (principal, agent_session), so this names the *actor*, not the row.
SYSTEM_PROMOTION_PRINCIPAL = "system:reconciler"

_REQUESTED_VALUE = AllocationState.REQUESTED.value
_SECONDS_PER_HOUR = 3600


async def promote_pending(conn: AsyncConnection, metrics: AdmissionMetrics | None = None) -> int:
    """Promote the oldest *placeable* queued request per resource (one pass).

    Candidate-selects every ``requested`` allocation oldest-first (the partial index), then
    attempts each in its own committed transaction. Returns the number promoted to
    ``granted`` this pass. A budget recheck failure terminates a request to ``failed``
    (counted as not promoted); a per-candidate *operational* error rolls that candidate back
    and leaves it ``requested`` for the next pass without starving its siblings. A
    transaction-state fault is the one exception — it is a fault of the pass, not of the
    candidate, so it aborts the remaining candidates (see ``Raises``).

    Args:
        conn: An async connection with **no** transaction open; every transaction here is
            opened and committed by this function. On a connection already in one, each
            ``conn.transaction()`` below would be a savepoint that commits nothing and
            releases no advisory lock (ADR-0506), so that is rejected rather than run.
        metrics: The metrics sink (default the no-op); records a grant decision + the
            request→grant wait (``now - created_at``) per promoted allocation (ADR-0190 D).

    Raises:
        RuntimeError: ``conn`` is already in a transaction, on entry or between candidates.
            Candidates already committed keep their grants, but the returned count is lost
            with the pass.
    """
    metrics = metrics or AdmissionMetrics.disabled()
    require_top_level_transaction(conn, "the promotion sweep's candidate select")
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT id FROM allocations WHERE state = %s ORDER BY created_at, id",
            (_REQUESTED_VALUE,),
        )
        candidate_ids = [row["id"] for row in await cur.fetchall()]
    promoted = 0
    for alloc_id in candidate_ids:
        # Outside the try: a dirty connection means the previous candidate's transaction is
        # still open, so its PROJECT/RESOURCE/ALLOCATION locks are still held and this
        # candidate would take PROJECT while holding them — the reverse of the
        # PROJECT -> RESOURCE -> ALLOCATION total order, against a concurrent `admit`.
        # That is a pass-wide fault, not this candidate's, so it must not be logged and
        # skipped like one.
        require_top_level_transaction(conn, f"promoting queued allocation {alloc_id}")
        try:
            promoted_alloc = await _promote_one(conn, alloc_id)
        except Exception:  # noqa: BLE001 - one candidate's failure must not starve the rest
            _log.warning(
                "reconciler: promoting allocation %s failed; retry next pass",
                alloc_id,
                exc_info=True,
            )
            continue
        if promoted_alloc is not None:
            promoted += 1
            metrics.record_promotion(
                (datetime.now(UTC) - promoted_alloc.created_at).total_seconds()
            )
    return promoted


async def _promote_one(conn: AsyncConnection, alloc_id: UUID) -> Allocation | None:
    """Attempt to promote one queued allocation under PROJECT → RESOURCE → ALLOCATION.

    Returns the (pre-promotion) ``Allocation`` only when the candidate was transitioned
    ``requested → granted`` this call (the caller reads its ``created_at`` for the wait
    metric); otherwise ``None``. A budget recheck failure terminates it to ``failed`` (it is
    not re-queued); any other denial leaves it ``requested`` (a wait). A locked re-read fences
    a release that won the race (the row is no longer ``requested``).

    The read of ``project`` — needed to derive the PROJECT lock key, so it cannot itself be
    taken under that lock — runs **inside** the transaction rather than before it. Run
    before, it would open an implicit transaction on a non-autocommit connection and demote
    the ``conn.transaction()`` below to a savepoint (ADR-0506), leaving every candidate's
    locks held to the end of the pass. It takes no advisory lock, so it does not enter the
    ``PROJECT → RESOURCE → ALLOCATION`` order; the locked re-read below is what the decision
    rests on.
    """
    async with conn.transaction():
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT project FROM allocations WHERE id = %s", (alloc_id,))
            proj_row = await cur.fetchone()
        if proj_row is None:
            return None
        project: str = proj_row["project"]
        async with advisory_xact_lock(conn, LockScope.PROJECT, project):
            alloc = await ALLOCATIONS.get(conn, alloc_id)
            if alloc is None or alloc.state is not AllocationState.REQUESTED:
                return None  # a release/another pass won the race
            granted = await _place_or_terminate(conn, alloc)
            return alloc if granted else None


async def _place_or_terminate(conn: AsyncConnection, alloc: Allocation) -> bool:
    """Re-resolve candidate hosts and promote onto the first placeable one, or terminate.

    Holds the PROJECT lock (the caller). Per candidate host, under RESOURCE → ALLOCATION,
    replays the shared :func:`admission_gate`: on success grants; on a non-queueable budget
    denial terminates and stops (waiting frees no budget); on any other denial tries the
    next host. After all hosts: leave ``requested`` (a wait).

    A wait wrote nothing, so its savepoint is rolled back, which releases that host's locks. A
    placement therefore holds one host at a time, and cannot deadlock with an inventory pass that
    changes several hosts in one transaction, in its own order.
    """
    candidates = await _candidate_hosts(conn, alloc)
    for resource in candidates:
        terminated = granted = False
        async with conn.transaction() as attempt:
            terminated, granted = await _try_one_host(conn, alloc, resource)
            if not (terminated or granted):
                raise psycopg.Rollback(attempt)
        if granted:
            return True
        if terminated:
            return False
    return False


async def _try_one_host(
    conn: AsyncConnection, alloc: Allocation, resource: Resource
) -> tuple[bool, bool]:
    """Replay the gate on one host under RESOURCE → ALLOCATION; return (terminated, granted).

    ``(False, True)`` granted; ``(True, False)`` budget recheck terminated the request;
    ``(False, False)`` a wait denial (try the next host / stay queued). RESOURCE is acquired
    **before** ALLOCATION (the global order ``PROJECT → RESOURCE → ALLOCATION``, the caller
    already holds PROJECT): RESOURCE is the capacity lock admit also uses, so promotion and a
    concurrent synchronous admit on the same host serialize on it (no double-grant), and
    ALLOCATION fences the released-while-queued race.
    """
    async with (
        advisory_xact_lock(conn, LockScope.RESOURCE, resource.id),
        advisory_xact_lock(conn, LockScope.ALLOCATION, alloc.id),
    ):
        current = await lock_schedulable_host(conn, resource.id, alloc.requested_arch)
        if current is None:
            return False, False
        request = _request_from_queued(alloc, current)
        window_hours, estimate = await price_window_and_estimate(conn, request)
        gate = await admission_gate(conn, request, estimate=estimate)
        if gate.denial is None:
            granted = await _grant_queued(
                conn,
                alloc,
                resource,
                window_hours=window_hours,
                estimate=estimate,
                devices=gate.devices,
            )
            return False, granted
        if _is_budget_terminate(gate.denial):
            await _terminate(conn, alloc, resource, reason="budget_exceeded")
            return True, False
    return False, False


def _is_budget_terminate(denial: AdmissionOutcome) -> bool:
    """A budget recheck denial: ``ALLOCATION_DENIED`` with the explicit budget reason.

    The host-cap denial shares ``ALLOCATION_DENIED`` but is ``queueable`` and carries
    ``reason="at_capacity"``; the affinity denial is non-queueable but carries
    ``reason="affinity_denied"``. Routing on the explicit reason is the load-bearing
    distinction between terminate (budget) and wait (other denials).
    """
    return (
        denial.category is ErrorCategory.ALLOCATION_DENIED
        and denial.reason == BUDGET_DENIAL_REASON
        and not denial.queueable
    )


async def _grant_queued(
    conn: AsyncConnection,
    alloc: Allocation,
    resource: Resource,
    *,
    window_hours: Decimal,
    estimate: Decimal,
    devices: list[PCIeClaim],
) -> bool:
    """Stamp resource_id + lease + claim, transition requested → granted, reserve, audit.

    Returns ``True`` when this call performed the grant, ``False`` if the fenced UPDATE
    matched no row (the candidate was no longer ``requested`` — a release that holds the
    ALLOCATION lock won the race). On a no-match the reserve and audit are skipped, so a
    released-while-queued row is never charged a phantom reserve or audited a phantom grant —
    the fence is self-contained, not reliant only on the outer PROJECT lock.
    """
    now = datetime.now(UTC)
    lease_expiry = now + timedelta(seconds=int(window_hours * _SECONDS_PER_HOUR))
    ensure_transition(alloc.state, AllocationState.GRANTED)
    # PCIeClaim is a TypedDict (plain dict at runtime), already JSON-serializable.
    pcie_json = Jsonb([dict(d) for d in devices])
    async with conn.cursor() as cur:
        await cur.execute(
            "UPDATE allocations "
            "SET state = %s, resource_id = %s, lease_expiry = %s, pcie_claim = %s "
            "WHERE id = %s AND state = %s",
            (
                AllocationState.GRANTED.value,
                resource.id,
                lease_expiry,
                pcie_json,
                alloc.id,
                _REQUESTED_VALUE,
            ),
        )
        if cur.rowcount != 1:
            return False  # the row left `requested` since the locked re-read — skip writes
    granted = alloc.model_copy(
        update={
            "resource_id": resource.id,
            "state": AllocationState.GRANTED,
            "lease_expiry": lease_expiry,
            "pcie_claim": devices,
        }
    )
    await accounting.reserve(conn, granted, estimate)
    await audit.record_system(
        conn,
        principal=alloc.principal,
        agent_session=alloc.agent_session,
        event=audit.AuditEvent(
            tool="allocations.request",
            object_kind="allocations",
            object_id=alloc.id,
            transition="requested->granted",
            args={"resource_id": str(resource.id), "project": alloc.project},
            project=alloc.project,
        ),
    )
    _log.info(
        "reconciler: promoted queued allocation %s -> granted on resource %s",
        alloc.id,
        resource.id,
    )
    return True


async def _terminate(
    conn: AsyncConnection, alloc: Allocation, resource: Resource, *, reason: str
) -> None:
    """Transition requested → failed (a budget recheck terminate); audit, no ledger write."""
    await ALLOCATIONS.update_state(conn, alloc.id, AllocationState.FAILED)
    async with conn.cursor() as cur:
        await cur.execute(
            "UPDATE allocations SET failure_category = %s WHERE id = %s",
            (ErrorCategory.ALLOCATION_DENIED.value, alloc.id),
        )
    await audit.record_system(
        conn,
        principal=SYSTEM_PROMOTION_PRINCIPAL,
        agent_session=alloc.agent_session,
        event=audit.AuditEvent(
            tool="allocations.request",
            object_kind="allocations",
            object_id=alloc.id,
            transition="requested->failed",
            args={"reason": reason, "project": alloc.project, "resource_id": str(resource.id)},
            project=alloc.project,
        ),
    )
    _log.info("reconciler: queued allocation %s -> failed (%s) at promotion", alloc.id, reason)


async def _candidate_hosts(conn: AsyncConnection, alloc: Allocation) -> list[Resource]:
    """Re-resolve the schedulable placement candidates from the queued row's persisted target.

    By-id (``requested_resource_id``) yields the single named host if it is schedulable
    (``available AND NOT cordoned``); by-kind (``requested_kind``) yields every schedulable
    host of the kind, oldest-first, so selection routes around a busy/cordoned host. A
    non-schedulable target yields no candidate, so the request stays ``requested``.
    """
    try:
        for spec in alloc.requested_pcie_specs:
            parse_match_spec(spec)
    except CategorizedError as exc:
        unfiltered = await resolve_placement_candidates(
            conn,
            PlacementRequest(
                resource_id=alloc.requested_resource_id,
                kind=alloc.requested_kind,
                pool=alloc.requested_pool,
                project=alloc.project,
            ),
        )
        for resource in unfiltered.resources:
            _log.warning(
                "reconciler: skipping PCIe promotion candidate after %s for allocation %s "
                "on resource %s",
                exc.category.value,
                alloc.id,
                resource.id,
                exc_info=True,
            )
        return []
    candidates = await resolve_placement_candidates(
        conn,
        PlacementRequest(
            resource_id=alloc.requested_resource_id,
            kind=alloc.requested_kind,
            pool=alloc.requested_pool,
            pcie_specs=tuple(alloc.requested_pcie_specs),
            project=alloc.project,
            arch=alloc.requested_arch,
        ),
    )
    return candidates.resources


def _request_from_queued(alloc: Allocation, resource: Resource) -> AllocationRequest:
    """Rebuild the admission request from the queued row's persisted inputs.

    Size is the at-enqueue ``requested_*`` snapshot; the PCIe spec union is
    ``requested_pcie_specs``; queued rows do not persist a lease window, so promotion
    resolves the default window via ``resolve_window_hours(None)`` inside pricing — the
    ``window=None`` here selects that default. The ``ctx`` carries the queued row's original
    ``(principal, agent_session)`` so the gate/grant attribute correctly.
    """
    ctx = RequestContext(
        principal=alloc.principal,
        agent_session=alloc.agent_session,
        projects=(alloc.project,),
    )
    return AllocationRequest(
        ctx=ctx,
        resource=resource,
        project=alloc.project,
        selector=_selector_from_snapshot(alloc, resource),
        window=None,
        disk_gb=alloc.requested_disk_gb,
        shape=alloc.shape,
        pcie_specs=tuple(alloc.requested_pcie_specs),
        requested_kind=alloc.requested_kind,
        requested_resource_id=alloc.requested_resource_id,
        requested_pool=alloc.requested_pool,
        arch=alloc.requested_arch,
    )


def _selector_from_snapshot(alloc: Allocation, resource: Resource) -> Selector:
    vcpus = alloc.requested_vcpus
    memory_gb = alloc.requested_memory_gb
    if vcpus is None or memory_gb is None:
        missing: list[str] = []
        if vcpus is None:
            missing.append("requested_vcpus")
        if memory_gb is None:
            missing.append("requested_memory_gb")
        raise CategorizedError(
            "queued allocation is missing requested sizing snapshot",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"allocation_id": str(alloc.id), "missing": missing},
        )
    return Selector(
        vcpus=vcpus,
        memory_gb=memory_gb,
        cost_class=resource.cost_class,
    )


async def reap_queue_timeouts(
    conn: AsyncConnection, max_wait: timedelta, metrics: AdmissionMetrics | None = None
) -> int:
    """Reap queued requests never placeable past ``max_wait`` → ``failed(queue_timeout)``.

    Runs **after** the promotion step in a pass, so every aged row already had its placement
    chance this pass. Candidate-selects ``requested`` rows older than ``max_wait`` (the DB
    ``now()`` clock, no Python skew), then per row under ``PROJECT → ALLOCATION`` re-reads
    and re-validates BOTH the ``requested`` state and the age before flipping
    ``requested → failed`` with the distinct ``queue_timeout`` category — never
    ``lease_expired`` (a queued row never held a lease, ADR-0069). A row promoted by the
    earlier step (now ``granted``) is skipped by the locked re-read. Returns the count
    reaped; the credit/active_ended stamps are skipped (a queued row was never reserved).

    Args:
        conn: An async connection with **no** transaction open; every transaction here is
            opened and committed by this function. See :func:`promote_pending` — the
            savepoint demotion and its lock-ordering consequence are the same (ADR-0506).
        max_wait: The queue age past which a still-``requested`` row is terminated.
        metrics: The admission metrics sink.

    Raises:
        RuntimeError: ``conn`` is already in a transaction, on entry or between candidates.
    """
    require_top_level_transaction(conn, "the queue-timeout sweep's candidate select")
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT id, project FROM allocations WHERE state = %s AND created_at < now() - %s",
            (_REQUESTED_VALUE, max_wait),
        )
        candidates = await cur.fetchall()
    reaped = 0
    for candidate in candidates:
        # Outside the try, for the reason given in `promote_pending`: a still-open
        # transaction here holds the previous row's PROJECT + ALLOCATION locks, so this row
        # would take PROJECT out of order rather than after they released.
        require_top_level_transaction(conn, f"reaping queued allocation {candidate['id']}")
        try:
            if await _reap_one(conn, candidate["id"], candidate["project"], max_wait):
                reaped += 1
        except Exception:  # noqa: BLE001 - one row's failure must not starve the rest
            _log.warning(
                "reconciler: reaping queued allocation %s failed; retry next pass",
                candidate["id"],
                exc_info=True,
            )
    (metrics or AdmissionMetrics.disabled()).record_queue_timeout(reaped)
    return reaped


async def _reap_one(
    conn: AsyncConnection, alloc_id: UUID, project: str, max_wait: timedelta
) -> bool:
    """Flip one aged queued row to failed(queue_timeout) under PROJECT → ALLOCATION.

    The locked re-read re-validates the ``requested`` state and the age predicate so a row
    promoted or cancelled since the candidate select is skipped (it is no longer
    ``requested``), and a renewed/younger row is never reaped on a stale read.
    """
    async with (
        conn.transaction(),
        advisory_xact_lock(conn, LockScope.PROJECT, project),
        advisory_xact_lock(conn, LockScope.ALLOCATION, alloc_id),
    ):
        if not await _still_aged_requested(conn, alloc_id, max_wait):
            return False
        alloc = await ALLOCATIONS.get(conn, alloc_id)
        if alloc is None:  # Invariant: the age check matched the row.
            return False
        await ALLOCATIONS.update_state(conn, alloc_id, AllocationState.FAILED)
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE allocations SET failure_category = %s WHERE id = %s",
                (ErrorCategory.QUEUE_TIMEOUT.value, alloc_id),
            )
        await audit.record_system(
            conn,
            principal=SYSTEM_PROMOTION_PRINCIPAL,
            agent_session=alloc.agent_session,
            event=audit.AuditEvent(
                tool="reconciler.reap_queue_timeout",
                object_kind="allocations",
                object_id=alloc_id,
                transition="requested->failed",
                args={"reason": ErrorCategory.QUEUE_TIMEOUT.value, "project": project},
                project=project,
            ),
        )
    _log.info("reconciler: queued allocation %s -> failed (queue_timeout)", alloc_id)
    return True


async def _still_aged_requested(conn: AsyncConnection, alloc_id: UUID, max_wait: timedelta) -> bool:
    """Locked re-read: the row is still ``requested`` AND still older than ``max_wait``."""
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT state = %s AND created_at < now() - %s FROM allocations WHERE id = %s",
            (_REQUESTED_VALUE, max_wait, alloc_id),
        )
        row = await cur.fetchone()
    return bool(row[0]) if row is not None else False
