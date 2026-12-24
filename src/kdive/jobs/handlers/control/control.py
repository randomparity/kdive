"""Worker handlers for the `control.*` plane."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Literal, NamedTuple
from uuid import UUID

from psycopg import AsyncConnection

from kdive.db.locks import (
    LockScope,
    advisory_xact_lock,
    require_top_level_transaction,
    scoped_session_advisory_lock,
)
from kdive.db.repositories import SYSTEMS, mark_attached_devices_lost
from kdive.domain.capacity.state import SystemState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import System
from kdive.domain.lifecycle.rules import TERMINAL_SYSTEM_STATES
from kdive.domain.operations.jobs import Job, JobKind, PowerAction
from kdive.jobs.context import context_from_job as job_context_from_job
from kdive.jobs.context import invocation_from_job
from kdive.jobs.models import HandlerRegistry
from kdive.jobs.payloads import PowerPayload, SystemPayload, load_payload
from kdive.jobs.provider_context import set_provider_kind, take_provider_kind
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import SystemHandleResolver
from kdive.providers.ports.lifecycle import Controller
from kdive.security import audit
from kdive.services.debug.detach import detach_audit_event, detach_system_debug_sessions
from kdive.services.effects import require_free

# A power OFF or CYCLE replaces the running device set, so hot-plugged devices are gone (ADR-0823).
_DEVICE_REPLACING_ACTIONS = frozenset({PowerAction.OFF, PowerAction.CYCLE})


class _ControlTarget(NamedTuple):
    domain_name: str
    project: str


async def _power_target(conn: AsyncConnection, system_id: UUID) -> System:
    """Resolve a non-resume power job's domain/project, re-checking ``READY`` under the SYSTEM lock.

    Every non-resume action requires ``READY`` (ADR-0320): a power job admitted while READY may
    dequeue after a ready->crashing/crashed transition, and a CRASHING (mid-force_crash) or CRASHED
    System holds crash evidence that must not be destroyed through the power path (ADR-0325).
    ``terminal=True`` because the state will not improve on retry. (`resume` has its own retry-safe
    handler; `force_crash` has its own precheck path — this is non-resume-power-only.)
    """
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        system = await SYSTEMS.get(conn, system_id)
        if system is None:
            raise CategorizedError(
                "power target system is gone",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"system_id": str(system_id)},
            )
        await require_free(conn, system_id)
        if system.state is not SystemState.READY:
            raise CategorizedError(
                "power requires a READY system; crash evidence on a non-READY system is "
                "protected from the power path",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"system_id": str(system_id), "current_status": system.state.value},
                terminal=True,
            )
        return system


async def _control_ports(
    conn: AsyncConnection,
    system_id: UUID,
    resolver: ProviderResolver,
    *,
    invocation: ProviderInvocation,
) -> tuple[Controller, SystemHandleResolver]:
    """Resolve the System's controller port and tag the provider kind for metrics."""
    binding = await resolver.binding_for_system(conn, system_id, invocation=invocation)
    set_provider_kind(binding.kind.value)
    return binding.runtime.controller, binding.runtime.system_handle


async def _power_non_resume(
    conn: AsyncConnection,
    system_id: UUID,
    resolver: ProviderResolver,
    action: PowerAction,
    *,
    invocation: ProviderInvocation,
) -> _ControlTarget:
    system = await _power_target(conn, system_id)
    control, system_handle = await _control_ports(conn, system_id, resolver, invocation=invocation)
    target = _ControlTarget(system_handle(system.id, system.domain_name), system.project)
    await asyncio.to_thread(control.power, target.domain_name, action)
    return target


async def _run_fenced_power[T](
    conn: AsyncConnection, system_id: UUID, operation: Callable[[], Awaitable[T]]
) -> T:
    """Keep the System fence through power I/O and connection cleanup on cancellation."""
    provider_kind: str | None = None

    async def fenced() -> T:
        nonlocal provider_kind
        try:
            require_top_level_transaction(conn, "operator power")
            previous_autocommit = conn.autocommit
            if not previous_autocommit:
                await conn.set_autocommit(True)
            try:
                async with scoped_session_advisory_lock(conn, LockScope.SYSTEM, system_id):
                    return await operation()
            finally:
                if not previous_autocommit:
                    await conn.set_autocommit(False)
        finally:
            provider_kind = take_provider_kind()

    task = asyncio.create_task(fenced())
    # Python 3.14 reports failures of cancelled shield waiters; drain a non-raising future.
    drain = asyncio.gather(task, return_exceptions=True)
    try:
        try:
            await asyncio.shield(drain)
        except asyncio.CancelledError:
            # to_thread survives cancellation. Keep the whole operation, including unlock and
            # connection-mode restoration, alive before propagating cancellation.
            while not drain.done():
                try:
                    await asyncio.shield(drain)
                except asyncio.CancelledError:
                    continue
            raise
        return task.result()
    finally:
        if provider_kind is not None:
            set_provider_kind(provider_kind)


