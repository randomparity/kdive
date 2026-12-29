"""Record a change to a System before the call that makes it, and check for holds (#3940).

A change belongs to the claim of a job, or to one run of the server or reconciler (#3989).

An ``effects`` row is saved before the provider call. Until it is closed it is a hold: the call may
still be changing the System, so nothing else may. ``kdive.reconciler.repairs.effects`` closes rows
whose owner did not. Lock order is the System, then the job. No lock is held during the call.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
from typing import Any, LiteralString
from uuid import UUID

import psycopg
from psycopg import AsyncConnection
from psycopg.rows import class_row
from pydantic import SecretStr

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import mark_attached_devices_lost
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import Job
from kdive.providers.ports.work_status import RecordedChange
from kdive.serialization import JsonValue

HELD_REASON = "system_held"
UNKNOWN_RESULT_REASON = "change_result_unknown"
HELD_DETAIL = "an earlier change to this System has not been confirmed as finished"


class EffectOperation(StrEnum):
    """The recorded operations, named after the provider port method or the job that runs them.

    Only a service run makes those of the debugger, and only jobs make the others.
    """

    PROVISION = "provision"
    TEARDOWN = "teardown"
    AUTHORIZE_SSH_KEY = "authorize_ssh_key"
    INSTALL = "install"
    BOOT = "boot"
    POWER_ON = "power_on"
    POWER_OFF = "power_off"
    POWER_CYCLE = "power_cycle"
    POWER_RESET = "power_reset"
    FORCE_CRASH = "force_crash"
    DIAGNOSTIC_SYSRQ = "diagnostic_sysrq"
    CAPTURE_VMCORE = "capture_vmcore"
    DEBUG_ATTACH = "debug_attach"
    DEBUG_CONTINUE = "debug_continue"
    DEBUG_INTERRUPT = "debug_interrupt"
    DEBUG_STEP = "debug_step"
    DEBUG_BREAKPOINT = "debug_breakpoint"
    DEBUG_WATCHPOINT = "debug_watchpoint"
    DEBUG_DETACH = "debug_detach"


# The changes that create or remove a guest. Only they say whether a System still has one; a key
# change or an install happens to the guest that is there.
GUEST_CHANGES: LiteralString = "operation IN ('provision', 'teardown')"

# These replace the running device set, so hot-plugged devices are gone (ADR-0823).
_REPLACES_DEVICES = frozenset({EffectOperation.POWER_OFF, EffectOperation.POWER_CYCLE})

# The one operation whose hold ends with the proof that its worker ended (ADR 0902, amendment of
# 2026-12-26). Its call travels over a connection to one guest and ends with that guest, and adding
# the same key again is safe. That holds for no other operation.
ENDS_WITH_ITS_WORKER = EffectOperation.AUTHORIZE_SSH_KEY


class EffectResult(StrEnum):
    COMPLETED = "completed"
    NOTHING = "nothing"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Effect:
    """One recorded change; it holds its System while ``closed_at`` is ``None``.

    Its owner is a job's claim and the worker that held it, or else ``service_run``. Only the change
    of a debugger call names its session, and its caller if a user asked for it.
    """

    id: UUID
    system_id: UUID
    job_id: UUID | None
    claim_number: int | None
    worker: str | None
    operation: str
    domain_name: str
    begun_at: datetime
    returned_at: datetime | None
    closed_at: datetime | None
    result: str | None
    closed_by: str | None
    local_endpoint: str | None
    service_run: UUID | None
    requested_by: str | None
    requested_agent_session: str | None
    debug_session: UUID | None

    @property
    def call(self) -> RecordedChange:
        """Name the provider call of this change."""
        if self.job_id is None or self.claim_number is None:
            return RecordedChange.without_job(self.id, self.operation)
        return RecordedChange(self.job_id, self.claim_number, self.operation)


@dataclass(frozen=True, slots=True)
class Hold:
    """An unfinished change and what is already proved about it.

    ``worker_ended`` is about the service run if that owns the change.
    """

    effect: Effect
    worker_ended: bool
    host_rebooted: bool

    def recovery(self) -> dict[str, JsonValue]:
        """Return the public ``data.recovery`` block: no worker, boot or host identity."""
        step = "started" if self.effect.returned_at is None else "call_returned"
        missing: list[JsonValue] = []
        if not self.worker_ended:
            missing.append("worker_ended" if self.effect.service_run is None else "service_ended")
        if not self.host_rebooted and self.effect.operation != ENDS_WITH_ITS_WORKER:
            missing.append("provider_idle")
        return {
            "object": f"systems/{self.effect.system_id}",
            "operation": self.effect.operation,
            "last_confirmed_step": f"{self.effect.operation}_{step}",
            "missing_evidence": missing,
            "next_step": self._next_step(),
        }

    def _next_step(self) -> str:
        if self.effect.operation.startswith("debug_") and not self.host_rebooted:
            return (
                "Wait for the call to finish. If the server that made it has stopped, ask the host "
                "operator to start it again on the same host. If the hold remains, the virtual "
                "machine may hang, or another debugger may be attached to it. Then ask the host "
                "operator to end it by force, on libvirt with `virsh destroy`, and call runs.boot "
                "with force=true when the hold is gone."
            )
        if not self.worker_ended and self.effect.service_run is not None:
            return (
                "Wait for the call to finish. If the server or reconciler that made it has "
                "stopped, ask the host operator to start it again on the same host, which "
                "records that its earlier run ended."
            )
        if not self.worker_ended:
            return (
                "Wait for the call to finish. If its worker has died, ask the host operator to "
                "run worker recovery, which records that the worker ended."
            )
        if self.effect.operation == ENDS_WITH_ITS_WORKER:
            return "Wait for the reconciler to release the hold."
        if self.effect.local_endpoint is None:
            return "Wait for the reconciler to ask the provider whether the change has ended."
        if not self.host_rebooted:
            return (
                "Wait for the reconciler to ask the provider. If the hold remains, ask the host "
                "operator to reboot the System's host and start KDIVE on it again."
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
    """Refuse to act for a job that the worker no longer holds."""

    def __init__(self, job_id: UUID) -> None:
        super().__init__(
            "the worker no longer holds this job, so it may not change anything for it",
            category=ErrorCategory.CONFLICT,
            details={"reason": "job_claim_lost", "job_id": str(job_id)},
        )


class ServiceRunRefused(CategorizedError):
    """Refuse to start a change for a service run that is unknown, ended, or another service's."""

    def __init__(self) -> None:
        super().__init__(
            "this service run may not start a change; its start was not recorded, or its end was",
            category=ErrorCategory.CONFLICT,
            details={"reason": "service_run_refused"},
        )


