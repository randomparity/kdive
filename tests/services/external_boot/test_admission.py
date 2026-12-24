"""The closed external-boot admission matrix (ADR-0583, #2117).

The expected table is written transposed against the design's table — states admitting each
operation, rather than operations admitted in each state — so a transcription slip in the
implementation cannot be mirrored here.
"""

from __future__ import annotations

import asyncio
from typing import cast
from uuid import UUID, uuid4

import psycopg
import pytest
from mcp.types import ToolAnnotations
from psycopg import AsyncConnection

from kdive.db.external_boot_activations import ExternalBootActivationRepository
from kdive.domain.capacity.state import ExternalBootActivationState
from kdive.domain.errors import ErrorCategory
from kdive.domain.external_boot_activation import ExternalBootActivation
from kdive.services.external_boot import (
    ExternalBootDenied,
    ExternalBootOperation,
    check_external_boot_admission,
)
from kdive.services.external_boot import admission as admission_module
from tests.mcp.tool_registry_support import build_registered_tools
from tests.services.external_boot.admission_support import GUARDED_TOOLS, UNGUARDED_TOOLS
from tests.services.external_boot.conftest import SeedActivation, build_activation

_STATE = ExternalBootActivationState
_OP = ExternalBootOperation

_TERMINAL_STATE = _STATE.TORN_DOWN
_EVERY_RESTRICTED_STATE = frozenset(set(_STATE) - {_TERMINAL_STATE})
_ACTIVE_ONLY = frozenset({_STATE.ACTIVE})

_ADMITTING_STATES: dict[ExternalBootOperation, frozenset[ExternalBootActivationState]] = {
    _OP.SYSTEM_TEARDOWN: _EVERY_RESTRICTED_STATE,
    _OP.EXTERNAL_BOOT_RESOLVE_CONFLICT: frozenset({_STATE.RECOVERY_CONFLICT}),
    _OP.EXTERNAL_BOOT_RELEASE: _ACTIVE_ONLY,
    _OP.FORCE_CRASH: _ACTIVE_ONLY,
    _OP.SYSTEM_WATCH_CRASH: _ACTIVE_ONLY,
    _OP.CAPTURE_VMCORE: _ACTIVE_ONLY,
    _OP.CAPTURE_TRAFFIC: _ACTIVE_ONLY,
    _OP.DEBUG_ATTACH: _ACTIVE_ONLY,
    _OP.FAULT_INJECTION: _ACTIVE_ONLY,
    _OP.OBSERVE_STRANDED_ACTIVATION: frozenset({_STATE.PREPARING}),
    # Every restricting state, like teardown, and for any Run: a detach reverses an attach the
    # matrix admitted, so denying it would strand a live session and leak its transport — and the
    # release refuses on any live session of the System regardless of owning Run, so an
    # owning-Run fence here would wedge a session nobody could clear. Both departures from
    # ADR-0583:348-351 are recorded in
    # docs/debt/0006-external-boot-detach-departs-from-adr-0583.md
    _OP.DEBUG_DETACH: _EVERY_RESTRICTED_STATE,
}

_NEVER_ADMITTED = frozenset(
    {
        _OP.RUN_CREATE,
        _OP.RUN_BIND,
        _OP.RUN_CANCEL,
        _OP.RUN_INSTALL,
        _OP.RUN_BOOT,
        _OP.SYSTEM_REPROVISION,
        _OP.SYSTEM_POWER,
        _OP.SYSTEM_SNAPSHOT,
        _OP.SYSTEM_DEVICE_HOTPLUG,
        _OP.SYSTEM_SYSRQ,
        _OP.SYSTEM_AUTHORIZE_SSH_KEY,
        _OP.ALLOCATION_RELEASE,
    }
)

_OWNING_RUN_SCOPED = frozenset(
    {
        _OP.EXTERNAL_BOOT_RELEASE,
        _OP.FORCE_CRASH,
        _OP.SYSTEM_WATCH_CRASH,
        _OP.CAPTURE_VMCORE,
        _OP.CAPTURE_TRAFFIC,
        _OP.DEBUG_ATTACH,
    }
)

