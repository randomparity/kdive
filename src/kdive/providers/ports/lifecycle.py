"""Provision, install, connect, and control provider contracts."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, NamedTuple, Protocol, TypeGuard
from uuid import UUID

from kdive.domain.capture import CaptureMethod
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import PowerAction
from kdive.profiles.provisioning import ProvisioningProfile
from kdive.providers.ports._common import config_error
from kdive.providers.ports.handles import SystemHandle, TransportHandle
from kdive.serialization import JsonValue

# The handle-scheme decode set (`TransportHandleData.kind`), NOT the agent-facing transport
# token set. Connectors emit: gdbstub (all), ssh (local drgn-live realization), drgn-live
# (fault-inject). Remote drgn-live emits a bare domain name (unschemed) — never decoded here
# (ADR-0085).
TransportHandleKind = Literal["gdbstub", "ssh", "drgn-live"]
_TRANSPORT_KINDS: frozenset[TransportHandleKind] = frozenset(("gdbstub", "ssh", "drgn-live"))

# Agent-facing debug-session transport values accepted by ``debug.start_session`` and provider
# connectors. Keep this separate from ``TransportHandleKind``: local drgn-live is realized as an
# ``ssh://`` handle, while remote drgn-live is an unschemed domain handle.
DebugTransportKind = Literal["gdbstub", "drgn-live"]
DEBUG_TRANSPORT_KINDS: frozenset[DebugTransportKind] = frozenset(("gdbstub", "drgn-live"))

# The introspection modes a provider can serve, mirroring ``DebugTransportKind`` (ADR-0208):
# ``offline-vmcore`` is ``introspect.from_vmcore``, ``live`` is ``introspect.run``, and
# ``live-script`` is ``introspect.script`` (the live arbitrary-drgn-script tier, ADR-0240). Read
# as part of the ProviderRuntime capability descriptor; empty ⇒ the corresponding tool is
# unsupported.
IntrospectionMode = Literal["offline-vmcore", "live", "live-script"]
INTROSPECTION_MODES: frozenset[IntrospectionMode] = frozenset(
    ("offline-vmcore", "live", "live-script")
)


def domain_ownership_refusal(domain_name: str) -> CategorizedError:
    """The refusal for a domain that is not proved to belong to the System of its name (#3947).

    Nothing of the domain was changed or removed.
    """
    return CategorizedError(
        "the domain of this name is not proved to belong to this System (its KDIVE metadata, "
        "name or root disk differs, or cannot be read); it was left untouched. An operator has "
        "to inspect the domain on its host",
        category=ErrorCategory.CONFLICT,
        details={"reason": "domain_ownership_unproved", "domain": domain_name},
        terminal=True,
    )


class UnchangedGuestError(CategorizedError):
    """A provider refused a call before it changed anything of the guest (#3948)."""

    @classmethod
    def of(cls, error: CategorizedError) -> UnchangedGuestError:
        return cls(
            str(error), category=error.category, details=error.details, terminal=error.terminal
        )


def root_disk_moved_refusal(domain_name: str) -> CategorizedError:
    """The refusal to install while the guest writes to another disk file than its root disk."""
    return CategorizedError(
        "the guest runs from a disk-only snapshot, so a kernel cannot be installed in it; a "
        "restore does not help. Delete every disk-only snapshot with systems.delete_snapshot, or "
        "call systems.reprovision if one cannot be deleted",
        category=ErrorCategory.CONFLICT,
        details={"reason": "root_disk_moved", "domain": domain_name},
        terminal=True,
    )


def provision_leftovers_refusal(system_id: UUID, leftovers: list[str]) -> CategorizedError:
    """The refusal to provision over what an earlier provision of the System left (#3949).

    Nothing was changed or removed.
    """
    return CategorizedError(
        f"an earlier provision of this System left its {', '.join(leftovers)} behind; tear the "
        "System down and create a new one",
        category=ErrorCategory.CONFLICT,
        details={
            "reason": "provision_leftovers",
            "system_id": str(system_id),
            "leftovers": leftovers,
        },
        terminal=True,
    )


def is_domain_ownership_refusal(error: BaseException) -> TypeGuard[CategorizedError]:
    """Whether ``error`` is :func:`domain_ownership_refusal`: its call touched nothing."""
    return (
        isinstance(error, CategorizedError)
        and error.details.get("reason") == "domain_ownership_unproved"
    )


class TransportHandleData(NamedTuple):
    """A decoded transport handle: the transport kind and its loopback endpoint."""

    kind: TransportHandleKind
    host: str
    port: int

    def encode(self) -> str:
        """Serialize to the ``<kind>://host:port`` wire form."""
        return f"{self.kind}://{self.host}:{self.port}"

    @classmethod
    def decode(cls, raw: str) -> TransportHandleData:
        """Parse a serialized ``<kind>://host:port`` handle."""
        scheme, sep, remainder = raw.partition("://")
        if not sep or scheme not in _TRANSPORT_KINDS:
            raise config_error("transport handle has no known transport scheme")
        kind = scheme
        host, sep, port_text = remainder.rpartition(":")
        if not sep or not host:
            raise config_error("transport handle must be <kind>://host:port")
        try:
            port = int(port_text)
        except ValueError as exc:
            raise config_error("transport handle port must be numeric") from exc
        if port <= 0 or port > 65535:
            raise config_error("transport handle port is outside 1..65535")
        return cls(kind, host, port)


@dataclass(frozen=True, slots=True)
class InstallRequest:
    """Inputs for staging a built kernel into a System for one Run."""

    system_id: UUID
    run_id: UUID
    kernel_ref: str
    cmdline: str
    method: CaptureMethod = CaptureMethod.HOST_DUMP
    initrd_ref: str | None = None
    debuginfo_ref: str | None = None
    artifact_versions: dict[str, str] | None = None
    # The System's accelerator; scales an install-time guest power-off (ADR-0341, ADR-0679).
    accel: str | None = None


class Provisioner(Protocol):
    """Provisioning port keyed on the already-minted System id."""

    def provision(
        self,
        system_id: UUID,
        profile: ProvisioningProfile,
        *,
        overlay_customizers: tuple[Callable[[str], None], ...] = (),
        bootstrap_pubkey: str | None = None,
        job_id: UUID | None = None,
    ) -> str:
        """Create and start a System, returning the provider domain name.

        ``overlay_customizers`` (ADR-0289, #963) run in provider-defined order against a
        freshly-created overlay only — never on a provision retry that reuses an existing one. A
        provider without a local overlay to customize (e.g. a synthetic or remote-volume-backed
        plane) accepts and ignores this argument.

        ``bootstrap_pubkey`` (ADR-0291, #966) is the System's ensured bootstrap **public** key.
        local-libvirt ignores it (its injection is the pre-boot ``overlay_customizers`` path);
        remote-libvirt injects it into the running guest over the guest agent when its SSH-parity
        forward is configured. The two carriers coexist because the injection phases differ
        (overlay file before boot vs. running guest after agent-ready).

        ``job_id`` (ADR-0522, #1740) is the provision job this call runs under. It is the *holder*
        a provider's durable in-flight state is fenced on: local-libvirt's uploaded-rootfs fetch
        records a ``rootfs_fetch_leases`` row naming it, and the reclaim honours that row exactly
        while ``jobs.state = 'running' AND jobs.lease_expires_at > now()``, so a worker killed
        mid-download stops pinning its base on the job-lease interval rather than on a deadline
        nothing renews. Providers with no such state ignore it. ``None`` means "no job owns this
        call" — the admission-time validator's lane — and a provider that needs a holder degrades
        rather than failing, because a lane with no job to fence on is not an error, it just has no
        fence.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for invalid provider-specific profile
                data, ``MISSING_DEPENDENCY`` for unavailable provider tools or materialization
                seams, ``PROVISIONING_FAILURE`` for domain/rootfs creation failures,
                ``INFRASTRUCTURE_FAILURE`` for provider-control-plane faults, or
                ``TRANSPORT_FAILURE`` when a remote provider's control channel cannot
                connect (the spec's documented mapping for remote planes).
        """
        ...

    def teardown(self, domain_name: str) -> None:
        """Destroy provider state for a domain name.

        Local-libvirt and fault-inject refuse, untouched, a domain of a System's name that is not
        that System's (:func:`domain_ownership_refusal`); remote-libvirt does not check yet.

        Raises:
            CategorizedError: ``CONFLICT`` for such a domain, ``INFRASTRUCTURE_FAILURE`` when the
                provider cannot complete
                or verify teardown, or ``TRANSPORT_FAILURE`` when a remote provider's
                control channel cannot connect.
        """
        ...

    def read_resolved_cpu(self, system_id: UUID) -> dict[str, JsonValue] | None:
        """The running domain's live-verified guest CPU baseline, or ``None`` (ADR-0369).

        Best-effort and side-effect-free: read post-provision to record the CPU the System actually
        booted with (``{model, vendor?, arch, baseline_level?}``). Never raises — a fault, an
        unreadable/unexpanded ``<cpu>``, or a provider with no live-verified reading returns
        ``None``. local-libvirt reads the running domain (host-passthrough resolves to the host
        CPU); remote and fault-inject return ``None`` (remote keeps its selection-time snapshot).
        """
        ...


class Installer(Protocol):
    """Install port keyed on System and Run ids."""

    def install(self, request: InstallRequest) -> None:
        """Install a built kernel into a System and confirm guest readiness.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for invalid capture/install inputs,
                ``STALE_HANDLE`` for vanished artifact refs, ``INFRASTRUCTURE_FAILURE`` for
                store IO failures, ``INSTALL_FAILURE`` for provider install faults,
                ``READINESS_FAILURE`` for guest readiness command failures, or
                ``BOOT_TIMEOUT`` when the guest never becomes ready.
        """
        ...


class Booter(Protocol):
    """Boot port: power-cycle the domain and confirm run-readiness."""

    def boot(self, system_id: UUID, *, accel: str | None = None) -> None:
        """Boot a System after installation and confirm run-readiness.

        ``accel`` is the System's persisted accelerator (``"kvm"`` / ``"tcg"`` / ``None``,
        ADR-0339). The local-libvirt booter scales its boot-readiness window by it (ADR-0341):
        KVM is unscaled, while TCG and an unknown/``None`` accelerator get the generous
        (scaled) window so an over-optimistic classification degrades to a slow-but-correct
        boot rather than a spurious timeout. Other providers accept and ignore it. The default
        ``None`` yields the safe (scaled) window for any caller that omits it.

        Raises:
            CategorizedError: ``INSTALL_FAILURE`` for provider boot faults,
                ``READINESS_FAILURE`` for guest readiness command failures, or
                ``BOOT_TIMEOUT`` when the guest never becomes ready.
        """
        ...


class Connector(Protocol):
    """Connect port for opening and closing debug transports."""

    def open_transport(
        self,
        system: SystemHandle,
        kind: DebugTransportKind,
        *,
        ssh_forward_port: int | None = None,
    ) -> TransportHandle:
        """Open a debug transport and return an opaque handle.

        ``ssh_forward_port`` is the loopback SSH port an authority-owned local System reported
        (ADR-0811) for a drgn-live attach whose domain this process cannot read. Only that attach
        passes it; a provider that resolves the endpoint itself ignores it.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for an unknown transport kind,
                ``MISSING_DEPENDENCY`` for unavailable provider seams,
                ``TRANSPORT_FAILURE`` for tunnel allocation faults, or
                ``DEBUG_ATTACH_FAILURE`` when the endpoint cannot be attached.
        """
        ...

    def close_transport(self, handle: TransportHandle) -> None:
        """Close a previously opened transport handle.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for malformed handles,
                ``MISSING_DEPENDENCY`` for unavailable provider seams, or
                ``TRANSPORT_FAILURE`` when teardown of the tunnel fails.
        """
        ...

    def recorded_ssh_endpoint(
        self, system: SystemHandle, *, ssh_forward_port: int | None = None
    ) -> tuple[str, int] | None:
        """Return the recorded SSH ``(host, port)`` for ``system``, or ``None`` (ADR-0271).

        ``None`` means the System was not provisioned with an SSH forward, so no agent SSH is
        available. Providers without a local SSH endpoint to disclose return ``None``.

        ``ssh_forward_port`` is the SSH port an authority-owned System reported, for a domain this
        process cannot read: a loopback forward on local-libvirt (ADR-0811), a port on the
        instance's ``ssh_addr`` on remote-libvirt (ADR-0815). It replaces the provider's own read.

        An implementation **may** distinguish a different configuration fault instead of
        collapsing it here — a System with no domain on the provider's connection, say — by
        raising a ``CONFIGURATION_ERROR`` carrying a discriminating ``details["reason"]``, so a
        caller can report which condition occurred (ADR-0658). This is permitted, not required,
        and implementers differ: local-libvirt distinguishes the absent domain, while
        remote-libvirt still returns ``None`` for it. A caller must therefore treat ``None`` as
        "no forward is available to disclose" and read the reason only when one is raised.

        Raises:
            CategorizedError: ``INFRASTRUCTURE_FAILURE`` on an unexpected provider read error;
                ``CONFIGURATION_ERROR`` for a configuration fault an implementation chooses to
                distinguish from an absent forward.
        """
        ...


class Controller(Protocol):
    """Control port keyed on provider domain name."""

    def power(self, domain_name: str, action: PowerAction) -> None:
        """Apply a power operation to a provider domain.

        Raises:
            CategorizedError: ``CONTROL_FAILURE`` for absent domains or provider power
                faults, ``CONFIGURATION_ERROR`` for invalid provider connection
                configuration, ``INFRASTRUCTURE_FAILURE`` for provider setup faults, or
                ``TRANSPORT_FAILURE`` when a remote provider's control channel cannot
                connect.
        """
        ...

    def force_crash(self, domain_name: str) -> None:
        """Trigger a guest crash path for vmcore capture.

        Raises:
            CategorizedError: ``CONTROL_FAILURE`` for absent domains or provider crash
                trigger faults, ``CONFIGURATION_ERROR`` for invalid provider connection
                configuration, ``INFRASTRUCTURE_FAILURE`` for provider setup faults, or
                ``TRANSPORT_FAILURE`` when a remote provider's control channel cannot
                connect.
        """
        ...

    def diagnostic_sysrq(self, domain_name: str, trigger: str) -> None:
        """Inject one non-destructive magic SysRq into a guest (ADR-0285).

        ``trigger`` is a single magic-SysRq character from the diagnostic allowlist (the tool
        validates it before enqueue). The resulting kernel dump is captured from the console
        by the worker handler, not returned here. A keystroke injection is fire-and-forget. A
        provider that injects through the guest console can wait a bounded time for the guest
        to acknowledge the SysRq there (ADR-0880).

        Raises:
            CategorizedError: ``CONTROL_FAILURE`` for an absent domain or provider injection
                fault, ``CONFIGURATION_ERROR`` for an unsupported trigger or architecture,
                an invalid provider connection configuration, or a guest that did not
                acknowledge a console injection (``reason=no_console_output``),
                ``INFRASTRUCTURE_FAILURE`` for provider setup faults, or
                ``TRANSPORT_FAILURE`` when a remote provider's
                control channel cannot connect. A provider that does not support SysRq
                injection raises ``CONTROL_FAILURE``.
        """
        ...


class Snapshotter(Protocol):
    """Snapshot port keyed on provider domain name (ADR-0378).

    A provider that advertises ``ProviderSupport.supports_snapshots`` wires a ``Snapshotter``
    into ``ProviderRuntime.snapshot``. Snapshots are internal (stored inside the domain's disk
    image), so ``delete``/``delete_all`` free the data with no external object-store cleanup.
    """

    def create(self, domain_name: str, name: str, *, include_memory: bool) -> None:
        """Create a named checkpoint of a domain.

        ``include_memory`` captures the live RAM+CPU state (a full system checkpoint, guest
        must be running); otherwise a disk-only snapshot. A pre-existing snapshot of ``name`` is
        replaced.

        Raises:
            CategorizedError: ``INFRASTRUCTURE_FAILURE`` for a provider snapshot fault or an
                absent domain, ``CONFIGURATION_ERROR`` for invalid provider connection
                configuration.
        """
        ...

    def revert(self, domain_name: str, name: str, *, start_paused: bool) -> None:
        """Revert a domain to a named checkpoint.

        ``start_paused`` leaves the guest's vCPUs suspended after the revert (for a debugger
        attach before execution resumes); otherwise the guest runs.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for a missing snapshot,
                ``INFRASTRUCTURE_FAILURE`` for a provider revert fault or an absent domain.
        """
        ...

    def delete(self, domain_name: str, name: str) -> None:
        """Delete a named checkpoint; idempotent (a missing snapshot is a no-op).

        Raises:
            CategorizedError: ``INFRASTRUCTURE_FAILURE`` for a provider delete fault.
        """
        ...

    def delete_all(self, domain_name: str) -> None:
        """Delete every checkpoint of a domain; idempotent. Called at teardown so ``undefine``
        cannot fail on residual snapshot metadata.

        Raises:
            CategorizedError: ``INFRASTRUCTURE_FAILURE`` for a provider delete fault.
        """
        ...


class HotplugDeviceKind(StrEnum):
    """The device kinds a provider can hot-plug (ADR-0823)."""

    NIC = "nic"
    DISK = "disk"


@dataclass(frozen=True, slots=True)
class DeviceSpec:
    """One device to plug, as the ledger row describes it (ADR-0823)."""

    kind: HotplugDeviceKind
    # kdive's ledger id; the provider embeds it in the device's name.
    device_id: str
    # nic only: provider network or virtual switch; ``None`` selects the provider default.
    network: str | None
    # disk only: size of the new empty scratch disk in gigabytes.
    size_gb: int | None


@dataclass(frozen=True, slots=True)
class PlugOutcome:
    """What ``plug`` reports back for the ledger row (ADR-0823)."""

    # Opaque; the only thing ``unplug`` and ``is_attached`` take to find the device.
    provider_handle: str
    # Guest-visible identity: ``{"mac": ...}`` for a nic, ``{"serial": ...}`` for a disk.
    identity: Mapping[str, str]
    # ``False``: the provider accepted the request and is still working.
    settled: bool


class DeviceHotplugger(Protocol):
    """Device hot-plug port keyed on provider domain name (ADR-0823).

    A provider that advertises ``ProviderSupport.hotplug_devices`` wires a ``DeviceHotplugger``
    into ``ProviderRuntime.device_hotplug``. Every method refuses a kind outside the advertised
    set with ``CONFIGURATION_ERROR``. Started mutations run to completion under the worker's
    System lock; the remaining window bounds observation rather than cancelling their threads
    (ADR-0831). ``unplug`` never forces the guest: it issues the graceful request only;
    ``force_unplug`` (ADR-0828) is the separate admin-gated op for a provider that can force.
    """

    def plug(self, domain_name: str, spec: DeviceSpec) -> PlugOutcome:
        """Attach a new device; idempotent on ``spec.device_id``.

        Plugging an already-attached ``device_id`` returns its outcome.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for a kind outside the advertised set or
                an unknown network (``data.reason: unknown_network``), ``CONTROL_FAILURE`` when
                the provider refuses, ``INFRASTRUCTURE_FAILURE`` for a provider fault, an absent
                domain, or a stopped one (``data.reason: domain_not_running``).
        """
        ...

    def unplug(
        self,
        domain_name: str,
        device_id: str,
        provider_handle: str | None,
        *,
        kind: HotplugDeviceKind,
    ) -> bool:
        """Request graceful removal of a device of ``kind``; idempotent.

        ``kind`` is the ledger row's kind: an absent device leaves no XML to read it from, and only
        a ``disk`` has a backing volume to free.

        Returns ``True`` when the device is gone (an absent ``disk`` counts, after freeing any
        backing volume it still holds) and ``False`` when the provider accepted the request and
        has not finished; the caller then polls ``is_attached``. ``provider_handle`` is ``None``
        only when a worker died between the provider call and the ledger commit; the provider
        then finds the device by ``device_id``.

        Raises:
            CategorizedError: ``CONTROL_FAILURE`` with ``data.reason: unplug_refused`` when the
                guest or provider refuses, or ``handle_unknown`` when the device cannot be
                found without a handle; ``INFRASTRUCTURE_FAILURE`` for a provider fault, an
                absent domain, or a stopped domain that still holds the device
                (``data.reason: domain_not_running``). An absent device on a stopped domain
                is not an error: it returns ``True`` after freeing any backing volume.
        """
        ...

    def force_unplug(
        self,
        domain_name: str,
        device_id: str,
        provider_handle: str | None,
        *,
        kind: HotplugDeviceKind,
    ) -> bool:
        """Remove a device of ``kind`` without waiting for the guest to release it (ADR-0828).

        Idempotent. ``kind`` is the ledger row's kind, as for ``unplug``. Semantics are
        ``unplug``'s except that the guest's cooperation is not awaited. ``True``
        means the device is gone (an absent device counts);
        ``False`` means the provider accepted the request and the caller polls ``is_attached``.
        Called only for kinds in ``ProviderSupport.forced_unplug_devices``.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` with
                ``data.reason: forced_unplug_unsupported`` when the provider cannot force the
                device's kind; ``CONTROL_FAILURE`` with ``data.reason: unplug_refused`` and
                ``data.forced: true`` when the provider refuses; otherwise as ``unplug``.
        """
        ...

    def is_attached(
        self,
        domain_name: str,
        device_id: str,
        provider_handle: str | None,
        *,
        kind: HotplugDeviceKind,
    ) -> bool:
        """Whether the device is present and settled; polled while a plug or un-plug settles.

        The first absent look at a ``disk`` frees its backing volume, so the worker drains
        that callback as a mutation. A ``nic`` observation is read-only and has no storage
        to free; its waiter is bounded by the remaining observation window.

        Raises:
            CategorizedError: ``INFRASTRUCTURE_FAILURE`` for a provider fault.
        """
        ...

    def release_all(self, domain_name: str) -> None:
        """Remove every kdive-plugged device and backing volume of a domain, best effort.

        Idempotent. Called at teardown and reprovision, like ``Snapshotter.delete_all``.

        Raises:
            CategorizedError: ``INFRASTRUCTURE_FAILURE`` for a provider fault.
        """
        ...
