"""Replay-safe coordination for retained systemd worker incarnations (ADR-0574, ADR-0657)."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from psycopg import errors
from psycopg_pool import AsyncConnectionPool

from kdive.processes.lifecycle.systemd.systemd_diagnostics import SystemdDiagnostics
from kdive.processes.lifecycle.systemd.systemd_worker_contract import (
    LifecycleRequest,
    LifecycleResponse,
    ResponseCode,
    RetryAction,
    SlotPhase,
    SlotResult,
    WorkerSettings,
)
from kdive.processes.lifecycle.systemd.systemd_worker_inventory import (
    UntrustedInventory,
    require_trusted_inventory,
)
from kdive.processes.lifecycle.systemd.systemd_worker_runtime import (
    BootObservation,
    CommandDeadlineExceeded,
    CommandFailed,
    Deadline,
    SystemdConflict,
    SystemdUnavailable,
    UnitObservation,
    UnmanagedWorker,
    UnsettledObservation,
    WorkerUnitMismatch,
    load_slot_redaction_values,
)
from kdive.processes.lifecycle.systemd.systemd_worker_state import (
    SlotInspection,
    SlotState,
    StateConflict,
)
from kdive.worker_lifecycle.authority_store import (
    CURRENT_WORKER_FENCE_PROTOCOL,
    IncarnationConflict,
    LocalWorkerIncarnation,
    recoverable_worker_incarnations,
    register_worker_incarnation,
    terminate_worker_incarnation,
)
from kdive.worker_lifecycle.contracts import TerminationOutcome

_REQUEST_SECONDS = 120.0
_STOP_SECONDS = 45.0
_DIAGNOSTIC_SECONDS = 30.0
_POLL_SECONDS = 0.1
_SETTLE_SECONDS = 5.0
_RECOVERY_REFUSED = "recovery_refused"
_RECOVERY_UNREADABLE = "recovery_refused_unreadable_identity"
_RECOVERY_INCOHERENT = "recovery_refused_incoherent_row"
_RECOVERY_REFUSALS = {
    _RECOVERY_REFUSED: "fixed worker unit still has live processes",
    _RECOVERY_UNREADABLE: (
        "worker invocation is absent on the retained boot; reboot before recovery"
    ),
    _RECOVERY_INCOHERENT: "stored local authority binding names a different fixed worker unit",
}
_log = logging.getLogger(__name__)


class EvidenceRejected(RuntimeError):
    """PostgreSQL rejected purported terminal evidence for an exact incarnation."""


class LifecycleConflict(RuntimeError):
    """Retained and observed lifecycle facts cannot be reconciled safely."""


class _WorkerNotReady(LifecycleConflict):
    """A fixed worker unit did not reach, or did not keep, the active state."""


class LifecycleDeadlineExceeded(RuntimeError):
    """A lifecycle operation exhausted its shared absolute monotonic deadline."""


class _WorkerStillRunning(LifecycleDeadlineExceeded):
    """A signalled worker was still running when the stop deadline expired."""


class _AuthorityUnavailable(RuntimeError):
    """The exact-incarnation database authority did not complete."""


class _SchemaBehind(_AuthorityUnavailable):
    """PostgreSQL answered but lacks a function or table this checkout's migrations create."""


def _authority_failure(message: str, exc: Exception) -> _AuthorityUnavailable:
    # The witness journal is the only place the underlying cause survives: the response
    # carries a fixed message, and #2667's missing migration was indistinguishable from an outage.
    _log.error("%s cause=%s", message, type(exc).__name__)
    if isinstance(exc, (errors.UndefinedFunction, errors.UndefinedTable)):
        return _SchemaBehind(message)
    return _AuthorityUnavailable(message)


class _ActivationFailure(RuntimeError):
    """A fleet activation failed after bounded rollback of earlier slots."""

    def __init__(self, cause: Exception, cleaned: tuple[SlotState, ...]) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.cleaned = cleaned


@dataclass(frozen=True)
class _Recovery:
    record: LocalWorkerIncarnation
    outcome: TerminationOutcome


class IncarnationAuthority(Protocol):
    """Register and terminate exact immutable worker-incarnation facts."""

    async def register(self, state: SlotState, credential_hash: bytes) -> None:
        """Register one exact local-systemd incarnation and binding."""
        ...

    async def terminate(self, state: SlotState, outcome: TerminationOutcome) -> None:
        """Commit terminal evidence only for the same exact registered binding."""
        ...

    async def recoverable(self, unit: str) -> tuple[LocalWorkerIncarnation, ...]:
        """Read the complete bounded active row set for this fixed slot prefix."""
        ...

    async def release(self, record: LocalWorkerIncarnation, outcome: TerminationOutcome) -> None:
        """Release one proven-dead row with its unchanged stored authority binding."""
        ...


class SlotStorage(Protocol):
    """Crash-safe operations consumed from one fixed slot store."""

    slot: int
    unit: str
    root: Path

    def prepare(self, settings: WorkerSettings | None) -> SlotState: ...

    def load(self) -> SlotState | None: ...

    def inspect(self) -> SlotInspection: ...

    def discard_unrecoverable(self) -> bool: ...

    def persist(self, state: SlotState) -> None: ...

    def publish_release(self, state: SlotState) -> None: ...

    def discard_prepared(self, state: SlotState) -> None: ...

    def cleanup_terminated(self, state: SlotState) -> None: ...