# Every (state, cleanup_complete) pair a restricting row can hold: no state is fully cleaned
# while it still restricts, except the two teardown states, whose cleanup does not release the
# System. `recovered` and `abandoned` with `cleanup_complete=true` stop restricting entirely and
# are covered by the no-activation case instead.
_RESTRICTING_CASES = [
    *((state, False) for state in _STATE if state is not _TERMINAL_STATE),
    (_STATE.RECOVERY_CONFLICT, True),
    (_STATE.RECOVERY_FAILED, True),
]

_CALLERS = ("owning_run", "other_run", "no_run")


@pytest.fixture(autouse=True)
def _ordinary_system(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _not_fenced(_conn: AsyncConnection, _system_id: UUID) -> bool:
        return False

    async def _no_hold(_conn: AsyncConnection, _system_id: UUID) -> None:
        return None

    monkeypatch.setattr(admission_module, "ordinary_mutation_is_fenced", _not_fenced)
    monkeypatch.setattr(admission_module, "read_hold", _no_hold)
    _authority_owned(monkeypatch, owned=False)


def _authority_owned(monkeypatch: pytest.MonkeyPatch, *, owned: bool) -> None:
    async def _binding(_conn: AsyncConnection, _system_id: UUID) -> object | None:
        return object() if owned else None

    monkeypatch.setattr(admission_module, "authority_system_binding", _binding)


def _restricted_by(
    monkeypatch: pytest.MonkeyPatch, activation: ExternalBootActivation | None
) -> None:
    async def _get_restricting_for_system(
        _self: ExternalBootActivationRepository, _conn: AsyncConnection, _system_id: UUID
    ) -> ExternalBootActivation | None:
        return activation

    monkeypatch.setattr(
        ExternalBootActivationRepository,
        "get_restricting_for_system",
        _get_restricting_for_system,
    )


def _check(system_id: UUID, operation: ExternalBootOperation, run_id: UUID | None = None) -> None:
    asyncio.run(
        check_external_boot_admission(
            cast("AsyncConnection", None), system_id, operation, project="proj", run_id=run_id
        )
    )


def _denial(
    monkeypatch: pytest.MonkeyPatch,
    state: ExternalBootActivationState,
    operation: ExternalBootOperation,
) -> ExternalBootDenied:
    system_id, run_id = uuid4(), uuid4()
    activation = build_activation(
        activation_id=uuid4(), system_id=system_id, run_id=run_id, state=state
    )
    _restricted_by(monkeypatch, activation)
    with pytest.raises(ExternalBootDenied) as raised:
        _check(system_id, operation)
    assert raised.value.details == {
        # Every other refusal this surface raises carries a `reason`; the matrix denial matches
        # the convention, and the value is a bounded scalar `safe_error_details` passes through.
        "reason": admission_module.DENIAL_REASON,
        "activation_id": str(activation.id),
        "activation_state": state.value,
        "owning_run_id": str(run_id),
    }
    return raised.value


def test_the_admitted_table_is_total_over_the_activation_state_enum() -> None:
    """Totality, so no restricting activation can reach an undecided operation."""
    assert admission_module._ADMITTED.keys() == set(ExternalBootActivationState)
    assert admission_module._OWNING_RUN_SCOPED == _OWNING_RUN_SCOPED


def test_a_terminal_activation_row_admits_no_operation_if_it_reaches_the_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cleaned terminal row is normally filtered by the repository; stale input fails closed."""
    system_id, run_id = uuid4(), uuid4()
    activation = build_activation(
        activation_id=uuid4(),
        system_id=system_id,
        run_id=run_id,
        state=_TERMINAL_STATE,
        cleanup_complete=True,
    )
    _restricted_by(monkeypatch, activation)
    for operation in ExternalBootOperation:
        with pytest.raises(ExternalBootDenied):
            _check(system_id, operation, run_id)


def test_the_expected_table_decides_every_operation() -> None:
    assert _ADMITTING_STATES.keys().isdisjoint(_NEVER_ADMITTED)
    assert set(_ADMITTING_STATES) | _NEVER_ADMITTED == set(ExternalBootOperation)


def _absence(proven: bool):
    async def _proven(_conn: AsyncConnection, _system_id: UUID) -> bool:
        return proven

    return _proven


@pytest.mark.parametrize("proven", [False, True])
def test_authority_preactivation_policy_admits_only_activation_entry_operations(
    monkeypatch: pytest.MonkeyPatch, proven: bool
) -> None:
    """A proven absence receipt admits allocation release alone (ADR-0754)."""

    async def _fenced(_conn: AsyncConnection, _system_id: UUID) -> bool:
        return True

    monkeypatch.setattr(admission_module, "ordinary_mutation_is_fenced", _fenced)
    monkeypatch.setattr(admission_module, "preactivation_absence_is_proven", _absence(proven))
    monkeypatch.setattr(admission_module, "torn_down_after_activation", _absence(False))
    _restricted_by(monkeypatch, None)
    admitted = {
        _OP.RUN_CREATE,
        _OP.RUN_BIND,
        _OP.RUN_CANCEL,
        _OP.RUN_INSTALL,
        _OP.RUN_BOOT,
    } | ({_OP.ALLOCATION_RELEASE} if proven else set())
    system_id = uuid4()
    for operation in ExternalBootOperation:
        if operation in admitted:
            _check(system_id, operation)
            continue
        with pytest.raises(ExternalBootDenied) as raised:
            _check(system_id, operation)
        assert raised.value.details == {
            "reason": admission_module.AUTHORITY_PREACTIVATION_DENIAL_REASON
        }


@pytest.mark.parametrize("caller", _CALLERS)
@pytest.mark.parametrize("operation", list(ExternalBootOperation))
@pytest.mark.parametrize(("state", "cleanup_complete"), _RESTRICTING_CASES)
def test_a_restricting_activation_admits_only_the_table(
    monkeypatch: pytest.MonkeyPatch,
    state: ExternalBootActivationState,
    cleanup_complete: bool,
    operation: ExternalBootOperation,
    caller: str,
) -> None:
    system_id, owning_run_id = uuid4(), uuid4()
    activation = build_activation(
        activation_id=uuid4(),
        system_id=system_id,
        run_id=owning_run_id,
        state=state,
        cleanup_complete=cleanup_complete,
    )
    _restricted_by(monkeypatch, activation)
    caller_run = {"owning_run": owning_run_id, "other_run": uuid4(), "no_run": None}[caller]
    admitted = state in _ADMITTING_STATES.get(operation, frozenset()) and (
        operation not in _OWNING_RUN_SCOPED or caller_run == owning_run_id
    )
    if admitted:
        assert _check(system_id, operation, caller_run) is None
        return
    with pytest.raises(ExternalBootDenied) as raised:
        _check(system_id, operation, caller_run)
    assert raised.value.category is ErrorCategory.CONFLICT
    assert raised.value.terminal


@pytest.mark.parametrize("operation", list(ExternalBootOperation))
def test_no_restricting_activation_admits_every_operation(
    monkeypatch: pytest.MonkeyPatch, operation: ExternalBootOperation
) -> None:
    _restricted_by(monkeypatch, None)
    assert _check(uuid4(), operation) is None


@pytest.mark.parametrize(
    ("state", "operation", "next_actions"),
    [
        # `systems.teardown` rides with the release: until #2118 installs the executor the
        # release refuses every call, so alone it is a breadcrumb to a tool that changes nothing.
        (
            _STATE.ACTIVE,
            _OP.RUN_INSTALL,
            ["runs.get", "runs.release_external_boot", "systems.teardown"],
        ),
        (_STATE.RECOVERY_CONFLICT, _OP.SYSTEM_POWER, ["runs.get", "systems.teardown"]),
        (_STATE.RECOVERY_FAILED, _OP.RUN_CREATE, ["runs.get", "systems.teardown"]),
        # A fixed-worker System stranded in `preparing` is recovered by the break-glass tool
        # (ADR-0816); ADR-0261 filtering drops it for a caller without platform_admin.
        (
            _STATE.PREPARING,
            _OP.RUN_BOOT,
            ["runs.get", "ops.recover_stranded_activation"],
        ),
        (_STATE.ABANDONED, _OP.ALLOCATION_RELEASE, ["runs.get", "systems.teardown"]),
    ],
)
def test_denial_carries_the_state_s_next_actions_off_details(
    monkeypatch: pytest.MonkeyPatch,
    state: ExternalBootActivationState,
    operation: ExternalBootOperation,
    next_actions: list[str],
) -> None:
    denied = _denial(monkeypatch, state, operation)
    assert denied.next_actions == next_actions


def test_an_authority_owned_preparing_system_is_not_pointed_at_the_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tool refuses an authority-owned System, so its denial does not name it (#3552)."""
    _authority_owned(monkeypatch, owned=True)
    denied = _denial(monkeypatch, _STATE.PREPARING, _OP.ALLOCATION_RELEASE)
    assert denied.next_actions == ["runs.get", "systems.teardown"]


def test_an_unowned_preparing_denial_warns_that_teardown_forecloses_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Settlement refuses a torn-down System, so recovery is named first (ADR-0816, #3597)."""
    _authority_owned(monkeypatch, owned=False)
    message = str(_denial(monkeypatch, _STATE.PREPARING, _OP.RUN_BOOT))
    assert message.index("ops.recover_stranded_activation") < message.index("systems.teardown")
    assert "forecloses" in message


def test_an_owned_preparing_denial_keeps_the_plain_teardown_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _authority_owned(monkeypatch, owned=True)
    message = str(_denial(monkeypatch, _STATE.PREPARING, _OP.RUN_BOOT))
    assert "forecloses" not in message
    assert "systems.teardown is admitted while the activation is preparing" in message


@pytest.mark.parametrize("state", sorted(_EVERY_RESTRICTED_STATE, key=str))
def test_release_hint_names_teardown_only_where_the_matrix_admits_it(
    monkeypatch: pytest.MonkeyPatch, state: ExternalBootActivationState
) -> None:
    _authority_owned(monkeypatch, owned=False)
    denied = _denial(monkeypatch, state, _OP.ALLOCATION_RELEASE)
    teardown_admitted = state in _ADMITTING_STATES[_OP.SYSTEM_TEARDOWN]
    assert ("systems.teardown" in str(denied)) is teardown_admitted
    stranded = state is _STATE.PREPARING  # an unowned System is the stranded shape
    assert ("systems.teardown" in denied.next_actions) is (teardown_admitted and not stranded)
    assert f"activation is {state.value}" in str(denied)


def test_hint_omits_teardown_for_a_state_that_does_not_admit_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = {**admission_module._ADMITTED, _STATE.PREPARING: frozenset()}
    monkeypatch.setattr(admission_module, "_ADMITTED", table)
    denied = _denial(monkeypatch, _STATE.PREPARING, _OP.ALLOCATION_RELEASE)
    assert "systems.teardown" not in str(denied)
    assert denied.next_actions == ["runs.get"]


def test_a_denial_carries_the_project_its_render_frame_filters_on() -> None:
    """ADR-0261 filtering happens at the render frame, which reads the project off the error."""
    system_id, run_id = uuid4(), uuid4()
    activation = build_activation(
        activation_id=uuid4(), system_id=system_id, run_id=run_id, state=_STATE.RECOVERY_CONFLICT
    )
    with pytest.MonkeyPatch.context() as patch:
        _restricted_by(patch, activation)
        with pytest.raises(ExternalBootDenied) as raised:
            _check(system_id, _OP.SYSTEM_POWER)
    assert raised.value.project == "proj"


_NON_ACTIVE_RESTRICTING = [
    state for state in _STATE if state not in {_STATE.ACTIVE, _TERMINAL_STATE}
]


def _detach_check(
    monkeypatch: pytest.MonkeyPatch, state: ExternalBootActivationState, caller_run: UUID | None
) -> None:
    system_id, owning_run_id = uuid4(), uuid4()
    activation = build_activation(
        activation_id=uuid4(), system_id=system_id, run_id=owning_run_id, state=state
    )
    _restricted_by(monkeypatch, activation)
    _check(system_id, _OP.DEBUG_DETACH, owning_run_id if caller_run is None else caller_run)


@pytest.mark.parametrize("state", _NON_ACTIVE_RESTRICTING)
def test_the_owning_run_may_detach_in_every_restricting_state(
    monkeypatch: pytest.MonkeyPatch, state: ExternalBootActivationState
) -> None:
    """Denying the reversal of an admitted attach strands a live session and leaks its transport.

    The states here are the ones the matrix restricts *other* than ``active``; ``active`` is
    already covered by the table test.
    """
    assert _detach_check(monkeypatch, state, None) is None


@pytest.mark.parametrize("state", sorted(_EVERY_RESTRICTED_STATE, key=str))
def test_a_different_run_may_also_detach_in_every_restricting_state(
    monkeypatch: pytest.MonkeyPatch, state: ExternalBootActivationState
) -> None:
    """Detach carries no owning-Run fence.

    See docs/debt/0006-external-boot-detach-departs-from-adr-0583.md.
    The release refuses on any live session of the System regardless of owning Run, so fencing
    the detach to the activation's Run would wedge a foreign session no caller could clear.
    ``DEBUG_ATTACH`` keeps its fence; the table test above covers that.
    """
    assert _detach_check(monkeypatch, state, uuid4()) is None


def test_get_restricting_for_system_sees_only_uncleaned_activations(
    migrated_url: str, seeded_activation: SeedActivation
) -> None:
    async def _run() -> None:
        repo = ExternalBootActivationRepository()
        async with await psycopg.AsyncConnection.connect(migrated_url) as conn:
            uncleaned = await seeded_activation(conn, state=_STATE.RECOVERED)
            cleaned = await seeded_activation(conn, state=_STATE.RECOVERED, cleanup_complete=True)
            torn_down = await seeded_activation(
                conn, state=_STATE.RECOVERY_FAILED, cleanup_complete=True
            )
            terminal = await seeded_activation(conn, state=_STATE.TORN_DOWN, cleanup_complete=True)
            await conn.commit()

            found = await repo.get_restricting_for_system(conn, uncleaned.system_id)
            assert found is not None
            assert (found.id, found.state, found.run_id) == (
                uncleaned.activation.id,
                _STATE.RECOVERED,
                uncleaned.run_id,
            )
            assert await repo.get_restricting_for_system(conn, cleaned.system_id) is None
            still_restricting = await repo.get_restricting_for_system(conn, torn_down.system_id)
            assert still_restricting is not None
            assert still_restricting.id == torn_down.activation.id
            assert await repo.get_restricting_for_system(conn, terminal.system_id) is None
            assert await repo.get_restricting_for_system(conn, uuid4()) is None

    asyncio.run(_run())


def _registered_tools() -> dict[str, ToolAnnotations | None]:
    return {tool.name: tool.annotations for tool in build_registered_tools()}


def test_every_registered_mutating_tool_is_guarded_or_exempt() -> None:
    """The inverted gate: enumerate the registry, not the enum.

    A forward-only assertion (every ``ExternalBootOperation`` has a call site) is blind to the
    failure it exists to catch — a mutating tool nobody wrote an enum member for is absent from
    both sides of that comparison, which is how the 2026-09-02 scope audit found three unguarded
    handlers. Enumerating the registry instead makes a new mutating tool fail here until someone
    decides its admission.
    """
    decided = GUARDED_TOOLS.keys() | UNGUARDED_TOOLS.keys()
    mutating = {
        name
        for name, annotations in _registered_tools().items()
        if annotations is not None and annotations.readOnlyHint is False
    }
    assert mutating - decided == set()
    assert GUARDED_TOOLS.keys().isdisjoint(UNGUARDED_TOOLS)
    # Every decided name is a tool that actually exists, so a rename cannot leave a stale entry
    # silently exempting nothing.
    assert decided - _registered_tools().keys() == set()
    assert all(reason.strip() for reason in UNGUARDED_TOOLS.values())


def test_every_operation_the_matrix_decides_has_a_guarded_tool() -> None:
    """The forward half: a member added without a call site fails too."""
    # OBSERVE_STRANDED_ACTIVATION is checked inside `request_stranded_observation`, behind the
    # break-glass `ops.recover_stranded_activation`, which the matrix exempts (#3551).
    assert set(GUARDED_TOOLS.values()) == set(ExternalBootOperation) - {
        ExternalBootOperation.OBSERVE_STRANDED_ACTIVATION
    }


def test_a_torn_down_activated_owner_admits_allocation_release_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Teardown after activation lifts the fence for release only (#3382)."""

    async def _fenced(_conn: AsyncConnection, _system_id: UUID) -> bool:
        return True

    monkeypatch.setattr(admission_module, "ordinary_mutation_is_fenced", _fenced)
    monkeypatch.setattr(admission_module, "preactivation_absence_is_proven", _absence(False))
    monkeypatch.setattr(admission_module, "torn_down_after_activation", _absence(True))
    _restricted_by(monkeypatch, None)
    system_id = uuid4()
    _check(system_id, _OP.ALLOCATION_RELEASE)
    with pytest.raises(ExternalBootDenied):
        _check(system_id, _OP.SYSTEM_POWER)
