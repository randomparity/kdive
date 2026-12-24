"""The System-wide external-boot and initial-authority admission policy (ADR-0583, ADR-0623).

Authority-owned Systems admit only activation-entry operations before their first activation.
After that fence, one closed table decides every operation against the activation restricting a
System. A System with neither restriction admits everything; a restricted one admits only what
its state's row lists, and the owning-Run-scoped subset only for the Run that owns the activation.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from uuid import UUID

from psycopg import AsyncConnection

from kdive.db.external_boot_activations import ExternalBootActivationRepository
from kdive.domain.capacity.state import ExternalBootActivationState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.serialization import JsonValue
from kdive.services.effects import HELD_DETAIL, HELD_REASON, read_hold
from kdive.services.systems.authority_owned import (
    authority_system_binding,
    ordinary_mutation_is_fenced,
    preactivation_absence_is_proven,
    torn_down_after_activation,
)


class ExternalBootOperation(StrEnum):
    """Every operation the matrix decides."""

    RUN_CREATE = "run_create"
    RUN_BIND = "run_bind"
    RUN_CANCEL = "run_cancel"
    RUN_INSTALL = "run_install"
    RUN_BOOT = "run_boot"
    SYSTEM_REPROVISION = "system_reprovision"
    SYSTEM_POWER = "system_power"
    SYSTEM_SNAPSHOT = "system_snapshot"
    # Plug and un-plug both: admitted in no restricting state (ADR-0583 rejects "mutation of
    # attachments"); teardown's `release_all` is the exit for a device left behind (ADR-0823).
    SYSTEM_DEVICE_HOTPLUG = "system_device_hotplug"
    SYSTEM_SYSRQ = "system_sysrq"
    SYSTEM_TEARDOWN = "system_teardown"
    SYSTEM_AUTHORIZE_SSH_KEY = "system_authorize_ssh_key"
    SYSTEM_WATCH_CRASH = "system_watch_crash"
    FORCE_CRASH = "force_crash"
    CAPTURE_VMCORE = "capture_vmcore"
    CAPTURE_TRAFFIC = "capture_traffic"
    FAULT_INJECTION = "fault_injection"
    DEBUG_ATTACH = "debug_attach"
    DEBUG_DETACH = "debug_detach"
    EXTERNAL_BOOT_RELEASE = "external_boot_release"
    EXTERNAL_BOOT_RESOLVE_CONFLICT = "external_boot_resolve_conflict"
    ALLOCATION_RELEASE = "allocation_release"
    OBSERVE_STRANDED_ACTIVATION = "observe_stranded_activation"


class ExternalBootDenied(CategorizedError):
    """A matrix denial, carrying the next actions `details` cannot carry.

    `ToolResponse.failure_from_error` reduces every `details` value to a JSON scalar, so a
    list of next actions there would be dropped. Binding them to the error also keeps a call
    site from reporting one state's actions against another state's denial.

    `project` travels with them because the actions must be RBAC-filtered before they reach
    the agent (ADR-0261) and two render frames — `runs.create`'s and `runs.bind`'s MCP
    adapters — hold no project of their own.

    `recovery` is set when an unfinished change holds the System; it becomes `data.recovery`.
    """

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, object],
        next_actions: list[str],
        project: str,
        recovery: dict[str, JsonValue] | None = None,
    ) -> None:
        super().__init__(message, category=ErrorCategory.CONFLICT, details=details, terminal=True)
        self.next_actions = next_actions
        self.project = project
        self.recovery = recovery


# Admitted in every restricting state. Teardown is the escape hatch out of a stuck activation;
# `DEBUG_DETACH` is the reversal of an attach the matrix itself admitted, so denying it would
# strand a `live` session and leave its provider transport open with no agent-reachable way to
# close it (#2117 review H1). It is also absent from `_OWNING_RUN_SCOPED`, because the release
# refuses on any live session of the System regardless of owning Run: fencing the detach to the
# activation's Run would wedge a session no caller could clear. ADR-0617 supersedes these two
# ADR-0583 restrictions and resolves debt 0006 without changing the shipped matrix.
_ALWAYS_ADMITTED = frozenset(
    {ExternalBootOperation.SYSTEM_TEARDOWN, ExternalBootOperation.DEBUG_DETACH}
)

# Total over the state enum, so no restricting activation can reach an undecided operation.
_ADMITTED: Mapping[ExternalBootActivationState, frozenset[ExternalBootOperation]] = {
    # The observation changes neither owner's state and is the first step out of the one state no
    # lane ends (ADR-0816).
    ExternalBootActivationState.PREPARING: _ALWAYS_ADMITTED
    | {ExternalBootOperation.OBSERVE_STRANDED_ACTIVATION},
    ExternalBootActivationState.PREPARED: _ALWAYS_ADMITTED,
    ExternalBootActivationState.ACTIVATING: _ALWAYS_ADMITTED,
    ExternalBootActivationState.RECOVERING: _ALWAYS_ADMITTED,
    ExternalBootActivationState.RECOVERY_CONFLICT: _ALWAYS_ADMITTED
    | {ExternalBootOperation.EXTERNAL_BOOT_RESOLVE_CONFLICT},
    ExternalBootActivationState.RECOVERY_FAILED: _ALWAYS_ADMITTED,
    ExternalBootActivationState.ACTIVE: _ALWAYS_ADMITTED
    | {
        ExternalBootOperation.EXTERNAL_BOOT_RELEASE,
        ExternalBootOperation.FORCE_CRASH,
        ExternalBootOperation.SYSTEM_WATCH_CRASH,
        ExternalBootOperation.CAPTURE_VMCORE,
        ExternalBootOperation.CAPTURE_TRAFFIC,
        ExternalBootOperation.DEBUG_ATTACH,
        # Not run-scoped: the tools take a System, not a Run, and the kernel under test is the
        # one this state means is running (ADR-0826).
        ExternalBootOperation.FAULT_INJECTION,
    },
    ExternalBootActivationState.RECOVERED: _ALWAYS_ADMITTED,
    ExternalBootActivationState.ABANDONED: _ALWAYS_ADMITTED,
    # A valid cleaned terminal row is excluded by ``get_restricting_for_system``. Keep the
    # closed table total and fail closed if stale or injected repository data reaches this guard.
    ExternalBootActivationState.TORN_DOWN: frozenset(),
}

# Admitted only for the Run that owns the activation. Teardown and conflict resolution are
# System-scoped by ADR-0583.
_OWNING_RUN_SCOPED = frozenset(
    {
        ExternalBootOperation.EXTERNAL_BOOT_RELEASE,
        ExternalBootOperation.FORCE_CRASH,
        ExternalBootOperation.SYSTEM_WATCH_CRASH,
        ExternalBootOperation.CAPTURE_VMCORE,
        ExternalBootOperation.CAPTURE_TRAFFIC,
        ExternalBootOperation.DEBUG_ATTACH,
    }
)

# `systems.teardown` rides alongside the release in `active` because, until #2118 installs the
# recovery executor, `runs.release_external_boot` refuses every call — steering a denied caller
# at it alone is a breadcrumb to a tool that changes nothing. Every state's teardown exit comes
# from the matrix row itself (`_teardown_exits`).
_STATE_NEXT_ACTIONS: Mapping[ExternalBootActivationState, tuple[str, ...]] = {
    ExternalBootActivationState.ACTIVE: ("runs.release_external_boot",),
}


def _teardown_exits(state: ExternalBootActivationState, *, stranded: bool) -> tuple[str, ...]:
    """The teardown exit for `state`, empty where the matrix does not admit it.

    A stranded System is not pointed at it: settlement refuses a torn-down System
    (`system_ended`), so teardown first forecloses the recovery (ADR-0816).
    """
    if stranded or ExternalBootOperation.SYSTEM_TEARDOWN not in _ADMITTED[state]:
        return ()
    return ("systems.teardown",)


async def _is_stranded_shape(
    conn: AsyncConnection, system_id: UUID, state: ExternalBootActivationState
) -> bool:
    """Whether `state` admits the stranded-activation observation for an unowned System.

    The recovery tool refuses an authority-owned System, so only a System with no ownership row
    has the stranded shape (ADR-0816).
    """
    if ExternalBootOperation.OBSERVE_STRANDED_ACTIVATION not in _ADMITTED[state]:
        return False
    return await authority_system_binding(conn, system_id) is None


def _recovery_exits(*, stranded: bool) -> tuple[str, ...]:
    """The stranded-activation recovery, which ADR-0261 filtering drops without platform_admin."""
    return ("ops.recover_stranded_activation",) if stranded else ()


def _escalation_hint(state: ExternalBootActivationState, *, stranded: bool) -> str:
    """Say in words what breadcrumb filtering hides from a caller without project ADMIN.

    `systems.teardown` is project ADMIN, so ADR-0261 filtering strips it from a CONTRIBUTOR's
    breadcrumbs and leaves a bare `runs.get`. The detail names teardown only for a state whose
    matrix row admits it.
    """
    if stranded:
        return (
            "run ops.recover_stranded_activation first (platform_admin); systems.teardown is "
            f"admitted while the activation is {state.value} but forecloses that recovery"
        )
    if not _teardown_exits(state, stranded=False):
        return f"no exit is admitted while the activation is {state.value}"
    return (
        f"systems.teardown is admitted while the activation is {state.value} "
        "and needs project ADMIN"
    )


# The `data.reason` every matrix denial carries, matching the convention the recovery contracts
# set (`no_active_activation`, `system_job_active`, `debug_session_active`, ...). A bounded
# scalar, so `safe_error_details` passes it through and it can label bounded telemetry.
DENIAL_REASON = "external_boot_restricted"
AUTHORITY_PREACTIVATION_DENIAL_REASON = "authority_system_preactivation_mutation_fenced"

_AUTHORITY_PREACTIVATION_ADMITTED = frozenset(
    {
        ExternalBootOperation.RUN_CREATE,
        ExternalBootOperation.RUN_BIND,
        ExternalBootOperation.RUN_CANCEL,
        ExternalBootOperation.RUN_INSTALL,
        ExternalBootOperation.RUN_BOOT,
    }
)

# These leave the guest alone, or enqueue a teardown that waits for the hold itself. Everything
# else is refused while an unfinished change holds the System (#3940).
_ADMITTED_WHILE_HELD = frozenset(
    {
        ExternalBootOperation.RUN_CREATE,
        ExternalBootOperation.RUN_BIND,
        ExternalBootOperation.RUN_CANCEL,
        ExternalBootOperation.SYSTEM_TEARDOWN,
        ExternalBootOperation.SYSTEM_WATCH_CRASH,
        ExternalBootOperation.ALLOCATION_RELEASE,
        ExternalBootOperation.OBSERVE_STRANDED_ACTIVATION,
    }
)

_REPOSITORY = ExternalBootActivationRepository()


async def check_external_boot_admission(
    conn: AsyncConnection,
    system_id: UUID,
    operation: ExternalBootOperation,
    *,
    project: str,
    run_id: UUID | None = None,
) -> None:
    """Admit `operation` on `system_id`, or raise :class:`ExternalBootDenied`.

    Returns `None` when neither authority ownership, an activation nor an unfinished change
    restricts the operation, or when the applicable policy admits it: this is a guard, not a lookup.

    `project` decides nothing here; it is stamped onto the denial so the render frame can drop
    the next actions the caller cannot invoke for that project (ADR-0261). It is required
    rather than optional so a new call site cannot silently ship an unfiltered breadcrumb.
    """
    if operation not in _ADMITTED_WHILE_HELD:
        hold = await read_hold(conn, system_id)
        if hold is not None:
            raise ExternalBootDenied(
                f"{operation.value} is denied: {HELD_DETAIL}",
                details={"reason": HELD_REASON, "system_id": str(system_id)},
                next_actions=["systems.get"],
                project=project,
                recovery=hold.recovery(),
            )
    if (
        operation not in _AUTHORITY_PREACTIVATION_ADMITTED
        and await ordinary_mutation_is_fenced(conn, system_id)
        and not (
            operation is ExternalBootOperation.ALLOCATION_RELEASE
            and (
                await preactivation_absence_is_proven(conn, system_id)
                or await torn_down_after_activation(conn, system_id)
            )
        )
    ):
        raise ExternalBootDenied(
            f"{operation.value} is denied before the authority-owned System's first activation",
            details={"reason": AUTHORITY_PREACTIVATION_DENIAL_REASON},
            next_actions=["systems.get", "systems.teardown"],
            project=project,
        )
    activation = await _REPOSITORY.get_restricting_for_system(conn, system_id)
    if activation is None:
        return
    if operation in _ADMITTED[activation.state] and (
        operation not in _OWNING_RUN_SCOPED or run_id == activation.run_id
    ):
        return
    stranded = await _is_stranded_shape(conn, system_id, activation.state)
    next_actions = (
        *_STATE_NEXT_ACTIONS.get(activation.state, ()),
        *_recovery_exits(stranded=stranded),
        *_teardown_exits(activation.state, stranded=stranded),
    )
    raise ExternalBootDenied(
        f"{operation.value} is denied while external-boot activation {activation.id} "
        f"holds System {system_id} in {activation.state.value}; "
        f"{_escalation_hint(activation.state, stranded=stranded)}",
        details={
            "reason": DENIAL_REASON,
            "activation_id": str(activation.id),
            "activation_state": activation.state.value,
            "owning_run_id": str(activation.run_id),
        },
        next_actions=["runs.get", *next_actions],
        project=project,
    )


__all__ = [
    "AUTHORITY_PREACTIVATION_DENIAL_REASON",
    "DENIAL_REASON",
    "ExternalBootDenied",
    "ExternalBootOperation",
    "check_external_boot_admission",
]
