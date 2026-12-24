"""Record a change to a System before the call that makes it, and check for holds (#3940).

An ``effects`` row is saved before the provider call. Until it is closed it is a hold: the call may
still be changing the System, so nothing else may. ``kdive.reconciler.repairs.effects`` closes rows
whose worker did not. Lock order is the System, then the job. No lock is held during the call.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, LiteralString
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import class_row
from pydantic import SecretStr

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import Job
from kdive.serialization import JsonValue

HELD_REASON = "system_held"
HELD_DETAIL = "an earlier change to this System has not been confirmed as finished"


class EffectOperation(StrEnum):
    """The recorded operations, named after the provider port method they call."""

    PROVISION = "provision"
    TEARDOWN = "teardown"


class EffectResult(StrEnum):
    COMPLETED = "completed"
    NOTHING = "nothing"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Effect:
    """One recorded change; it holds its System while ``closed_at`` is ``None``."""

    id: UUID
    system_id: UUID
    job_id: UUID
    claim_number: int
    worker: str
    operation: str
    domain_name: str
    begun_at: datetime
    returned_at: datetime | None
    closed_at: datetime | None
    result: str | None
    closed_by: str | None


@dataclass(frozen=True, slots=True)
class Hold:
    """An unfinished change and what is already proved about it."""

    effect: Effect
    worker_ended: bool
    host_rebooted: bool

    def recovery(self) -> dict[str, JsonValue]:
        """Return the public ``data.recovery`` block: no worker, boot or host identity."""
        step = "started" if self.effect.returned_at is None else "call_returned"
        missing: list[JsonValue] = []
        if not self.worker_ended:
            missing.append("worker_ended")
        if not self.host_rebooted:
            missing.append("provider_idle")
        return {
            "object": f"systems/{self.effect.system_id}",
            "operation": self.effect.operation,
            "last_confirmed_step": f"{self.effect.operation}_{step}",
            "missing_evidence": missing,
            "next_step": self._next_step(),
        }

    def _next_step(self) -> str:
        if not self.worker_ended:
            return (
                "Wait for the call to finish. If its worker has died, ask the host operator to "
                "run worker recovery, which records that the worker ended."
            )
        if not self.host_rebooted:
            return (
                "Wait for the reconciler to ask the provider. If the hold remains, ask the host "
                "operator to reboot the System's host and start its workers again."
            )
        return "Wait for the reconciler to inspect the System and release the hold."


class SystemHeld(CategorizedError):
    """Refuse to change a System while an earlier change to it is unfinished."""

    def __init__(self, system_id: UUID) -> None:
        super().__init__(
            HELD_DETAIL,
            category=ErrorCategory.CONFLICT,
            details={"reason": HELD_REASON, "system_id": str(system_id)},
        )


class ClaimLost(CategorizedError):
    """Refuse to start a change for a job that the worker no longer holds."""

    def __init__(self, job_id: UUID) -> None:
        super().__init__(
            "the worker no longer holds this job, so it may not start a change",
            category=ErrorCategory.CONFLICT,
            details={"reason": "job_claim_lost", "job_id": str(job_id)},
        )


async def _one(conn: AsyncConnection, query: LiteralString, params: Any) -> Any:
    async with conn.transaction():
        return await (await conn.execute(query, params)).fetchone()


async def _effect(
    conn: AsyncConnection, query: LiteralString, params: tuple[Any, ...]
) -> Effect | None:
    async with conn.transaction(), conn.cursor(row_factory=class_row(Effect)) as cur:
        await cur.execute(query, params)
        return await cur.fetchone()


async def is_held(conn: AsyncConnection, system_id: UUID) -> bool:
    """Return whether an unfinished change holds the System."""
    query: LiteralString = "SELECT 1 FROM effects WHERE system_id = %s AND closed_at IS NULL"
    return await _one(conn, query, (system_id,)) is not None


async def require_free(conn: AsyncConnection, system_id: UUID) -> None:
    """Raise :class:`SystemHeld` if an unfinished change holds the System."""
    if await is_held(conn, system_id):
        raise SystemHeld(system_id)


async def read_hold(conn: AsyncConnection, system_id: UUID) -> Hold | None:
    """Return the System's hold with its proofs, for the server and reconciler only."""
    effect = await _effect(
        conn, "SELECT * FROM effects WHERE system_id = %s AND closed_at IS NULL", (system_id,)
    )
    return None if effect is None else await with_proofs(conn, effect)


