"""Durable object lifecycles and the transition guard (ADR-0003).

A :class:`~enum.StrEnum` per durable object plus :func:`can_transition`, the guard
the repository layer consults before persisting a state change. The legal edges
encode the current durable-object state machines.

Two readings of that table are pinned here because its notation is ambiguous:

* **System ``ready`` is not terminal.** The table bolds ``ready`` but the prose,
  the walking-skeleton path, and ``force_crash`` all transition out of it
  (``ready → crashing → crashed`` and ``ready → torn_down``); only ``torn_down`` and
  ``failed`` are terminal.
* **DebugSession is forward-only.** The conceptual model is ``attach ↔ live ↔
  detached``, but runtime tools do not reattach or step backward. The platform
  drives ``attach → live → detached`` with ``detached`` terminal. ``attach → detached``
  is also legal: a failed attach aborts straight to the terminal rather than stranding
  the row in ``attach``.

``failed`` is reachable from every non-terminal state of the objects that carry
it. Resource health (``available``/``degraded``/``offline``) is not a lifecycle —
it flips freely between its three values.
"""

from __future__ import annotations

from enum import StrEnum


class ResourceStatus(StrEnum):
    """Health of a registered resource host (free transitions among the three)."""

    AVAILABLE = "available"
    DEGRADED = "degraded"
    OFFLINE = "offline"


# Provenance: granted→releasing ADR-0023; expiry sweep ADR-0036/0040; queued cancel ADR-0069.
class AllocationState(StrEnum):
    """Capacity- and budget-checked allocation lifecycle.

    ``granted → releasing`` lets an admitted-but-unprovisioned allocation be released
    without first reaching ``active`` (which provisioning produces).
    ``granted/active → expired`` is the reconciler sweep reclaiming a lease past its
    window; ``expired`` is terminal and distinct from ``failed``.
    ``requested → released`` is the cancellation edge for a queued request: a
    queued row was never reserved, so it releases directly to ``released`` without the
    ``releasing`` hop and writes no ledger credit.
    """

    REQUESTED = "requested"
    GRANTED = "granted"
    ACTIVE = "active"
    RELEASING = "releasing"
    RELEASED = "released"
    EXPIRED = "expired"
    FAILED = "failed"


# Provenance: reprovision-in-place ADR-0038; snapshot restore/pause ADR-0378.
class SystemState(StrEnum):
    """A provisioned target's lifecycle.

    Reprovision-in-place cycles a ready System through
    ``ready → reprovisioning → ready`` on the same row; an interrupted reprovision fails to
    ``reprovisioning → failed``, and a teardown may take the System over. ``provisioning`` is the
    sole entry state: `systems.provision` mints the row and enqueues its job in one transaction, so
    a System never exists before its provider work is committed. ``force_crash`` cycles a ready
    System ``ready → crashing → crashed``: the
    ``crashing`` marker is committed before the physical NMI so the power path (which refuses any
    non-``ready`` System) cannot reset the guest mid-crash.

    Snapshot restore fences a ready System through
    ``ready → restoring → {ready|paused|failed}``: a running restore returns to ``ready``, a
    ``start_paused`` restore lands in ``paused`` (the guest's vCPUs are suspended, awaiting
    ``control.power(resume)`` back to ``ready``), and an interrupted/failed revert goes to
    ``failed``. Ordinary teardown first enters ``tearing_down`` from any state with a domain, then
    reaches ``torn_down`` only after provider cleanup and its mutation obligations commit
    together. ``paused`` is a resting state, not ``ready``, so the ``ready ⇒ running`` invariant
    the snapshot/SSH tools rely on holds.
    """

    PROVISIONING = "provisioning"
    READY = "ready"
    REPROVISIONING = "reprovisioning"
    RESTORING = "restoring"
    PAUSED = "paused"
    CRASHING = "crashing"
    CRASHED = "crashed"
    TEARING_DOWN = "tearing_down"
    TORN_DOWN = "torn_down"
    FAILED = "failed"


#: Non-terminal :class:`SystemState`\ s in which a bound System legitimately has **no** per-System
#: overlay file yet still needs its rootfs base: the pre-overlay create window (``provisioning``)
#: and the re-materialize window (``reprovisioning``/``restoring``), each of which
#: reads or re-creates the overlay against the base with the overlay momentarily absent. The
#: investigation-scoped rootfs reclaim sweep's condition (b) (ADR-0441 §6) must **not** unlink a
#: base while any referencing System is in one of these states, even though no overlay file pins it.
#: Co-located with :class:`SystemState` and guarded by ``test_reclaim_classification_is_exhaustive``
#: so a new non-terminal state added without being classified here reddens CI.
ROOTFS_BASE_PRE_OVERLAY_SYSTEM_STATES: frozenset[SystemState] = frozenset(
    {
        SystemState.PROVISIONING,
        SystemState.REPROVISIONING,
        SystemState.RESTORING,
        SystemState.TEARING_DOWN,
    }
)