class SystemdControl(Protocol):
    """Exact retained-unit operations consumed by the coordinator."""

    def require_inactive(self, unit: str, deadline: Deadline) -> None: ...

    def require_notify_units(self, units: Sequence[str], deadline: Deadline) -> None: ...

    def start(self, unit: str, deadline: Deadline) -> None: ...

    def observe(self, unit: str, deadline: Deadline) -> UnitObservation | BootObservation: ...

    def signal_terminate(self, unit: str, deadline: Deadline) -> None: ...

    def stop_retained(self, unit: str, deadline: Deadline) -> None: ...

    def reset_failed(self, unit: str, deadline: Deadline) -> None: ...

    def unmanaged_workers(self) -> tuple[UnmanagedWorker, ...]: ...

    def public_properties(self, unit: str, invocation_id: str, deadline: Deadline) -> str: ...

    def journal(
        self, invocation_id: str, byte_limit: int, deadline: Deadline
    ) -> str | Sequence[str]: ...


class _BudgetDeadline:
    """A child budget clipped to one caller-owned absolute deadline."""

    def __init__(self, parent: Deadline, seconds: float) -> None:
        self._parent = parent
        self._seconds = seconds
        self._parent_at_start = parent.remaining()

    def remaining(self) -> float:
        parent_remaining = self._parent.remaining()
        elapsed = max(0.0, self._parent_at_start - parent_remaining)
        return min(parent_remaining, max(0.0, self._seconds - elapsed))


class PostgresAuthority:
    """Thin witness-role adapter over the existing worker-incarnation services."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self.pool = pool

    async def register(self, state: SlotState, credential_hash: bytes) -> None:
        """Register the slot's unchanged local authority binding and current protocol."""
        binding = state.authority_binding()
        async with self.pool.connection() as connection:
            await register_worker_incarnation(
                connection,
                state.incarnation,
                "local",
                binding,
                credential_hash,
                CURRENT_WORKER_FENCE_PROTOCOL,
            )

    async def terminate(self, state: SlotState, outcome: TerminationOutcome) -> None:
        """Require PostgreSQL to accept the exact binding before reporting evidence."""
        async with self.pool.connection() as connection:
            accepted = await terminate_worker_incarnation(
                connection,
                state.incarnation,
                "local",
                state.authority_binding(),
                outcome,
            )
        if not accepted:
            raise EvidenceRejected(f"database rejected termination evidence for slot {state.slot}")

    async def recoverable(self, unit: str) -> tuple[LocalWorkerIncarnation, ...]:
        """Read active fixed-slot rows through the witness-role accessor (ADR-0667)."""
        async with self.pool.connection() as connection:
            return await recoverable_worker_incarnations(connection, unit)

    async def release(self, record: LocalWorkerIncarnation, outcome: TerminationOutcome) -> None:
        """Keep the existing exact-binding termination check for a recovered row."""
        async with self.pool.connection() as connection:
            accepted = await terminate_worker_incarnation(
                connection,
                record.incarnation,
                record.authority_kind,
                record.authority_binding,
                outcome,
            )
        if not accepted:
            raise EvidenceRejected("database rejected stored worker termination evidence")