async def power_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
) -> str | None:
    """Drive the domain's power and audit it; RESUME moves paused->ready, other actions no state."""
    payload = load_payload(job, PowerPayload)
    system_id = UUID(payload.system_id)
    action = payload.action
    if action is PowerAction.RESUME:
        return await _run_fenced_power(
            conn, system_id, lambda: _resume_handler(conn, job, system_id, resolver)
        )
    target = await _run_fenced_power(
        conn,
        system_id,
        lambda: _power_non_resume(
            conn, system_id, resolver, action, invocation=invocation_from_job(job)
        ),
    )
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        system = await SYSTEMS.get(conn, system_id)
        if system is None:
            raise CategorizedError(
                "power target system is gone",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"system_id": str(system_id)},
            )
        if action in _DEVICE_REPLACING_ACTIONS:
            await mark_attached_devices_lost(conn, system_id)
        await audit.record(
            conn,
            job_context_from_job(job, target.project),
            audit.AuditEvent(
                tool="control.power",
                object_kind="systems",
                object_id=system_id,
                transition=f"power:{action.value}",
                args={"system_id": str(system_id), "action": action.value},
                project=target.project,
            ),
        )
    return str(system_id)


async def _resume_handler(
    conn: AsyncConnection, job: Job, system_id: UUID, resolver: ProviderResolver
) -> str | None:
    """Resume a PAUSED System to READY, retry-safe across at-least-once redelivery (ADR-0378).

    A resume job only exists because admission saw ``PAUSED``, so a worker-time ``READY`` means a
    prior delivery already committed ``paused -> ready`` — a no-op success, never a failure. The
    provider resume is idempotent (an already-running guest is the achieved post-state), and a
    ``control.power`` fault re-raises without touching state, leaving the System ``PAUSED`` so the
    job retries — a determinate, recoverable landing (the agent can re-issue resume or tear down),
    never an eager ``FAILED`` that would wrongly condemn a healthy paused guest.
    """
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        system = await SYSTEMS.get(conn, system_id)
        if system is None:
            raise CategorizedError(
                "resume target system is gone",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"system_id": str(system_id)},
            )
        if system.state is SystemState.READY:
            return str(system_id)  # already resumed by a prior delivery; idempotent no-op
        await require_free(conn, system_id)
        if system.state is not SystemState.PAUSED:
            raise CategorizedError(
                "resume requires a paused system",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"system_id": str(system_id), "current_status": system.state.value},
                terminal=True,
            )
    control, system_handle = await _control_ports(
        conn, system_id, resolver, invocation=invocation_from_job(job)
    )
    target = _ControlTarget(system_handle(system.id, system.domain_name), system.project)
    await asyncio.to_thread(control.power, target.domain_name, PowerAction.RESUME)
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        system = await SYSTEMS.get(conn, system_id)
        if system is not None and system.state is SystemState.PAUSED:
            await SYSTEMS.update_state(conn, system_id, SystemState.READY)
            await audit.record(
                conn,
                job_context_from_job(job, target.project),
                audit.AuditEvent(
                    tool="control.power",
                    object_kind="systems",
                    object_id=system_id,
                    transition="paused->ready",
                    args={"system_id": str(system_id), "action": PowerAction.RESUME.value},
                    project=target.project,
                ),
            )
    return str(system_id)


_CrashAction = Literal["done", "finalize", "crash"]