#: The remaining non-terminal :class:`SystemState`\ s: a live guest whose overlay file **does** back
#: the base (``ready``/``paused``/``crashing``/``crashed``). These pin the base only through the
#: overlay-file probe (ADR-0441 §6 condition (a)), never via state. Kept explicit — together with
#: :data:`ROOTFS_BASE_PRE_OVERLAY_SYSTEM_STATES` and the terminal states — so the drift guard
#: reddens when a new non-terminal state escapes classification.
ROOTFS_BASE_OVERLAY_BACKED_SYSTEM_STATES: frozenset[SystemState] = frozenset(
    {
        SystemState.READY,
        SystemState.PAUSED,
        SystemState.CRASHING,
        SystemState.CRASHED,
    }
)


class InvestigationState(StrEnum):
    """Project-scoped campaign; becomes ``active`` on its first Run."""

    OPEN = "open"
    ACTIVE = "active"
    CLOSED = "closed"
    ABANDONED = "abandoned"


# Provenance: install/boot progress in run_steps ledger ADR-0179.
class RunState(StrEnum):
    """Build-phase lifecycle of a Run; one build per Run, a failed step is terminal.

    ``succeeded`` means the **build** step succeeded — not that the kernel is installed or
    booted. Install and boot progress live in the ``run_steps`` ledger and are surfaced by
    ``runs.get`` as ``data.steps``. A terminal install failure may fail a build-succeeded
    Run; a terminal boot failure preserves ``succeeded`` for ``boot_readiness`` evidence
    instead.
    """

    CREATED = "created"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"


class DebugSessionState(StrEnum):
    """One boot = one session; ends at reboot/crash (``detached``)."""

    ATTACH = "attach"
    LIVE = "live"
    DETACHED = "detached"


# Provenance: System snapshot child ledger ADR-0378.
class SnapshotState(StrEnum):
    """A ``snapshots`` ledger row's lifecycle (child of a System).

    A row is minted ``creating`` when a ``systems.snapshot`` job is enqueued and resolves to
    ``available`` on success or ``failed`` on error/cancel. ``available → failed`` covers a
    later invalidation. ``failed`` is terminal; deletion is row removal, not a state.
    """

    CREATING = "creating"
    AVAILABLE = "available"
    FAILED = "failed"


# Provenance: hot-plug device ledger ADR-0823.
class SystemDeviceState(StrEnum):
    """A ``system_devices`` ledger row's lifecycle (child of a System).

    ``plugging`` and ``unplugging`` are the transient states a plug/un-plug job fences on;
    ``failed`` and ``lost`` rows stay in the ledger until an un-plug removes them. Deletion
    is row removal, not a state. ``unplugging`` may fall back to the state it came from when
    the provider refuses, so every non-transient state is an exit of ``unplugging``.
    """

    PLUGGING = "plugging"
    ATTACHED = "attached"
    UNPLUGGING = "unplugging"
    FAILED = "failed"
    LOST = "lost"