class SystemdWorkerLifecycle:
    """Converge the fixed worker fleet without discarding uncertain evidence."""

    def __init__(
        self,
        *,
        stores: Sequence[SlotStorage],
        runtime: SystemdControl,
        authority: IncarnationAuthority,
        wait: Callable[[float], None] = time.sleep,
        load_redaction_values: Callable[[Path, int], tuple[str, ...]] = (
            load_slot_redaction_values
        ),
        check_inventory: Callable[[str], None] = require_trusted_inventory,
    ) -> None:
        if tuple(store.slot for store in stores) != tuple(range(1, 9)):
            raise ValueError("lifecycle requires the eight ordered fixed slot stores")
        self._stores = tuple(stores)
        self._runtime = runtime
        self._authority = authority
        self._wait = wait
        self._load_redaction_values = load_redaction_values
        self._check_inventory = check_inventory
        self._diagnostics = SystemdDiagnostics(
            stores=self._stores,
            runtime=self._runtime,
            load_redaction_values=load_redaction_values,
            systemd_call=self._systemd_call,
            store_call=self._store_call,
            state_failures=(LifecycleDeadlineExceeded, StateConflict, OSError),
            acquisition_failures=(
                LifecycleDeadlineExceeded,
                CommandDeadlineExceeded,
                StateConflict,
                OSError,
            ),
        )

    async def start(self, request: LifecycleRequest, deadline: Deadline) -> LifecycleResponse:
        """Replace the current fleet, replaying retained generations before activation."""
        operation_deadline = _BudgetDeadline(deadline, _REQUEST_SECONDS)
        if request.operation != "start" or request.worker_count is None:
            return _invalid_start_response()
        inventory = request.settings.systems_toml if request.settings is not None else None
        if inventory is not None:
            # Before any slot is touched: a rejected inventory leaves the current fleet as it was.
            try:
                self._check_inventory(inventory)
            except UntrustedInventory as exc:
                return LifecycleResponse(
                    ok=False,
                    code="invalid_request",
                    message=str(exc),
                    retry_action="correct_request",
                )
        try:
            unmanaged = self._systemd_call(operation_deadline, self._runtime.unmanaged_workers)
            if unmanaged:
                raise LifecycleConflict("unmanaged worker processes require operator recovery")
            units = tuple(store.unit for store in self._stores)
            self._systemd_call(
                operation_deadline, self._runtime.require_notify_units, units, operation_deadline
            )
            await self._replace_current_fleet(operation_deadline)
            states = await self._activate_fleet(request, operation_deadline)
        except _ActivationFailure as exc:
            return self._failure_response(exc.cause, operation_deadline, additional=exc.cleaned)
        except Exception as exc:
            return self._failure_response(exc, operation_deadline)
        return _ok_response("worker fleet started", tuple(_result(state) for state in states))

    async def status(self, deadline: Deadline) -> LifecycleResponse:
        """Record exact terminal observations while retaining every diagnostic source."""
        operation_deadline = _BudgetDeadline(deadline, _REQUEST_SECONDS)
        states: list[SlotState] = []
        try:
            for store in self._stores:
                state = self._store_call(operation_deadline, store.load)
                if state is not None:
                    states.append(await self._status_slot(store, state, operation_deadline))
        except Exception as exc:
            return self._failure_response(exc, operation_deadline)
        return _ok_response("worker fleet status", tuple(_result(state) for state in states))

    async def stop(self, deadline: Deadline) -> LifecycleResponse:
        """Stop the current fleet and clean only database-evidenced incarnations."""
        operation_deadline = _BudgetDeadline(deadline, _REQUEST_SECONDS)
        try:
            terminated = await self._stop_current_fleet(operation_deadline)
        except Exception as exc:
            return self._failure_response(exc, operation_deadline)
        return _ok_response("worker fleet stopped", tuple(_result(state) for state in terminated))

    async def diagnostics(self, deadline: Deadline) -> LifecycleResponse:
        """Delegate bounded, non-mutating diagnostic capture."""
        operation_deadline = _BudgetDeadline(deadline, _REQUEST_SECONDS)
        diagnostic_deadline = _BudgetDeadline(operation_deadline, _DIAGNOSTIC_SECONDS)
        return self._diagnostics.capture(diagnostic_deadline)

    async def recover(self, deadline: Deadline) -> LifecycleResponse:
        """Retire every slot proven dead and release the identity its failed unit retains.

        ADR-0657 permits clearing the on-disk slot facts and releasing the fence for a slot
        proven dead, and forbids fabricating a ``TerminationOutcome``. Every outcome published
        here is derived by ``_identity_outcome`` against the stored row's identity (ADR-0667).
        Every applicable local row is classified before the first release, including siblings
        of valid retained state; an unclassifiable row preserves every fence and file.
        What ``stop`` cannot reach is the unit itself: it is left ``failed`` holding the
        ``InvocationID`` that ``require_inactive`` refuses, and only ``reset-failed`` clears it.
        """
        operation_deadline = _BudgetDeadline(deadline, _REQUEST_SECONDS)
        stop_deadline = _BudgetDeadline(operation_deadline, _STOP_SECONDS)
        results: list[SlotResult] = []
        try:
            unmanaged = self._systemd_call(operation_deadline, self._runtime.unmanaged_workers)
            if unmanaged:
                raise LifecycleConflict("unmanaged worker processes require operator recovery")
            for store in self._stores:
                result = await self._recover_slot(store, operation_deadline, stop_deadline)
                if result is not None:
                    results.append(result)
        except Exception as exc:
            return _with_completed_slots(
                self._failure_response(exc, operation_deadline), tuple(results)
            )
        refused = {result.code for result in results if result.code in _RECOVERY_REFUSALS}
        if refused:
            return LifecycleResponse(
                ok=False,
                code="conflict",
                message=(
                    "recovery refused a fixed worker unit with live processes"
                    if refused == {_RECOVERY_REFUSED}
                    else "recovery refused unclassifiable fixed worker slot evidence"
                ),
                retry_action="operator_recovery",
                slots=tuple(results),
            )
        return _ok_response("worker slots recovered", tuple(results))

    async def _recover_slot(
        self, store: SlotStorage, deadline: Deadline, stop_deadline: Deadline
    ) -> SlotResult | None:
        observation = self._observe(store.unit, stop_deadline)
        if observation.unit != store.unit:
            raise LifecycleConflict("systemd returned a foreign unit observation")
        retained_identity = isinstance(observation, UnitObservation)
        if retained_identity:
            if observation.membership == "unknown":
                raise SystemdUnavailable("worker cgroup membership is unavailable")
            if observation.membership == "populated":
                return SlotResult(
                    slot=store.slot,
                    unit=store.unit,
                    code=_RECOVERY_REFUSED,
                    message="fixed worker unit still has live processes",
                )
        inspection = self._store_call(stop_deadline, store.inspect)
        recovery = await self._recover_rows(store, observation, deadline)
        if isinstance(recovery, SlotResult):
            return recovery
        state = inspection.state
        if retained_identity and (state is None or state.phase is not SlotPhase.TERMINATED):
            # A successful RemainAfterExit unit remains active/exited until stopped. Its proven
            # dead fence rows were released above, but its retained identity must be cleared
            # before removing the facts that let ordinary stop reach this slot.
            self._systemd_call(
                stop_deadline, self._runtime.stop_retained, store.unit, stop_deadline
            )
        if state is not None and state.phase is SlotPhase.PREPARED:
            # This generation holds no fence; older active siblings were still classified and
            # released above, before discarding any of this generation's facts.
            self._store_call(stop_deadline, store.discard_prepared, state)
            removed = True
        elif state is not None and state.phase is SlotPhase.TERMINATED:
            self._post_evidence_cleanup(store, state, stop_deadline)
            removed = True
        else:
            removed = self._store_call(stop_deadline, store.discard_unrecoverable)
        if retained_identity and observation.active_state == "failed":
            # `stop` does not clear a failed unit's identity. `reset-failed` is a no-op for a
            # successful retained unit, which the preceding stop has already cleared.
            self._systemd_call(stop_deadline, self._runtime.reset_failed, store.unit, stop_deadline)
        if state is not None:
            return SlotResult(
                slot=store.slot,
                unit=store.unit,
                phase=state.phase if state.phase is SlotPhase.PREPARED else SlotPhase.TERMINATED,
            )
        if removed or recovery:
            return SlotResult(
                slot=store.slot, unit=store.unit, message="cleared residual slot facts"
            )
        if retained_identity:
            return SlotResult(
                slot=store.slot, unit=store.unit, message="cleared the retained unit identity"
            )
        return None

    async def _recover_rows(
        self,
        store: SlotStorage,
        observation: UnitObservation | BootObservation,
        deadline: Deadline,
    ) -> tuple[_Recovery, ...] | SlotResult:
        try:
            records = await self._authority_call(
                deadline, lambda: self._authority.recoverable(store.unit)
            )
            recovery = _classify_recovery(store, records, observation)
            if isinstance(recovery, SlotResult):
                return recovery
            for item in recovery:
                await self._authority_call(
                    deadline, lambda item=item: self._authority.release(item.record, item.outcome)
                )
        except EvidenceRejected, LifecycleDeadlineExceeded, IncarnationConflict:
            raise
        except Exception as exc:
            raise _authority_failure("worker recovery authority unavailable", exc) from exc
        return recovery

    async def _replace_current_fleet(self, deadline: Deadline) -> None:
        bound: list[tuple[SlotStorage, SlotState]] = []
        terminated: list[tuple[SlotStorage, SlotState]] = []
        for store in self._stores:
            state = self._store_call(deadline, store.load)
            if state is None:
                continue
            state = await self._reconcile_for_start(store, state, deadline)
            if state.phase is SlotPhase.STARTED:
                bound.append((store, state))
            elif state.phase is SlotPhase.TERMINATED:
                terminated.append((store, state))
        stop_deadline = _BudgetDeadline(deadline, _STOP_SECONDS)
        newly_terminated = await self._stop_bound_states(tuple(bound), deadline, stop_deadline)
        terminated.extend(zip((store for store, _ in bound), newly_terminated, strict=True))
        for store, state in terminated:
            self._post_evidence_cleanup(store, state, stop_deadline)

    async def _activate_fleet(
        self, request: LifecycleRequest, deadline: Deadline
    ) -> tuple[SlotState, ...]:
        if request.worker_count is None:
            raise ValueError("validated start request has no worker count")
        activated: list[tuple[SlotStorage, SlotState]] = []
        for store in self._stores[: request.worker_count]:
            try:
                self._systemd_call(deadline, self._runtime.require_inactive, store.unit, deadline)
                prepared = self._store_call(deadline, store.prepare, request.settings)
                state = await self._reconcile_prepared(store, prepared, deadline)
                if state.phase is not SlotPhase.STARTED:
                    raise _WorkerNotReady(
                        f"{store.unit} stopped before activation: its gate refused the start or "
                        "did not report ready in time; read the unit journal, and if the unit and "
                        "the gate come from different installs, reinstall the unit and the gate "
                        "together"
                    )
                activated.append((store, state))
            except Exception as exc:
                cleaned = await self._rollback_activated(activated, deadline)
                raise _ActivationFailure(exc, cleaned) from exc
        return tuple(state for _, state in activated)

    async def _rollback_activated(
        self, activated: list[tuple[SlotStorage, SlotState]], deadline: Deadline
    ) -> tuple[SlotState, ...]:
        if not activated:
            return ()
        cleaned: list[SlotState] = []
        try:
            stop_deadline = _BudgetDeadline(deadline, _STOP_SECONDS)
            terminated = await self._stop_bound_states(tuple(activated), deadline, stop_deadline)
            for (store, _), state in zip(activated, terminated, strict=True):
                self._post_evidence_cleanup(store, state, stop_deadline)
                cleaned.append(state)
        except Exception as exc:
            _log.error(
                "systemd activation rollback failed cause=%s cleaned_slots=%s",
                type(exc).__name__,
                [state.slot for state in cleaned],
            )
            return tuple(cleaned)
        return tuple(cleaned)

    async def _reconcile_for_start(
        self, store: SlotStorage, state: SlotState, deadline: Deadline
    ) -> SlotState:
        if state.phase is SlotPhase.PREPARED:
            return await self._reconcile_prepared(store, state, deadline)
        if state.phase is SlotPhase.GATED:
            return await self._reconcile_gated(store, state, deadline)
        if state.phase is SlotPhase.REGISTERED:
            return await self._reconcile_registered(store, state, deadline)
        if state.phase is SlotPhase.STARTED:
            return await self._reconcile_started(store, state, deadline)
        return self._reconcile_terminated(state)

    async def _reconcile_prepared(
        self, store: SlotStorage, state: SlotState, deadline: Deadline
    ) -> SlotState:
        failure: CommandFailed | None = None
        try:
            self._systemd_call(deadline, self._runtime.start, state.unit, deadline)
        except CommandFailed as exc:
            failure = exc
        observation = self._observe(state.unit, deadline)
        # A gate that never reported ready fails the start job, and systemd then holds its exit
        # facts. Without those facts the failed command itself is all that is known.
        ended = isinstance(observation, UnitObservation) and observation.membership == "empty"
        if failure is not None and not ended:
            raise failure
        observation = _require_prepared_observation(state, observation)
        gated = state.model_copy(
            update={
                "phase": SlotPhase.GATED,
                "boot_id": observation.boot_id,
                "invocation_id": observation.invocation_id,
            }
        )
        self._store_call(deadline, store.persist, gated)
        return await self._reconcile_gated(store, gated, deadline, observation=observation)

    async def _reconcile_gated(
        self,
        store: SlotStorage,
        state: SlotState,
        deadline: Deadline,
        *,
        observation: UnitObservation | None = None,
    ) -> SlotState:
        observed = observation or self._observe(state.unit, deadline)
        terminal = _terminal_observation(state, observed)
        await self._register(state, deadline)
        registered = state.model_copy(update={"phase": SlotPhase.REGISTERED})
        self._store_call(deadline, store.persist, registered)
        if terminal is not None:
            return await self._publish_termination(store, registered, terminal, deadline)
        return await self._reconcile_registered(store, registered, deadline)

    async def _reconcile_registered(
        self, store: SlotStorage, state: SlotState, deadline: Deadline
    ) -> SlotState:
        observation = self._observe(state.unit, deadline)
        terminal = _terminal_observation(state, observation)
        if terminal is not None:
            return await self._publish_termination(store, state, terminal, deadline)
        _require_active(state, observation)
        self._store_call(deadline, store.publish_release, state)
        released = self._observe(state.unit, deadline)
        terminal = _terminal_observation(state, released)
        if terminal is not None:
            return await self._publish_termination(store, state, terminal, deadline)
        _require_active(state, released)
        started = state.model_copy(update={"phase": SlotPhase.STARTED})
        self._store_call(deadline, store.persist, started)
        return started

    async def _reconcile_started(
        self, store: SlotStorage, state: SlotState, deadline: Deadline
    ) -> SlotState:
        observation = self._observe(state.unit, deadline)
        terminal = _terminal_observation(state, observation)
        if terminal is None:
            return state
        return await self._publish_termination(store, state, terminal, deadline)

    @staticmethod
    def _reconcile_terminated(state: SlotState) -> SlotState:
        if state.phase is not SlotPhase.TERMINATED:
            raise LifecycleConflict("terminated reconciliation requires terminated state")
        return state

    async def _status_slot(
        self, store: SlotStorage, state: SlotState, deadline: Deadline
    ) -> SlotState:
        if state.phase in {SlotPhase.PREPARED, SlotPhase.TERMINATED}:
            return state
        observation = self._observe(state.unit, deadline)
        terminal = _terminal_observation(state, observation)
        if terminal is None:
            return state
        if state.phase is SlotPhase.GATED:
            await self._register(state, deadline)
            state = state.model_copy(update={"phase": SlotPhase.REGISTERED})
            self._store_call(deadline, store.persist, state)
        return await self._publish_termination(store, state, terminal, deadline)

    async def _stop_current_fleet(self, deadline: Deadline) -> tuple[SlotState, ...]:
        bound: list[tuple[SlotStorage, SlotState]] = []
        terminated: list[tuple[SlotStorage, SlotState]] = []
        discarded: list[SlotState] = []
        stop_deadline = _BudgetDeadline(deadline, _STOP_SECONDS)
        for store in self._stores:
            state = self._store_call(stop_deadline, store.load)
            if state is None:
                continue
            if state.phase is SlotPhase.PREPARED:
                adopted = self._resolve_prepared_for_stop(store, state, stop_deadline)
                if adopted is None:
                    discarded.append(state)
                    continue
                state = adopted
            if state.phase is SlotPhase.TERMINATED:
                terminated.append((store, state))
                continue
            observation = self._observe(state.unit, stop_deadline)
            outcome = _terminal_observation(state, observation)
            if outcome is not None:
                state = await self._terminate_for_stop(store, state, outcome, deadline)
                terminated.append((store, state))
            else:
                bound.append((store, state))
        newly_terminated = await self._stop_bound_states(tuple(bound), deadline, stop_deadline)
        terminated.extend(zip((store for store, _ in bound), newly_terminated, strict=True))
        for store, state in terminated:
            self._post_evidence_cleanup(store, state, stop_deadline)
        return tuple(
            sorted((*discarded, *(state for _, state in terminated)), key=lambda state: state.slot)
        )

    def _resolve_prepared_for_stop(
        self, store: SlotStorage, state: SlotState, deadline: Deadline
    ) -> SlotState | None:
        try:
            self._systemd_call(deadline, self._runtime.require_inactive, state.unit, deadline)
        except SystemdConflict:
            pass
        else:
            self._store_call(deadline, store.discard_prepared, state)
            return None
        observation = self._observe(state.unit, deadline)
        observation = _require_prepared_observation(state, observation)
        gated = state.model_copy(
            update={
                "phase": SlotPhase.GATED,
                "boot_id": observation.boot_id,
                "invocation_id": observation.invocation_id,
            }
        )
        self._store_call(deadline, store.persist, gated)
        return gated

    async def _stop_bound_states(
        self,
        states: tuple[tuple[SlotStorage, SlotState], ...],
        deadline: Deadline,
        stop_deadline: Deadline,
    ) -> tuple[SlotState, ...]:
        for _, state in states:
            self._systemd_call(
                stop_deadline,
                self._runtime.signal_terminate,
                state.unit,
                stop_deadline,
            )
        terminated: list[SlotState] = []
        for store, state in states:
            outcome = self._wait_for_terminal(state, stop_deadline)
            terminated.append(await self._terminate_for_stop(store, state, outcome, deadline))
        return tuple(terminated)

    def _wait_for_terminal(self, state: SlotState, deadline: Deadline) -> TerminationOutcome:
        seen_running = False
        try:
            while True:
                observation = self._observe(state.unit, deadline)
                outcome = _terminal_observation(state, observation)
                if outcome is not None:
                    return outcome
                seen_running = True
                self._wait(min(_POLL_SECONDS, deadline.remaining()))
        except (LifecycleDeadlineExceeded, CommandDeadlineExceeded) as exc:
            if not seen_running:
                raise
            raise _WorkerStillRunning(
                f"{state.unit} has not exited within the stop time limit and is still finishing "
                "its job; wait for the job to finish, then run the same command again. If it never "
                "exits, see 'Stopping a busy worker' in the live-stack runbook"
            ) from exc

    async def _terminate_for_stop(
        self,
        store: SlotStorage,
        state: SlotState,
        outcome: TerminationOutcome,
        deadline: Deadline,
    ) -> SlotState:
        if state.phase is SlotPhase.GATED:
            await self._register(state, deadline)
            state = state.model_copy(update={"phase": SlotPhase.REGISTERED})
            self._store_call(deadline, store.persist, state)
        return await self._publish_termination(store, state, outcome, deadline)

    async def _publish_termination(
        self,
        store: SlotStorage,
        state: SlotState,
        outcome: TerminationOutcome,
        deadline: Deadline,
    ) -> SlotState:
        await self._terminate(state, outcome, deadline)
        terminated = state.model_copy(update={"phase": SlotPhase.TERMINATED, "outcome": outcome})
        self._store_call(deadline, store.persist, terminated)
        return terminated

    def _post_evidence_cleanup(
        self, store: SlotStorage, state: SlotState, deadline: Deadline
    ) -> None:
        if state.phase is not SlotPhase.TERMINATED:
            raise LifecycleConflict("cleanup requires persisted terminal evidence")
        self._systemd_call(deadline, self._runtime.stop_retained, state.unit, deadline)
        self._store_call(deadline, store.cleanup_terminated, state)

    async def _register(self, state: SlotState, deadline: Deadline) -> None:
        try:
            await self._authority_call(
                deadline,
                lambda: self._authority.register(state, bytes.fromhex(state.credential_hash)),
            )
        except EvidenceRejected:
            raise
        except LifecycleDeadlineExceeded:
            raise
        except IncarnationConflict:
            raise
        except Exception as exc:
            raise _authority_failure("worker registration authority unavailable", exc) from exc

    async def _terminate(
        self, state: SlotState, outcome: TerminationOutcome, deadline: Deadline
    ) -> None:
        try:
            await self._authority_call(deadline, lambda: self._authority.terminate(state, outcome))
        except EvidenceRejected:
            raise
        except LifecycleDeadlineExceeded:
            raise
        except IncarnationConflict:
            # No current `IncarnationAuthority.terminate` backend raises this — only
            # `register`'s unique-violation path does today. Kept for symmetry with
            # `_register` and as forward defense for the recovery-termination path
            # issue #2488 adds, so a future fence-checked terminate does not fall
            # through to `_AuthorityUnavailable` the way registration once did.
            raise
        except Exception as exc:
            raise _authority_failure("worker termination authority unavailable", exc) from exc

    async def _authority_call[T](
        self,
        deadline: Deadline,
        operation: Callable[[], Coroutine[Any, Any, T]],
    ) -> T:
        remaining = _require_time(deadline)
        try:
            result = await asyncio.wait_for(operation(), timeout=remaining)
        except TimeoutError as exc:
            raise LifecycleDeadlineExceeded("database operation exceeded request deadline") from exc
        _require_time(deadline)
        return result

    def _observe(self, unit: str, deadline: Deadline) -> UnitObservation | BootObservation:
        """Read one unit, and read it again while systemd has not recorded its exit.

        The bound ends in ``UnsettledObservation``, never in an assumed outcome.
        """
        settle = _BudgetDeadline(deadline, _SETTLE_SECONDS)
        while True:
            try:
                return self._systemd_call(deadline, self._runtime.observe, unit, deadline)
            except UnsettledObservation:
                if settle.remaining() <= 0:
                    raise
            self._wait(min(_POLL_SECONDS, settle.remaining()))

    @staticmethod
    def _systemd_call(deadline: Deadline, operation: Callable[..., Any], *args: object) -> Any:
        _require_time(deadline)
        try:
            result = operation(*args)
        except Exception as exc:
            if deadline.remaining() <= 0:
                raise LifecycleDeadlineExceeded(
                    "systemd operation exceeded request deadline"
                ) from exc
            raise
        _require_time(deadline)
        return result

    @staticmethod
    def _store_call(deadline: Deadline, operation: Callable[..., Any], *args: object) -> Any:
        _require_time(deadline)
        try:
            result = operation(*args)
        except Exception as exc:
            if deadline.remaining() <= 0:
                raise LifecycleDeadlineExceeded("slot operation exceeded request deadline") from exc
            raise
        _require_time(deadline)
        return result

    def _failure_response(
        self,
        error: Exception,
        deadline: Deadline,
        *,
        diagnostic: bool = False,
        additional: tuple[SlotState, ...] = (),
    ) -> LifecycleResponse:
        code, action, message = _map_failure(error, diagnostic=diagnostic)
        if not isinstance(error, _AuthorityUnavailable):  # _authority_failure already logged it
            cause = _cause_chain(error)
            _log.error("worker lifecycle request failed code=%s cause=%s", code, cause)
        return LifecycleResponse(
            ok=False,
            code=code,
            message=message,
            retry_action=action,
            slots=self._retained_results(code, deadline, additional=additional),
        )

    def _retained_results(
        self,
        code: str,
        deadline: Deadline,
        *,
        additional: tuple[SlotState, ...] = (),
    ) -> tuple[SlotResult, ...]:
        results = {state.slot: _result(state, code=code) for state in additional}
        for store in self._stores:
            if deadline.remaining() <= 0:
                break
            try:
                state = self._store_call(deadline, store.load)
            except LifecycleDeadlineExceeded:
                break
            except Exception:
                results[store.slot] = SlotResult(
                    slot=store.slot, unit=store.unit, code=code, message="unreadable"
                )
            else:
                if state is not None:
                    results[store.slot] = _result(state, code=code)
        return tuple(results[slot] for slot in sorted(results))