class Unsaved(Exception):
    """A handler could not save where its change stands, so a hold may be left without a reason.

    The worker saves it on a new connection and then fails the job for ``__cause__``.
    """

    async def save(self, conn: AsyncConnection, *, credential: SecretStr) -> None:
        raise NotImplementedError


class ReturnUnsaved(Unsaved):
    """A provider call returned, but the end of its change was not saved."""

    def __init__(self, effect: Effect, result: EffectResult | None) -> None:
        super().__init__(f"the end of {effect.operation} change {effect.id} was not saved")
        self.effect = effect
        self.result = result

    async def save(self, conn: AsyncConnection, *, credential: SecretStr) -> None:
        await record_return(conn, self.effect, self.result, credential=credential)


class BeginUnconfirmed(Unsaved):
    """The database did not confirm that a change was saved, so its call was not made."""

    def __init__(self, job: Job, system_id: UUID) -> None:
        super().__init__(f"job {job.id} does not know whether its change was saved")
        self.job = job
        self.system_id = system_id

    async def save(self, conn: AsyncConnection, *, credential: SecretStr) -> None:
        # The lock waits for a transaction that the database is still committing.
        async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, self.system_id):
            effect = await _effect(
                conn,
                "SELECT * FROM effects WHERE job_id = %s AND claim_number = %s "
                "AND closed_at IS NULL",
                (self.job.id, self.job.claim_number),
            )
            if effect is not None:
                await _record_return(conn, effect, EffectResult.NOTHING, credential)