async def _force_crash_precheck(conn: AsyncConnection, system_id: UUID) -> _CrashAction:
    """Classify a force_crash without transitioning, under the SYSTEM lock (ADR-0325).

    ``crash`` is the first attempt (READY): the caller resolves the controller, enters CRASHING,
    then fires the NMI. ``finalize`` is a retry whose CRASHING marker is already set: finalize
    only, no controller and no NMI (the marker means "NMI already dispatched"; re-firing into a
    mid-kdump guest can corrupt the dump). ``done`` is terminal, already CRASHED, or fenced for
    teardown: nothing to do.
    """
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        system = await SYSTEMS.get(conn, system_id)
        if system is None:
            raise CategorizedError(
                "force_crash target system is gone",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"system_id": str(system_id)},
            )
        if system.state in {
            *TERMINAL_SYSTEM_STATES,
            SystemState.CRASHED,
            SystemState.TEARING_DOWN,
        }:
            return "done"
        if system.state is SystemState.CRASHING:
            return "finalize"
        if system.state is SystemState.READY:
            return "crash"
        raise CategorizedError(
            "force_crash requires a READY system",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"system_id": str(system_id), "current_status": system.state.value},
            terminal=True,
        )


async def _enter_crashing(
    conn: AsyncConnection, system_id: UUID, system_handle: SystemHandleResolver
) -> _ControlTarget | None:
    """Commit READY -> CRASHING under the lock, the last DB write before the NMI (ADR-0325).

    Returns ``None`` if the state moved out of READY between the precheck and here (a raced
    teardown), so the caller skips the NMI.
    """
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        system = await SYSTEMS.get(conn, system_id)
        if system is None or system.state is not SystemState.READY:
            return None
        await require_free(conn, system_id)
        target = _ControlTarget(system_handle(system.id, system.domain_name), system.project)
        await SYSTEMS.update_state(conn, system_id, SystemState.CRASHING)
        return target


async def force_crash_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
) -> str | None:
    """Crash the guest and drive System ready->crashing->crashed + DebugSession live->detached.

    The CRASHING marker is committed under the SYSTEM lock before the unlocked NMI so the power
    path's non-READY guard refuses the System for the whole NMI-to-CRASHED window (ADR-0325). A
    retry whose marker is already set finalizes without re-firing the NMI; an NMI-call raise
    propagates (the worker requeues) and is resolved evidence-first on retry / by the reconciler.
    """
    system_id = UUID(load_payload(job, SystemPayload).system_id)
    action = await _force_crash_precheck(conn, system_id)
    if action == "done":
        return str(system_id)
    if action == "finalize":
        await _finalize_force_crash(conn, job, system_id)
        return str(system_id)
    # First attempt: resolve the controller while still READY (a failure here leaves READY),
    # then commit CRASHING as the last DB write before the NMI.
    control, system_handle = await _control_ports(
        conn, system_id, resolver, invocation=invocation_from_job(job)
    )
    target = await _enter_crashing(conn, system_id, system_handle)
    if target is None:
        return str(system_id)  # raced out of READY; nothing physical to do
    await asyncio.to_thread(control.force_crash, target.domain_name)
    await _finalize_force_crash(conn, job, system_id)
    return str(system_id)


async def _finalize_force_crash(conn: AsyncConnection, job: Job, system_id: UUID) -> None:
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        system = await SYSTEMS.get(conn, system_id)
        if system is None:
            raise CategorizedError(
                "force_crash target system is gone",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"system_id": str(system_id)},
            )
        if system.state in TERMINAL_SYSTEM_STATES:
            return
        if system.state is SystemState.CRASHING:
            await SYSTEMS.update_state(conn, system_id, SystemState.CRASHED)
            await audit.record(
                conn,
                job_context_from_job(job, system.project),
                audit.AuditEvent(
                    tool="control.force_crash",
                    object_kind="systems",
                    object_id=system_id,
                    transition="crashing->crashed",
                    args={"system_id": str(system_id)},
                    project=system.project,
                ),
            )
        await detach_sessions(conn, job, system)


async def detach_sessions(conn: AsyncConnection, job: Job, system: System) -> None:
    """Drive every non-terminal DebugSession of ``system`` to detached (audited under the job)."""
    for session_id, old_state in await detach_system_debug_sessions(conn, system):
        await audit.record(
            conn,
            job_context_from_job(job, system.project),
            detach_audit_event(system, session_id, old_state),
        )


def register_handlers(
    registry: HandlerRegistry,
    *,
    resolver: ProviderResolver,
) -> None:
    """Bind the `power`/`force_crash` job handlers."""
    registry.register(JobKind.POWER, lambda conn, job: power_handler(conn, job, resolver=resolver))
    registry.register(
        JobKind.FORCE_CRASH,
        lambda conn, job: force_crash_handler(conn, job, resolver=resolver),
    )