class JobState(StrEnum):
    """Durable job lifecycle; ``running → queued`` is a bounded-retry requeue."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"


class ExternalBootActivationState(StrEnum):
    """Durable external-boot activation lifecycle (ADR-0583)."""

    PREPARING = "preparing"
    PREPARED = "prepared"
    ACTIVATING = "activating"
    ACTIVE = "active"
    RECOVERING = "recovering"
    RECOVERED = "recovered"
    RECOVERY_CONFLICT = "recovery_conflict"
    RECOVERY_FAILED = "recovery_failed"
    ABANDONED = "abandoned"
    TORN_DOWN = "torn_down"


class ExternalBootReservationState(StrEnum):
    """Recovery-store capacity reservation lifecycle (ADR-0583)."""

    PENDING = "pending"
    READY = "ready"


class IllegalTransition(ValueError):
    """Raised when a state change is not permitted by the guard table.

    A programming/invariant error, distinct from the operational failures in
    :class:`kdive.domain.errors.ErrorCategory`.
    """


# Adjacency nested by enum class: each member maps to its allowed successors
# (terminals -> empty). StrEnum members hash by their string value, so members of
# different enums that share a value (e.g. several `"failed"`) collide in a single
# dict; nesting by the class object (hashed by identity) keeps each lifecycle's
# table isolated.
_TRANSITIONS: dict[type[StrEnum], dict[StrEnum, frozenset[StrEnum]]] = {
    ResourceStatus: {
        ResourceStatus.AVAILABLE: frozenset({ResourceStatus.DEGRADED, ResourceStatus.OFFLINE}),
        ResourceStatus.DEGRADED: frozenset({ResourceStatus.AVAILABLE, ResourceStatus.OFFLINE}),
        ResourceStatus.OFFLINE: frozenset({ResourceStatus.AVAILABLE, ResourceStatus.DEGRADED}),
    },
    AllocationState: {
        AllocationState.REQUESTED: frozenset(
            {AllocationState.GRANTED, AllocationState.RELEASED, AllocationState.FAILED}
        ),
        AllocationState.GRANTED: frozenset(
            {
                AllocationState.ACTIVE,
                AllocationState.RELEASING,
                AllocationState.EXPIRED,
                AllocationState.FAILED,
            }
        ),
        AllocationState.ACTIVE: frozenset(
            {AllocationState.RELEASING, AllocationState.EXPIRED, AllocationState.FAILED}
        ),
        AllocationState.RELEASING: frozenset({AllocationState.RELEASED, AllocationState.FAILED}),
        AllocationState.RELEASED: frozenset(),
        AllocationState.EXPIRED: frozenset(),
        AllocationState.FAILED: frozenset(),
    },
    SystemState: {
        SystemState.PROVISIONING: frozenset(
            {SystemState.READY, SystemState.FAILED, SystemState.TEARING_DOWN}
        ),
        SystemState.READY: frozenset(
            {
                SystemState.CRASHING,
                SystemState.TEARING_DOWN,
                SystemState.REPROVISIONING,
                SystemState.RESTORING,
                SystemState.FAILED,
            }
        ),
        SystemState.REPROVISIONING: frozenset(
            {SystemState.READY, SystemState.FAILED, SystemState.TEARING_DOWN}
        ),
        SystemState.RESTORING: frozenset(
            {
                SystemState.READY,
                SystemState.PAUSED,
                SystemState.TEARING_DOWN,
                SystemState.FAILED,
            }
        ),
        SystemState.PAUSED: frozenset(
            {SystemState.READY, SystemState.TEARING_DOWN, SystemState.FAILED}
        ),
        SystemState.CRASHING: frozenset(
            {
                SystemState.CRASHED,
                SystemState.REPROVISIONING,
                SystemState.FAILED,
                SystemState.TEARING_DOWN,
            }
        ),
        SystemState.CRASHED: frozenset({SystemState.TEARING_DOWN, SystemState.FAILED}),
        SystemState.TEARING_DOWN: frozenset({SystemState.TORN_DOWN}),
        SystemState.TORN_DOWN: frozenset(),
        SystemState.FAILED: frozenset(),
    },
    InvestigationState: {
        InvestigationState.OPEN: frozenset(
            {InvestigationState.ACTIVE, InvestigationState.CLOSED, InvestigationState.ABANDONED}
        ),
        InvestigationState.ACTIVE: frozenset(
            {InvestigationState.CLOSED, InvestigationState.ABANDONED}
        ),
        InvestigationState.CLOSED: frozenset(),
        InvestigationState.ABANDONED: frozenset(),
    },
    RunState: {
        RunState.CREATED: frozenset(
            {RunState.RUNNING, RunState.SUCCEEDED, RunState.FAILED, RunState.CANCELED}
        ),
        RunState.RUNNING: frozenset({RunState.SUCCEEDED, RunState.FAILED, RunState.CANCELED}),
        RunState.SUCCEEDED: frozenset({RunState.FAILED}),
        RunState.FAILED: frozenset(),
        RunState.CANCELED: frozenset(),
    },
    DebugSessionState: {
        DebugSessionState.ATTACH: frozenset({DebugSessionState.LIVE, DebugSessionState.DETACHED}),
        DebugSessionState.LIVE: frozenset({DebugSessionState.DETACHED}),
        DebugSessionState.DETACHED: frozenset(),
    },
    SnapshotState: {
        SnapshotState.CREATING: frozenset({SnapshotState.AVAILABLE, SnapshotState.FAILED}),
        SnapshotState.AVAILABLE: frozenset({SnapshotState.FAILED}),
        SnapshotState.FAILED: frozenset(),
    },
    SystemDeviceState: {
        SystemDeviceState.PLUGGING: frozenset(
            {SystemDeviceState.ATTACHED, SystemDeviceState.FAILED}
        ),
        SystemDeviceState.ATTACHED: frozenset(
            {SystemDeviceState.UNPLUGGING, SystemDeviceState.LOST}
        ),
        SystemDeviceState.UNPLUGGING: frozenset(
            {SystemDeviceState.ATTACHED, SystemDeviceState.FAILED, SystemDeviceState.LOST}
        ),
        SystemDeviceState.FAILED: frozenset({SystemDeviceState.UNPLUGGING}),
        SystemDeviceState.LOST: frozenset({SystemDeviceState.UNPLUGGING}),
    },
    JobState: {
        JobState.QUEUED: frozenset({JobState.RUNNING, JobState.CANCELED}),
        JobState.RUNNING: frozenset(
            {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELED, JobState.QUEUED}
        ),
        JobState.SUCCEEDED: frozenset(),
        JobState.FAILED: frozenset(),
        JobState.CANCELED: frozenset(),
    },
    ExternalBootActivationState: {
        ExternalBootActivationState.PREPARING: frozenset(
            {
                ExternalBootActivationState.PREPARED,
                ExternalBootActivationState.ABANDONED,
                ExternalBootActivationState.RECOVERY_CONFLICT,
                ExternalBootActivationState.TORN_DOWN,
            }
        ),
        ExternalBootActivationState.PREPARED: frozenset(
            {
                ExternalBootActivationState.ACTIVATING,
                ExternalBootActivationState.RECOVERING,
                ExternalBootActivationState.RECOVERY_CONFLICT,
                ExternalBootActivationState.TORN_DOWN,
            }
        ),
        ExternalBootActivationState.ACTIVATING: frozenset(
            {
                ExternalBootActivationState.ACTIVE,
                ExternalBootActivationState.RECOVERING,
                ExternalBootActivationState.RECOVERY_CONFLICT,
                ExternalBootActivationState.TORN_DOWN,
            }
        ),
        ExternalBootActivationState.ACTIVE: frozenset(
            {
                ExternalBootActivationState.RECOVERING,
                ExternalBootActivationState.RECOVERY_CONFLICT,
                ExternalBootActivationState.TORN_DOWN,
            }
        ),
        ExternalBootActivationState.RECOVERING: frozenset(
            {
                ExternalBootActivationState.RECOVERED,
                ExternalBootActivationState.RECOVERY_FAILED,
                ExternalBootActivationState.RECOVERY_CONFLICT,
                ExternalBootActivationState.TORN_DOWN,
            }
        ),
        ExternalBootActivationState.RECOVERY_CONFLICT: frozenset(
            {ExternalBootActivationState.RECOVERING, ExternalBootActivationState.TORN_DOWN}
        ),
        ExternalBootActivationState.RECOVERED: frozenset({ExternalBootActivationState.TORN_DOWN}),
        ExternalBootActivationState.RECOVERY_FAILED: frozenset(
            {ExternalBootActivationState.TORN_DOWN}
        ),
        ExternalBootActivationState.ABANDONED: frozenset({ExternalBootActivationState.TORN_DOWN}),
        ExternalBootActivationState.TORN_DOWN: frozenset(),
    },
    ExternalBootReservationState: {
        ExternalBootReservationState.PENDING: frozenset({ExternalBootReservationState.READY}),
        ExternalBootReservationState.READY: frozenset(),
    },
}


def can_transition(frm: StrEnum, to: StrEnum) -> bool:
    """Report whether ``frm → to`` is a legal transition.

    Args:
        frm: The current state.
        to: The proposed next state. Must be a member of the same enum as ``frm``.

    Returns:
        ``True`` if the edge is in the guard table; ``False`` otherwise (including
        self-transitions, which are never legal).

    Raises:
        TypeError: If ``frm`` and ``to`` are different enums, or ``frm`` is not a
            known lifecycle state — both signal a caller bug, not a denied
            transition.
    """
    if type(frm) is not type(to):
        raise TypeError(
            f"cannot compare states across {type(frm).__name__} and {type(to).__name__}"
        )
    table = _TRANSITIONS.get(type(frm))
    if table is None:
        raise TypeError(f"{type(frm).__name__} is not a known lifecycle")
    successors = table.get(frm)
    if successors is None:
        raise TypeError(f"{type(frm).__name__}.{frm.name} is not a known lifecycle state")
    return to in successors


def ensure_transition(frm: StrEnum, to: StrEnum) -> None:
    """Raise :class:`IllegalTransition` unless ``frm → to`` is legal."""
    if not can_transition(frm, to):
        raise IllegalTransition(f"illegal {type(frm).__name__} transition: {frm} -> {to}")