@asynccontextmanager
async def locked_target(
    conn: AsyncConnection, system_id: UUID, run_id: UUID | None
) -> AsyncGenerator[None]:
    """Hold the System lock, then that of the Run if there is one, in one transaction.

    Every writer of a Run takes its lock before it locks a job row.
    """
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        if run_id is None:
            yield
        else:
            async with advisory_xact_lock(conn, LockScope.RUN, run_id):
                yield


@asynccontextmanager
async def before_call(conn: AsyncConnection, job: Job, system_id: UUID) -> AsyncGenerator[None]:
    """Hold the System lock in the transaction that begins a change.

    Raises:
        BeginUnconfirmed: The database failed, perhaps after it had saved the change.
    """
    try:
        async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
            yield
    except psycopg.Error as exc:
        raise BeginUnconfirmed(job, system_id) from exc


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


async def read_stalled_hold(conn: AsyncConnection, system_id: UUID) -> Hold | None:
    """Return the System's hold, unless its worker still holds the job and is making the call.

    A service run has no lease. Its running call counts as stalled after five minutes.
    """
    effect = await _effect(
        conn,
        "SELECT * FROM effects e WHERE e.system_id = %s AND e.closed_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.id = e.job_id AND j.state = 'running' "
        "AND j.claim_number = e.claim_number AND j.lease_expires_at > clock_timestamp()) "
        "AND NOT (e.service_run IS NOT NULL "
        "AND e.begun_at > clock_timestamp() - interval '5 minutes' "
        "AND NOT (SELECT worker_ended FROM effect_proofs(e.id)))",
        (system_id,),
    )
    return None if effect is None else await with_proofs(conn, effect)


async def last_change(
    conn: AsyncConnection, system_id: UUID, *, skip_nothing: bool = False
) -> Effect | None:
    """Return the latest change that created or removed the System's guest, finished or not.

    ``skip_nothing`` leaves out changes that are known to have done nothing.
    """
    return await _effect(
        conn,
        f"SELECT * FROM effects WHERE system_id = %s AND {GUEST_CHANGES} "
        "AND NOT (%s AND result IS NOT DISTINCT FROM 'nothing') "
        "ORDER BY begun_at DESC, id DESC LIMIT 1",
        (system_id, skip_nothing),
    )


async def current_guest(conn: AsyncConnection, system_id: UUID) -> str:
    """Name the guest that a ``ready`` System has now; a new guest always gets another name.

    It is the provision that created the guest, or ``first`` if that was not recorded, because the
    guest is older than recorded changes or belongs to a provider-host authority.
    """
    row = await _one(
        conn,
        "SELECT id FROM effects WHERE system_id = %s AND operation = 'provision' "
        "ORDER BY begun_at DESC, id DESC LIMIT 1",
        (system_id,),
    )
    return "first" if row is None else str(row[0])


async def last_change_of_request(
    conn: AsyncConnection, job_id: UUID, *, skip_nothing: bool = False
) -> Effect | None:
    """Return the latest change that the job made since it was last requested, finished or not.

    A repeated request reuses its job's row but resets ``created_at``, on the same clock.
    ``skip_nothing`` leaves out changes that are known to have done nothing.
    """
    return await _effect(
        conn,
        "SELECT e.* FROM effects e JOIN jobs j ON j.id = e.job_id "
        "WHERE j.id = %s AND e.begun_at > j.created_at "
        "AND NOT (%s AND e.result IS NOT DISTINCT FROM 'nothing') "
        "ORDER BY e.begun_at DESC, e.id DESC LIMIT 1",
        (job_id, skip_nothing),
    )