def _cause_chain(error: BaseException) -> str:
    """Name an error and its causes for the service journal without foreign messages.

    Only errors this package writes carry their message: any other text can hold a credential,
    an environment value or a command line.
    """
    authored = (EvidenceRejected, LifecycleConflict, LifecycleDeadlineExceeded, StateConflict)
    authored += (SystemdConflict, SystemdUnavailable)
    links: list[str] = []
    seen: set[int] = set()
    link: BaseException | None = error
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        name = type(link).__name__
        links.append(f"{name}: {link}" if isinstance(link, authored) else name)
        link = link.__cause__ or link.__context__
    return " <- ".join(links)


def _require_time(deadline: Deadline) -> float:
    remaining = deadline.remaining()
    if remaining <= 0:
        raise LifecycleDeadlineExceeded("lifecycle request deadline exceeded")
    return remaining


def _require_prepared_observation(
    state: SlotState, observation: UnitObservation | BootObservation
) -> UnitObservation:
    if observation.unit != state.unit:
        raise LifecycleConflict("systemd returned a foreign unit observation")
    if isinstance(observation, BootObservation):
        raise SystemdUnavailable("prepared worker has no exact systemd invocation")
    if observation.membership == "unknown":
        raise SystemdUnavailable("worker cgroup membership is unavailable")
    return observation