async def read_job_hold(conn: AsyncConnection, job: Job) -> Hold | None:
    """Return the hold that keeps a job waiting, or that an ended job's own change left.

    A job whose worker died waits too: it still reads as running, but its lease has expired.
    """
    effect = await _effect(
        conn,
        "SELECT e.* FROM jobs j JOIN effects e ON e.id = job_hold(j.kind, j.payload) "
        "WHERE j.id = %s AND (j.state = 'queued' "
        "OR (j.state = 'running' AND j.lease_expires_at < clock_timestamp()) "
        "OR (j.state <> 'running' AND j.id = e.job_id))",
        (job.id,),
    )
    return None if effect is None else await with_proofs(conn, effect)


async def with_proofs(conn: AsyncConnection, effect: Effect) -> Hold:
    """Pair ``effect`` with what is proved about its worker and that worker's host."""
    row = await _one(
        conn, "SELECT worker_ended, host_rebooted FROM effect_proofs(%s)", (effect.id,)
    )
    return Hold(effect, *row)


async def _claim(
    conn: AsyncConnection, job_id: UUID, worker: str, number: int, credential: SecretStr
) -> str | None:
    """Lock the job for this transaction and return ``current``, ``ended`` or ``None``."""
    row = await _one(
        conn,
        "SELECT lock_job_claim(%s, %s, sha256(convert_to(%s, 'UTF8')), %s)",
        (job_id, worker, credential.get_secret_value(), number),
    )
    return row[0]


async def begin(
    conn: AsyncConnection,
    job: Job,
    system_id: UUID,
    domain_name: str,
    operation: EffectOperation,
    *,
    credential: SecretStr,
) -> Effect:
    """Save the change before the provider call, or raise if the worker may not make it.

    Raises:
        ClaimLost: The claim was taken over, or its lease expired.
        SystemHeld: Another change to the System is unfinished.
    """
    worker = job.worker_id or ""
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        if await _claim(conn, job.id, worker, job.claim_number, credential) != "current":
            raise ClaimLost(job.id)
        await require_free(conn, system_id)
        effect = await _effect(
            conn,
            "INSERT INTO effects (system_id, job_id, claim_number, worker, operation, domain_name) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING *",
            (system_id, job.id, job.claim_number, worker, operation.value, domain_name),
        )
    if effect is None:
        raise RuntimeError("saving a change returned no row")
    return effect


async def finish(
    conn: AsyncConnection,
    effect: Effect,
    result: EffectResult,
    settle: Callable[[], Awaitable[None]],
    *,
    credential: SecretStr,
) -> bool:
    """Close the change and run ``settle`` in one transaction, if the claim is still current.

    ``settle`` saves the System, job, billing and audit on ``conn``. Returns ``False``, with nothing
    saved, when the claim has ended or the change is already closed.
    """
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, effect.system_id):
        claim = await _claim(conn, effect.job_id, effect.worker, effect.claim_number, credential)
        if claim != "current" or not await _record_return(conn, effect, result):
            return False
        await settle()
    return True


async def record_return(
    conn: AsyncConnection, effect: Effect, result: EffectResult | None, *, credential: SecretStr
) -> bool:
    """Let a worker record that its own call returned, even after its job ended.

    ``result`` is set only for a definite provider reply; it closes the change. Without one the
    hold stays, but recovery then knows that the worker is finished. Nothing else is changed.
    Returns ``False`` when another claim has taken over or the change is already closed.
    """
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, effect.system_id):
        if (
            await _claim(conn, effect.job_id, effect.worker, effect.claim_number, credential)
            is None
        ):
            return False
        return await _record_return(conn, effect, result)


async def _record_return(
    conn: AsyncConnection, effect: Effect, result: EffectResult | None
) -> bool:
    row = await _one(
        conn,
        "UPDATE effects SET returned_at = COALESCE(returned_at, clock_timestamp()), "
        "closed_at = CASE WHEN %(result)s::text IS NOT NULL THEN clock_timestamp() END, "
        "result = %(result)s, "
        "closed_by = CASE WHEN %(result)s::text IS NOT NULL THEN 'worker' END "
        "WHERE id = %(id)s AND closed_at IS NULL RETURNING 1",
        {"result": None if result is None else result.value, "id": effect.id},
    )
    return row is not None