async def made_in_boot(conn: AsyncConnection, effect: Effect, boot_id: str) -> bool:
    """Return whether the change was made on the host, and during the boot, that has this ID."""
    return (await _one(conn, "SELECT effect_made_in_boot(%s, %s)", (effect.id, boot_id)))[0]


async def worker_has_boot_id(conn: AsyncConnection, *, credential: SecretStr) -> bool:
    """Return whether a later reboot of this worker's host could be recognized."""
    row = await _one(
        conn,
        "SELECT COALESCE(authority_binding->>'boot_id', '') <> '' "
        "FROM authenticate_worker_incarnation(sha256(convert_to(%s, 'UTF8')))",
        (credential.get_secret_value(),),
    )
    return row is not None and row[0]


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
    """Pair ``effect`` with what is proved about its worker or service run, and about its host."""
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


async def require_claim(conn: AsyncConnection, job: Job, *, credential: SecretStr) -> None:
    """Lock the job for the caller's transaction, or raise if the worker no longer holds it.

    Raises:
        ClaimLost: The job ended or was canceled, the claim was taken over, or its lease expired.
    """
    claim = await _claim(conn, job.id, job.worker_id or "", job.claim_number, credential)
    if claim != "current":
        raise ClaimLost(job.id)


async def begin(
    conn: AsyncConnection,
    job: Job,
    system_id: UUID,
    domain_name: str,
    operation: EffectOperation,
    *,
    local_endpoint: str | None,
    credential: SecretStr,
) -> Effect:
    """Save the change before the provider call, or raise if the worker may not make it.

    ``local_endpoint`` is how the worker reaches a provider on its own host, else ``None``.

    Raises:
        ClaimLost: The claim was taken over, or its lease expired.
        SystemHeld: Another change to the System is unfinished.
    """
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        await require_free(conn, system_id)
        effect = await _effect(
            conn,
            "SELECT * FROM begin_effect("
            "%s, %s, sha256(convert_to(%s, 'UTF8')), %s, %s, %s, %s, %s)",
            (
                job.id,
                job.worker_id or "",
                credential.get_secret_value(),
                job.claim_number,
                system_id,
                operation.value,
                domain_name,
                local_endpoint,
            ),
        )
    if effect is None:
        raise ClaimLost(job.id)
    return effect


async def begin_for_service(
    conn: AsyncConnection,
    change_id: UUID,
    system_id: UUID,
    domain_name: str,
    operation: EffectOperation,
    *,
    local_endpoint: str | None,
    credential: SecretStr,
    requested_by: str | None = None,
    requested_agent_session: str | None = None,
    debug_session: UUID | None = None,
) -> Effect:
    """Save a change of the service run that ``credential`` names, before its provider call.

    The caller picks a new ``change_id``, so that it can look for the change if the reply is lost.

    Raises:
        ServiceRunRefused: The run may not start a change.
        SystemHeld: Another change to the System is unfinished.
    """
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        await _limit_idle_time(conn)
        await require_free(conn, system_id)
        effect = await _effect(
            conn,
            "SELECT * FROM begin_service_effect(%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                change_id,
                _digest(credential),
                system_id,
                operation.value,
                domain_name,
                local_endpoint,
                requested_by,
                requested_agent_session,
                debug_session,
            ),
        )
    if effect is None:
        raise ServiceRunRefused
    return effect


async def own_service_run(conn: AsyncConnection, credential: SecretStr) -> UUID | None:
    """Return the service run that ``credential`` names, or ``None`` if it has ended."""
    return (await _one(conn, "SELECT own_service_run(%s)", (_digest(credential),)))[0]


