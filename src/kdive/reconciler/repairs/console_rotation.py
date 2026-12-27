"""Reconciler dispatch of the ``console_rotate`` job for live local Systems (#892).

Each pass enqueues one ``console_rotate`` worker job per booted local-libvirt System that has no
pending/running rotation job, so the worker keeps rotating the System's growing console into
redacted part artifacts (ADR-0223) for as long as the System is live. Liveness is keyed on the
System, never on a Run's terminality: the #892 repro had a ``ready`` System whose most recent Run
had already ``succeeded`` while the in-guest workload kept emitting console — a terminal Run must
not stop rotation, which continues until the System is torn down.
"""

from __future__ import annotations

import logging
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from kdive.domain.capacity.state import JobState, SystemState
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.lifecycle.rules import TERMINAL_SYSTEM_STATES
from kdive.domain.operations.jobs import JobKind
from kdive.jobs import queue
from kdive.jobs.payloads import ConsoleRotatePayload
from kdive.reconciler.repairs.allocations import SYSTEM_RECONCILER_PRINCIPAL

_log = logging.getLogger(__name__)

# A System whose libvirt domain has booted and is not yet torn down: its console log is growing
# (or holds a captured crash), so rotation must keep running. `defined`/`provisioning` have not
# booted; `reprovisioning` is mid-rebuild with the domain down; `torn_down`/`failed` are gone.
# `restoring` (mid snapshot-revert, domain up) and `paused` (suspended guest, domain up) keep a
# live/growing console (ADR-0378).
_LIVE_SYSTEM_STATES: tuple[str, ...] = (
    SystemState.READY.value,
    SystemState.RESTORING.value,
    SystemState.PAUSED.value,
    SystemState.CRASHING.value,
    SystemState.CRASHED.value,
)
_LOCAL_PROVIDER = ResourceKind.LOCAL_LIBVIRT.value
_IN_FLIGHT_JOB_STATES: tuple[str, ...] = (JobState.QUEUED.value, JobState.RUNNING.value)

_LIVE_LOCAL_SYSTEMS_SQL = (
    "SELECT s.id, s.project FROM systems s "
    "JOIN allocations a ON a.id = s.allocation_id "
    "JOIN resources r ON r.id = a.resource_id "
    "WHERE r.kind = %s AND s.state = ANY(%s)"
)
_IN_FLIGHT_ROTATION_SQL = (
    "SELECT 1 FROM jobs WHERE kind = %s AND state = ANY(%s) AND payload->>'system_id' = %s LIMIT 1"
)
# A teardown deletes the position after it saved its end, so a worker that dies in between leaves
# it, and so does a System that failed. No rotation saves one for a System in these states.
_DELETE_GONE_CURSORS_SQL = (
    "DELETE FROM console_cursors c USING systems s WHERE s.id = c.system_id AND s.state = ANY(%s)"
)


async def _has_in_flight_rotation(conn: AsyncConnection, system_id: UUID) -> bool:
    async with conn.cursor() as cur:
        await cur.execute(
            _IN_FLIGHT_ROTATION_SQL,
            (JobKind.CONSOLE_ROTATE.value, list(_IN_FLIGHT_JOB_STATES), str(system_id)),
        )
        return await cur.fetchone() is not None


async def _enqueue_rotation(conn: AsyncConnection, system_id: UUID, project: str) -> None:
    await queue.enqueue(
        conn,
        JobKind.CONSOLE_ROTATE,
        ConsoleRotatePayload(system_id=str(system_id)),
        {"principal": SYSTEM_RECONCILER_PRINCIPAL, "agent_session": None, "project": project},
        f"console_rotate:{system_id}:{uuid4()}",
    )


async def sweep_console_rotation(conn: AsyncConnection) -> int:
    """Enqueue a ``console_rotate`` job for each live local System with none in flight.

    Selects booted local-libvirt Systems (``ready``/``crashed``, via the resource-kind join),
    skips any that already have a pending/running ``console_rotate`` job (best-effort dedup; of two
    rotations from one position only one is saved), and enqueues one job carrying the System id.
    Each enqueue carries a unique ``dedup_key`` so a new job follows once the prior one finishes —
    rotation is continuous, not one-shot. Returns the number of jobs enqueued this pass.
    """
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_LIVE_LOCAL_SYSTEMS_SQL, (_LOCAL_PROVIDER, list(_LIVE_SYSTEM_STATES)))
        candidates = await cur.fetchall()
    enqueued = 0
    for candidate in candidates:
        system_id: UUID = candidate["id"]
        async with conn.transaction():
            if await _has_in_flight_rotation(conn, system_id):
                continue
            await _enqueue_rotation(conn, system_id, candidate["project"])
        enqueued += 1
        _log.info("reconciler: live system %s -> console_rotate job enqueued", system_id)
    return enqueued


async def delete_gone_console_cursors(conn: AsyncConnection) -> int:
    """Delete the saved positions of Systems that are gone, with the guest text in them.

    A repair of its own, because ``ops.reconcile_now`` runs as the server role, which may queue
    rotations but may not delete here.
    """
    async with conn.transaction():
        return (await conn.execute(_DELETE_GONE_CURSORS_SQL, ([*TERMINAL_SYSTEM_STATES],))).rowcount


__all__ = ["delete_gone_console_cursors", "sweep_console_rotation"]