def _require_active(state: SlotState, observation: UnitObservation | BootObservation) -> None:
    """Require the active state that a ``Type=notify`` unit reaches only when its gate is ready."""
    if not isinstance(observation, UnitObservation) or observation.active_state != "active":
        raise _WorkerNotReady(
            f"{state.unit} is not active: its gate has not reported ready, or the unit is stopping"
        )


def _terminal_observation(
    state: SlotState, observation: UnitObservation | BootObservation
) -> TerminationOutcome | None:
    outcome = _identity_outcome(
        unit=state.unit,
        boot_id=state.boot_id,
        invocation_id=state.invocation_id,
        observation=observation,
    )
    if (
        isinstance(observation, UnitObservation)
        and observation.boot_id == state.boot_id
        and observation.invocation_id != state.invocation_id
    ):
        # Logged because this is the only trace an out-of-band restart leaves: the outcome is the
        # same `killed` any unobservable termination gets, and the same request deletes the slot
        # files that would otherwise carry the timeline.
        _log.warning(
            "retained worker invocation was replaced out of band unit=%s slot=%d "
            "retained_invocation=%s observed_invocation=%s",
            state.unit,
            state.slot,
            state.invocation_id,
            observation.invocation_id,
        )
    return outcome


def _identity_outcome(
    *,
    unit: str,
    boot_id: str | None,
    invocation_id: str | None,
    observation: UnitObservation | BootObservation,
) -> TerminationOutcome | None:
    if observation.unit != unit:
        raise LifecycleConflict("systemd returned a foreign unit observation")
    if boot_id is None or invocation_id is None:
        raise LifecycleConflict("bound lifecycle phase has no exact invocation")
    if observation.boot_id != boot_id:
        return "killed"
    if isinstance(observation, BootObservation):
        raise SystemdUnavailable("worker invocation is absent on the retained boot")
    if observation.invocation_id != invocation_id:
        # A unit gets a new invocation only after leaving an inactive state. The successor
        # therefore proves the retained invocation ended, but its exit facts and membership
        # cannot describe that retained invocation (ADR-0657, amending ADR-0574).
        return "killed"
    if observation.membership == "unknown":
        raise SystemdUnavailable("worker cgroup membership is unavailable")
    if observation.membership == "populated":
        return None
    return _outcome(observation)