async def settle_service_change(
    conn: AsyncConnection,
    change_id: UUID,
    system_id: UUID,
    result: EffectResult,
    *,
    credential: SecretStr,
) -> bool:
    """Close a change of the run by its ID, which is all that is known when a reply was lost.

    Returns ``False`` if it was never saved or is already closed. The lock waits for a transaction
    that the database is still committing.
    """
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        await _limit_idle_time(conn)
        row = await _one(
            conn,
            "SELECT record_service_effect_return(%s, %s, %s)",
            (change_id, _digest(credential), result.value),
        )
        return row[0]


async def _limit_idle_time(conn: AsyncConnection) -> None:
    """End this transaction if its client is lost, because it keeps the run's end from being saved.

    Without a limit, the server of a client whose host lost power would wait for hours.
    """
    await conn.execute("SET LOCAL idle_in_transaction_session_timeout = '10s'")


def _digest(credential: SecretStr) -> bytes:
    return sha256(credential.get_secret_value().encode()).digest()


async def finish(
    conn: AsyncConnection,
    effect: Effect,
    result: EffectResult,
    settle: Callable[[], Awaitable[None]],
    *,
    credential: SecretStr,
    run_id: UUID | None = None,
) -> bool:
    """Close the change and run ``settle`` in one transaction, if its owner still holds it.

    ``settle`` saves the System, Run ``run_id``, job, billing and audit on ``conn``. Returns
    ``False``, with nothing saved, when the claim or service run has ended or the change is already
    closed.
    """
    async with locked_target(conn, effect.system_id, run_id):
        if not await _may_finish(conn, effect, credential) or not await _record_return(
            conn, effect, result, credential
        ):
            return False
        await settle()
    return True


async def _may_finish(conn: AsyncConnection, effect: Effect, credential: SecretStr) -> bool:
    if effect.job_id is None or effect.worker is None or effect.claim_number is None:
        return True  # recording the return checks the service run
    claim = await _claim(conn, effect.job_id, effect.worker, effect.claim_number, credential)
    return claim == "current"


async def finish_without_change(
    conn: AsyncConnection,
    job: Job,
    system_id: UUID,
    settle: Callable[[], Awaitable[None]],
    *,
    credential: SecretStr,
    run_id: UUID | None = None,
) -> bool:
    """Run ``settle`` as :func:`finish` does, for a job whose change was already completed."""
    async with locked_target(conn, system_id, run_id):
        await require_free(conn, system_id)
        claim = await _claim(conn, job.id, job.worker_id or "", job.claim_number, credential)
        if claim != "current":
            return False
        await settle()
    return True


async def record_return(
    conn: AsyncConnection, effect: Effect, result: EffectResult | None, *, credential: SecretStr
) -> bool:
    """Let a worker, even after its job ended, or a service run record that its own call returned.

    ``result`` is set only for a definite provider reply; it closes the change. Without one the
    hold stays, but recovery then knows that the caller is finished. Nothing else is changed.
    Returns ``False`` when another claim has taken over, the service run has ended or the change is
    already closed.
    """
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, effect.system_id):
        return await _record_return(conn, effect, result, credential)


async def save_lost_devices(conn: AsyncConnection, effect: Effect) -> None:
    """Mark the devices of the System as lost if ``effect``, which took place, replaced them.

    Call it in the transaction that closes the change, whatever became of its job.
    """
    if effect.operation in _REPLACES_DEVICES:
        await mark_attached_devices_lost(conn, effect.system_id)


async def _record_return(
    conn: AsyncConnection, effect: Effect, result: EffectResult | None, credential: SecretStr
) -> bool:
    query: LiteralString = "SELECT record_effect_return(%s, %s, %s)"
    if effect.service_run is not None:
        await _limit_idle_time(conn)
        query = "SELECT record_service_effect_return(%s, %s, %s)"
    found = None if result is None else result.value
    recorded = (await _one(conn, query, (effect.id, _digest(credential), found)))[0]
    # A failed call does not say whether it reached the guest. A device that is gone but counts as
    # attached can still be unplugged; one that is there but counts as lost cannot.
    if recorded and result is EffectResult.COMPLETED:
        await save_lost_devices(conn, effect)
    return recorded
