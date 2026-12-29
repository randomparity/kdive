"""Neutral provider runtime contract.

The dataclass in this module is the high-level MCP and worker provider seam. It imports only
provider port protocols and domain value types; concrete provider assembly stays in
``kdive.providers.assembly.composition``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

from psycopg_pool import AsyncConnectionPool

from kdive.components.validation import ComponentSourceCapabilities
from kdive.domain.capture import CaptureMethod
from kdive.images.planes.base import RootfsBuildPlane
from kdive.profiles.provider_policy import ProfilePolicy
from kdive.profiles.provisioning import RootfsSource
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.ports.authority import AuthorityCapability
from kdive.providers.ports.capture_spool import CaptureSpoolPort
from kdive.providers.ports.console import ConsoleReader, ConsoleSnapshotter
from kdive.providers.ports.debug import (
    AttachSeam,
    GdbMiEngine,
)
from kdive.providers.ports.external_boot import (
    ExternalBootPorts,
    ExternalBootPreparationPorts,
    ExternalBootRecoveryObjectPorts,
)
from kdive.providers.ports.fault_injection import FaultInjectionInspector
from kdive.providers.ports.guest_crash import GuestCrashPort
from kdive.providers.ports.handles import SystemHandle
from kdive.providers.ports.lifecycle import (
    Booter,
    Connector,
    Controller,
    DebugTransportKind,
    DeviceHotplugger,
    HotplugDeviceKind,
    Installer,
    IntrospectionMode,
    Provisioner,
    Snapshotter,
)
from kdive.providers.ports.retrieve import (
    CrashPostmortem,
    LiveIntrospector,
    Retriever,
    VmcoreIntrospector,
)
from kdive.providers.ports.running_kernel import RunningKernelPort
from kdive.providers.ports.traffic import TrafficCaptureOperationPorts, TrafficCapturer
from kdive.providers.ports.work_status import (
    ChangeTarget,
    RecordedChange,
    WorkAnswer,
    WorkState,
    WorkStatusPort,
)
from kdive.serialization import JsonValue

type SystemHandleResolver = Callable[[UUID, str | None], SystemHandle]
type DiscoveryRegistrar = Callable[[AsyncConnectionPool], Awaitable[None]]
type RootfsValidator = Callable[[RootfsSource], None]
type StagedVolumeProbe = Callable[[list[str]], Awaitable[dict[str, str]]]
type ResourceDetailProjector = Callable[
    [AsyncConnectionPool, tuple[str, ...]], Awaitable[dict[str, JsonValue]]
]
type ConsoleReaderFactory = Callable[[], ConsoleReader]


def _unconfigured_component_sources() -> ComponentSourceCapabilities:
    return ComponentSourceCapabilities(provider="unconfigured", accepted_component_sources={})


class MakeRecorded(Protocol):
    def __call__[T](
        self, change: RecordedChange, target: ChangeTarget, call: Callable[[], T]
    ) -> T: ...


@dataclass(frozen=True, slots=True)
class DebugCapabilities:
    """Optional live-debug capability group for providers that support gdb/MI."""

    attach_seam: AttachSeam
    engine: GdbMiEngine
    # Runs a recorded call so that ``check_work`` can answer about it later. Without one, the calls
    # of this provider cannot be recorded yet, so they are refused (#3989, #3934).
    make_recorded: MakeRecorded | None = None


@dataclass(frozen=True, slots=True)
class ProviderSupport:
    """Provider-advertised support metadata read by admission and surfaces."""

    component_sources: ComponentSourceCapabilities = field(
        default_factory=_unconfigured_component_sources
    )
    capture_methods: frozenset[CaptureMethod] = frozenset()
    debug_transports: frozenset[DebugTransportKind] = frozenset()
    introspection: frozenset[IntrospectionMode] = frozenset()
    # System snapshot/restore support (ADR-0378). A static provider property (no libvirt I/O),
    # read at admission and surfaced on ``systems.get`` so an agent can discover it before use.
    # Fail-closed default: a future bare-metal provider leaves it False.
    supports_snapshots: bool = False
    # Host-side network traffic capture support (ADR-0385). Static provider property, surfaced on
    # ``systems.get`` for discovery. Fail-closed: only local-libvirt advertises it today.
    supports_traffic_capture: bool = False
    # Diagnostic magic-SysRq injection support (ADR-0285/0427). Static provider property read at the
    # ``control.diagnostic_sysrq`` gate. Fail-closed: a provider that cannot inject SysRq into its
    # guests' consoles leaves it False and the tool refuses with ``capability_unsupported``.
    supports_diagnostic_sysrq: bool = False
    # Out-of-band crash-signature console-watch support (ADR-0367/0427). Static provider property
    # read at the ``control.watch_for_crash`` gate. Fail-closed: a provider whose console the
    # platform cannot watch leaves it False and the tool refuses with ``capability_unsupported``.
    supports_crash_watch: bool = False
    # Required ports can be refusing stubs; their presence is not advertised support (ADR-0813).
    supports_build: bool = False
    supports_boot: bool = False
    # Device hot-plug kinds this provider can prove (ADR-0823). Fail closed: empty means
    # unsupported, and a provider advertises only the kinds it can attach and observe.
    hotplug_devices: frozenset[HotplugDeviceKind] = frozenset()
    # Kinds whose forced un-plug the provider proves leaves the device absent (ADR-0828). Must be
    # a subset of `hotplug_devices`; empty means no forced un-plug.
    forced_unplug_devices: frozenset[HotplugDeviceKind] = frozenset()


@dataclass(frozen=True, slots=True)
class RootfsCapabilities:
    """Rootfs validation and build support for providers that own those planes."""

    validator: RootfsValidator | None = None
    build_plane: RootfsBuildPlane | None = None


@dataclass(frozen=True, slots=True)
class ResourceDetailCapabilities:
    """Inventory-detail projection and remote staged-volume probing support."""

    projector: ResourceDetailProjector | None = None
    staged_volume_probe: StagedVolumeProbe | None = None


@dataclass(frozen=True, slots=True)
class ConsoleCapabilities:
    """Provider-managed console reads and artifact snapshots."""

    snapshotter: ConsoleSnapshotter
    # Construct readers lazily so assembly needs no configured object store (ADR-0076).
    # Required when SysRq or crash-watch is advertised; absence never selects local storage.
    reader_factory: ConsoleReaderFactory | None = None


@dataclass(frozen=True, slots=True)
class BootstrapKeyCapabilities:
    """System bootstrap-key overlay customization support."""

    customizer: Callable[[str], Callable[[str], None]]


@dataclass(frozen=True, slots=True)
class ResourceBindingCapabilities:
    """Per-resource runtime rebinding support for multi-resource providers."""

    rebind_for_resource: Callable[[str], ProviderRuntime]
    # Optional: a provider whose behaviour is configured on the resource row's capabilities jsonb
    # (fault-inject, ADR-0900) receives name, optional capabilities and explicit invocation.
    # None retains the current row configuration; a mapping replaces it. Absent the hook, the
    # resolver's capabilities are ignored and ``rebind_for_resource`` serves every binding.
    rebind_with_capabilities: (
        Callable[[str, Mapping[str, object] | None, ProviderInvocation], ProviderRuntime] | None
    ) = None


class DomainPresence(Protocol):
    """Whether this runtime's own daemon defines a domain; a fault raises, never reads absent."""

    def is_defined(self, domain_name: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class ChangeRecovery:
    """What recovery may conclude about a change that this runtime was making (#3940)."""

    # How the worker reaches a provider on its own host. A reboot of that host ends the change, and
    # only the same endpoint can say what became of it.
    local_endpoint: str
    # Whether an error means that the provider's answer was lost, so the change may still run.
    # Any other error is the provider's answer.
    reply_lost: Callable[[BaseException], bool]


def _require_capability_port_parity(
    *, advertised: bool, port: object | None, capability_name: str, port_name: str
) -> None:
    if advertised != (port is not None):
        raise ValueError(f"{capability_name} must match whether {port_name} is configured")


@dataclass(frozen=True, slots=True)
class ProviderRuntime:
    """Typed provider ports for the active runtime."""

    profile_policy: ProfilePolicy
    provisioner: Provisioner
    installer: Installer
    booter: Booter
    connector: Connector
    controller: Controller
    retriever: Retriever
    crash_postmortem: CrashPostmortem
    vmcore_introspector: VmcoreIntrospector
    live_introspector: LiveIntrospector
    system_handle: SystemHandleResolver
    # The platform-owned root device cmdline (ADR-0183). ``"root=/dev/vda"`` for direct-kernel
    # boot (local-libvirt's whole-disk-ext4 overlay); ``None`` when the in-guest bootloader owns
    # the root device (remote-libvirt inherits ``root=UUID=…`` via ``grubby --copy-default``).
    platform_root_cmdline: str | None = "root=/dev/vda"
    discovery_registrar: DiscoveryRegistrar | None = None
    # Provider-advertised support (ADR-0208). Defaults fail closed: an unconfigured or partially
    # wired provider advertises no capture, debug, introspection, or component-source capability.
    support: ProviderSupport = field(default_factory=ProviderSupport)
    debug: DebugCapabilities | None = None
    rootfs: RootfsCapabilities | None = None
    resource_details: ResourceDetailCapabilities | None = None
    console: ConsoleCapabilities | None = None
    bootstrap_key: BootstrapKeyCapabilities | None = None
    binding: ResourceBindingCapabilities | None = None
    # System snapshot port (ADR-0378); ``None`` when the provider does not support snapshots
    # (kept consistent with ``support.supports_snapshots is False``).
    snapshot: Snapshotter | None = None
    # Host-side traffic capture port (ADR-0385); ``None`` when unsupported (kept consistent with
    # ``support.supports_traffic_capture is False``).
    traffic_capturer: TrafficCapturer | None = None
    traffic_capture_operation: TrafficCaptureOperationPorts | None = None
    # Device hot-plug port (ADR-0823); ``None`` when ``support.hotplug_devices`` is empty.
    device_hotplug: DeviceHotplugger | None = None
    # Provider-neutral external Run-boot operations (ADR-0583); None when this runtime does not
    # expose direct lifecycle mutation ports. Authority-backed execution uses its separate route.
    external_boot: ExternalBootPorts | None = None
    # Server-owned materialize/prepare receipt seam (ADR-0595). Kept separate from worker
    # lifecycle mutation ports so composition can fail closed for providers without receipts.
    external_boot_preparation: ExternalBootPreparationPorts | None = None
    # Exact quarantine-object observation/disposition. Separate from whole recovery cleanup so
    # an administrative repair cannot turn an opaque caller reference into arbitrary provider I/O.
    external_boot_recovery_objects: ExternalBootRecoveryObjectPorts | None = None
    # Internal worker route, not an advertised provider operation (ADR-0606).
    authority: AuthorityCapability | None = None
    # What this runtime's own daemon defines. Absent where no stranded observation runs (ADR-0816).
    domain_presence: DomainPresence | None = None
    # Read-only guest fault-injection inspector (ADR-0825). Local-libvirt only; no support flag.
    fault_injection: FaultInjectionInspector | None = None
    # Reports whether earlier provider work has ended (#3987). Ask through ``check_work``.
    work_status: WorkStatusPort | None = None
    # Says which kernel a guest runs. Without it that is unknown, and a boot is not checked.
    running_kernel: RunningKernelPort | None = None
    # Says whether a guest crashed. Without it none may be crashed, as nobody could confirm it.
    guest_crash: GuestCrashPort | None = None
    # Absent where an interrupted change could never be proved finished, so none may start (#3940).
    change_recovery: ChangeRecovery | None = None
    # Dump files that a lost capture leaves on the worker's host. None if captures leave none there.
    capture_spool: CaptureSpoolPort | None = None

    def __post_init__(self) -> None:
        if (self.support.supports_diagnostic_sysrq or self.support.supports_crash_watch) and (
            self.console is None or self.console.reader_factory is None
        ):
            raise ValueError("advertised console operations require a console reader")
        _require_capability_port_parity(
            advertised=self.support.supports_snapshots,
            port=self.snapshot,
            capability_name="support.supports_snapshots",
            port_name="snapshot",
        )
        _require_capability_port_parity(
            advertised=self.support.supports_traffic_capture,
            port=self.traffic_capturer,
            capability_name="support.supports_traffic_capture",
            port_name="traffic_capturer",
        )
        _require_capability_port_parity(
            advertised=bool(self.support.hotplug_devices),
            port=self.device_hotplug,
            capability_name="support.hotplug_devices",
            port_name="device_hotplug",
        )
        if not self.support.forced_unplug_devices <= self.support.hotplug_devices:
            raise ValueError(
                "support.forced_unplug_devices must be a subset of support.hotplug_devices: "
                f"{sorted(self.support.forced_unplug_devices - self.support.hotplug_devices)}"
            )

    def check_work(self, change: RecordedChange, target: ChangeTarget) -> WorkAnswer:
        """Ask whether an earlier change has ended; a missing port reads as unknown."""
        if self.work_status is None:
            return WorkAnswer(WorkState.UNKNOWN)
        return self.work_status.check_work(change, target)

    async def register_discovery(self, pool: AsyncConnectionPool) -> None:
        if self.discovery_registrar is not None:
            await self.discovery_registrar(pool)

    def for_resource(
        self,
        resource_name: str,
        capabilities: Mapping[str, object] | None = None,
        *,
        invocation: ProviderInvocation,
    ) -> ProviderRuntime:
        """Return a runtime bound to ``resource_name``; identity when no rebind hook is set.

        The resolver calls this at the per-op chokepoint so a provider serving many hosts
        (remote-libvirt) resolves the *allocated* host's connection config, while single-host
        providers return themselves unchanged (ADR-0187). ``capabilities`` is the resource row's
        jsonb; only a provider that sets ``rebind_with_capabilities`` reads it (ADR-0074).
        An omitted mapping preserves that provider's current configuration while replacing
        invocation. The invocation belongs to this operation, never to shared inventory.
        """
        if self.binding is None:
            return self
        if self.binding.rebind_with_capabilities is not None:
            return self.binding.rebind_with_capabilities(resource_name, capabilities, invocation)
        return self.binding.rebind_for_resource(resource_name)