def _classify_recovery(
    store: SlotStorage,
    records: tuple[LocalWorkerIncarnation, ...],
    observation: UnitObservation | BootObservation,
) -> tuple[_Recovery, ...] | SlotResult:
    recoveries: list[_Recovery] = []
    host = socket.gethostname()
    for record in records:
        binding = record.authority_binding
        if binding["host"] != host:
            continue
        if binding["unit"] != store.unit:
            code = _RECOVERY_INCOHERENT
        elif isinstance(observation, BootObservation) and observation.boot_id == binding["boot_id"]:
            # ADR-0657:62-66 forbids recovery with unreadable invocation identity. Same-boot
            # absence is not evidence of death; a different boot is the operator's remedy.
            code = _RECOVERY_UNREADABLE
        else:
            outcome = _identity_outcome(
                unit=binding["unit"],
                boot_id=binding["boot_id"],
                invocation_id=binding["invocation_id"],
                observation=observation,
            )
            if outcome is not None:
                recoveries.append(_Recovery(record, outcome))
                continue
            code = _RECOVERY_REFUSED
        return SlotResult(
            slot=store.slot, unit=store.unit, code=code, message=_RECOVERY_REFUSALS[code]
        )
    return tuple(recoveries)


def _outcome(observation: UnitObservation) -> TerminationOutcome:
    if observation.result == "success" and observation.exec_main_status == 0:
        return "succeeded"
    killed_results = {"signal", "core-dump", "timeout", "watchdog", "oom-kill"}
    return "killed" if observation.result in killed_results else "failed"


