"""Worker handler that crashes a guest and waits until the crash was seen (#3989, ADR 0902).

The recorded change covers only the call, and a call that returned does not prove a crash: a guest
can ignore the request. So the job then asks the provider, without holding the System's change open.
If it sees no crash in time, it fails, and the reconciler goes on asking.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from uuid import UUID

from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.db.repositories import SYSTEMS
from kdive.domain.capacity.state import SystemState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import System
from kdive.domain.lifecycle.rules import TERMINAL_SYSTEM_STATES
from kdive.domain.operations.jobs import Job
from kdive.jobs.context import context_from_job, invocation_from_job
from kdive.jobs.failures import describe_failure
from kdive.jobs.handlers.change_guard import crash_not_observable, require_recoverable
from kdive.jobs.handlers.recorded import complete_job, fail_job, save_end
from kdive.jobs.models import Finalized
from kdive.jobs.payloads import SystemPayload, load_payload
from kdive.jobs.provider_context import set_provider_kind
from kdive.providers.core.resolver import ProviderBinding, ProviderResolver
from kdive.providers.core.runtime import ChangeRecovery
from kdive.providers.ports.guest_crash import CrashAnswer, GuestCrashPort
from kdive.providers.ports.lifecycle import Controller
from kdive.security import audit
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.effects import (
    Effect,
    EffectOperation,
    EffectResult,
    ReturnUnsaved,
    before_call,
    begin,
    last_change_of_request,
    record_return,
    require_free,
)
from kdive.services.runs.guest_kernel import guest_unknown
from kdive.services.systems.guest_crash import (
    GuestCrash,
    crash_audit_event,
    last_request,
    save_request,
    save_seen,
)
from kdive.services.systems.reclaim import guest_is_leaving

_log = logging.getLogger(__name__)

OBSERVE_S = 60.0
"""How long the job waits for the crash. A kernel that crashes does so within a few seconds."""
OBSERVE_EVERY_S = 1.0

_ENDED = frozenset({*TERMINAL_SYSTEM_STATES, SystemState.CRASHED, SystemState.TEARING_DOWN})
_WAYS_OUT = (
    "KDIVE goes on asking, and the System becomes crashed if a crash is seen; otherwise "
    "systems.reprovision or systems.teardown removes the guest and all evidence on it"
)
_NOT_CRASHED: Mapping[CrashAnswer | None, tuple[str, str]] = {
    CrashAnswer.NOT_SEEN: (
        "crash_not_observed",
        f"the guest was asked to crash, but no crash was seen within {OBSERVE_S:.0f} seconds",
    ),
    CrashAnswer.UNKNOWN: (
        "crash_unknown",
        "the guest was asked to crash, but its provider cannot tell whether it did",
    ),
    None: (
        "crash_check_failed",
        "the guest was asked to crash, but the check whether it did failed",
    ),
}


async def force_crash_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
    secret_registry: SecretRegistry,
    incarnation_credential: SecretStr,
) -> str | Finalized:
    """Crash the guest once and drive the System ``ready -> crashing -> crashed``.

    A later attempt repeats the call only if the earlier one is proved to have done nothing.
    """
    credential = incarnation_credential
    system_id = UUID(load_payload(job, SystemPayload).system_id)
    system = await SYSTEMS.get(conn, system_id)
    if system is None:
        raise CategorizedError(
            "force_crash target system is gone",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"system_id": str(system_id)},
        )
    await require_free(conn, system_id)
    end = functools.partial(save_end, conn, job, credential=credential)
    done = functools.partial(complete_job, conn, job, str(system_id), credential=credential)
    if system.state is SystemState.CRASHED:
        return await end(system_id, EffectResult.COMPLETED, done)
    if system.state in _ENDED:
        raise _not_ready(system)
    binding = await resolver.binding_for_system(
        conn, system_id, invocation=invocation_from_job(job)
    )
    set_provider_kind(binding.kind.value)
    recovery = await require_recoverable(conn, binding, job.kind, credential=credential)
    port = binding.runtime.guest_crash
    if port is None:
        raise crash_not_observable(binding.kind)
    problem = None
    repeated = True
    if await last_change_of_request(conn, job.id, skip_nothing=True) is None:
        earlier = await _request_without_effect(conn, job, system)
        # The guest may have crashed by itself since then. Do not disturb it while it saves a dump.
        if earlier is None or await _ask(job, port, earlier) is CrashAnswer.NOT_SEEN:
            change = await _begin(
                conn, job, system, binding, port, recovery, earlier, credential=credential
            )
            problem = await _call(
                conn, change, binding.runtime.controller, recovery, credential=credential
            )
        else:
            repeated = False
    crash = await last_request(conn, system_id)
    answer = await _observe(conn, job, port, crash)
    now = await SYSTEMS.get(conn, system_id)
    if now is not None and now.state is SystemState.CRASHED:
        return await end(system_id, EffectResult.COMPLETED, done)
    if now is None or now.state in _ENDED:  # a teardown took over
        failure = _not_ready(now)
    elif crash is not None and answer is CrashAnswer.CRASHED:
        seen = functools.partial(_seen, conn, job, system_id, crash, done)
        return await end(system_id, EffectResult.COMPLETED, seen)
    else:
        failure = _not_crashed(answer, problem) if repeated else _not_repeated()
    described = describe_failure(job, failure, secret_registry)
    fail = functools.partial(fail_job, conn, job, described, credential=credential)
    return await end(system_id, EffectResult.PARTIAL, fail, failure=failure)


async def _request_without_effect(
    conn: AsyncConnection, job: Job, system: System
) -> GuestCrash | None:
    """Return what an earlier attempt of this job asked for, if it is proved to have done nothing.

    Raises:
        CategorizedError: The System is not ``ready``, and not because of this job.
    """
    if system.state is SystemState.READY:
        return None
    earlier = None
    if await last_change_of_request(conn, job.id) is not None:
        earlier = await last_request(conn, system.id)
    if earlier is None:
        raise _not_ready(system)
    return earlier


async def _begin(
    conn: AsyncConnection,
    job: Job,
    system: System,
    binding: ProviderBinding,
    port: GuestCrashPort,
    recovery: ChangeRecovery,
    earlier: GuestCrash | None,
    *,
    credential: SecretStr,
) -> Effect:
    """Record the call and where the guest is, and move the System to ``crashing``.

    Raises:
        SystemHeld: Another change is open. The job runs again later.
        CategorizedError: The guest may not be crashed now, or nobody could see that it crashed.
            Nothing was changed.
    """
    domain_name = binding.runtime.system_handle(system.id, system.domain_name)
    # The first mark stays, so that a crash between two attempts counts.
    mark = earlier.mark if earlier else await asyncio.to_thread(port.mark, domain_name)
    async with before_call(conn, job, system.id):
        await require_free(conn, system.id)
        current = await SYSTEMS.get(conn, system.id)
        if current is None or current.state is not system.state:
            raise _not_ready(current)
        if await guest_is_leaving(conn, current):
            raise CategorizedError(
                "this System is about to be torn down, so the guest was not crashed",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"reason": "system_not_ready"},
                terminal=True,
            )
        refusal = await guest_unknown(conn, system.id)
        if refusal is not None:
            raise refusal.error()
        change = await begin(
            conn,
            job,
            system.id,
            domain_name,
            EffectOperation.FORCE_CRASH,
            local_endpoint=recovery.local_endpoint,
            credential=credential,
        )
        await save_request(conn, change.id, system.id, mark)
        if current.state is SystemState.READY:
            await SYSTEMS.update_state(conn, system.id, SystemState.CRASHING)
            context = context_from_job(job, system.project)
            await audit.record(conn, context, crash_audit_event(current, "ready->crashing"))
        return change


async def _call(
    conn: AsyncConnection,
    change: Effect,
    controller: Controller,
    recovery: ChangeRecovery,
    *,
    credential: SecretStr,
) -> Exception | None:
    """Make the call and close its change; return why it failed, if it did.

    A failed call may still have reached the guest, so the caller looks for the crash either way.
    """
    problem = None
    try:
        await asyncio.to_thread(controller.force_crash, change.domain_name)
    except Exception as exc:
        if recovery.reply_lost(exc):
            raise ReturnUnsaved(change, None) from exc
        problem = exc
    result = EffectResult.COMPLETED if problem is None else EffectResult.PARTIAL
    try:
        await record_return(conn, change, result, credential=credential)
    except Exception as exc:
        raise ReturnUnsaved(change, result) from exc
    return problem


async def _observe(
    conn: AsyncConnection, job: Job, port: GuestCrashPort, crash: GuestCrash | None
) -> CrashAnswer | None:
    """Ask until the crash is seen, the time is over or the job has lost its reason.

    Returns the last answer, or ``None`` if the check itself failed.
    """
    answer = None
    deadline = time.monotonic() + OBSERVE_S
    while crash is not None:
        answer = await _ask(job, port, crash)
        if answer is CrashAnswer.CRASHED or time.monotonic() >= deadline:
            break
        await asyncio.sleep(OBSERVE_EVERY_S)
        if not await _is_waiting(conn, job):
            break
    return answer


async def _ask(job: Job, port: GuestCrashPort, crash: GuestCrash) -> CrashAnswer | None:
    try:
        return await asyncio.to_thread(port.crashed_since, crash.domain_name, crash.mark)
    except Exception:  # noqa: BLE001 - a read that fails now may succeed the next time
        _log.warning("job %s could not ask whether the guest crashed", job.id, exc_info=True)
        return None


async def _is_waiting(conn: AsyncConnection, job: Job) -> bool:
    """Whether the job still has its claim and its System is still ``crashing``."""
    async with conn.transaction():
        cursor = await conn.execute(
            "SELECT 1 FROM jobs j JOIN systems s ON s.id::text = j.payload->>'system_id' "
            "WHERE j.id = %s AND j.state = 'running' AND j.claim_number = %s "
            "AND s.state = 'crashing'",
            (job.id, job.claim_number),
        )
        return await cursor.fetchone() is not None


async def _seen(
    conn: AsyncConnection,
    job: Job,
    system_id: UUID,
    crash: GuestCrash,
    done: Callable[[], Awaitable[Job | None]],
) -> Job | None:
    """Save the crash and the end of the job. The caller holds the transaction."""
    system = await SYSTEMS.get(conn, system_id)
    if system is not None and system.state is SystemState.CRASHING:
        context = context_from_job(job, system.project)
        await save_seen(conn, system, crash, functools.partial(audit.record, conn, context))
    return await done()


def _not_ready(system: System | None) -> CategorizedError:
    return CategorizedError(
        "force_crash requires a READY system",
        category=ErrorCategory.CONFIGURATION_ERROR,
        details={
            "reason": "system_not_ready",
            "current_status": "gone" if system is None else system.state.value,
        },
        terminal=True,
    )


def _not_repeated() -> CategorizedError:
    return CategorizedError(
        "the request to crash did not reach the guest, and it was not repeated, because the guest "
        f"may have crashed by itself since; {_WAYS_OUT}",
        category=ErrorCategory.CONTROL_FAILURE,
        details={"reason": "crash_not_repeated"},
        terminal=True,
    )


def _not_crashed(answer: CrashAnswer | None, problem: Exception | None) -> CategorizedError:
    """Return the failure of a job that saw no crash. It is not retried: the call was made."""
    reason, message = _NOT_CRASHED[answer]
    called = "" if problem is None else f"; the call itself failed: {problem}"
    return CategorizedError(
        f"{message}{called}; {_WAYS_OUT}",
        category=ErrorCategory.CONTROL_FAILURE,
        details={"reason": reason},
        terminal=True,
    )