def _result(state: SlotState, *, code: str = "ok") -> SlotResult:
    return SlotResult(slot=state.slot, unit=state.unit, phase=state.phase, code=code)


def _with_completed_slots(
    response: LifecycleResponse, completed: tuple[SlotResult, ...]
) -> LifecycleResponse:
    """Keep slots a failed sweep already finished visible beside the failure.

    ``_retained_results`` rebuilds its list by reloading every store, so a slot this request
    already retired -- its ``state.json`` gone -- disappears from the report. Recovery is the
    operator escape hatch and the whole point of it is knowing which fences were released, so a
    sweep that aborts at slot 5 must still say that slots 1 to 4 were retired. A reloaded result
    is the more current fact and wins where both describe one slot -- except for a refusal, whose
    slot is deliberately left loadable, so the reload would overwrite "this unit has live
    processes" with the unrelated code the sweep later failed on.
    """
    merged = {result.slot: result for result in completed}
    merged.update(
        {
            result.slot: result
            for result in response.slots
            if merged.get(result.slot) is None or merged[result.slot].code not in _RECOVERY_REFUSALS
        }
    )
    return LifecycleResponse(
        ok=response.ok,
        code=response.code,
        message=response.message,
        retry_action=response.retry_action,
        slots=tuple(merged[slot] for slot in sorted(merged)),
        diagnostics=response.diagnostics,
    )


def _ok_response(message: str, slots: tuple[SlotResult, ...]) -> LifecycleResponse:
    return LifecycleResponse(
        ok=True,
        code="ok",
        message=message,
        retry_action="none",
        slots=slots,
    )


def _invalid_start_response() -> LifecycleResponse:
    return LifecycleResponse(
        ok=False,
        code="invalid_request",
        message="start requires a validated start request",
        retry_action="correct_request",
    )


def _map_failure(error: Exception, *, diagnostic: bool) -> tuple[ResponseCode, RetryAction, str]:
    if isinstance(error, _WorkerStillRunning):
        return "deadline_exceeded", "retry_same_operation", str(error)
    if isinstance(error, (LifecycleDeadlineExceeded, CommandDeadlineExceeded)):
        return "deadline_exceeded", "retry_same_operation", "lifecycle deadline exceeded"
    if isinstance(error, EvidenceRejected):
        return "evidence_rejected", "retry_same_operation", "termination evidence was rejected"
    if isinstance(error, IncarnationConflict):
        # A unique violation on the fence table, not a database outage: the database answered
        # and refused the write because a still-active fence disputes it (issue #2487).
        return (
            "conflict",
            "operator_recovery",
            "worker incarnation conflicts with an active fence",
        )
    if isinstance(error, _SchemaBehind):
        # Same codes as an outage: a new literal would move the lifecycle protocol identity.
        return (
            "dependency_unavailable",
            "restore_database",
            "database schema is behind this checkout; run migrations",
        )
    if isinstance(error, _AuthorityUnavailable):
        return "dependency_unavailable", "restore_database", "database authority is unavailable"
    if isinstance(error, SystemdUnavailable):
        return "dependency_unavailable", "restore_systemd", "systemd evidence is unavailable"
    if isinstance(error, (_WorkerNotReady, WorkerUnitMismatch)):
        return "conflict", "operator_recovery", str(error)
    if isinstance(error, LifecycleConflict):
        return (
            "conflict",
            "operator_recovery",
            "retained lifecycle facts conflict with the observed unit",
        )
    if isinstance(error, StateConflict):
        return "conflict", "operator_recovery", "retained slot state conflicts with lifecycle rules"
    if isinstance(error, SystemdConflict):
        return (
            "conflict",
            "operator_recovery",
            "systemd observation conflicts with the retained lifecycle contract",
        )
    if diagnostic:
        return "diagnostics_withheld", "retry_same_operation", "diagnostics could not be acquired"
    return "internal_error", "operator_recovery", "lifecycle operation failed"
