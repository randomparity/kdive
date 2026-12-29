"""Fault-inject provider runtime composition."""

from __future__ import annotations

from collections.abc import Mapping

from kdive.components.references import (
    ROOTFS_COMPONENT,
    ComponentKind,
    ComponentSourceKind,
)
from kdive.components.validation import ComponentSourceCapabilities
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.runtime import (
    ChangeRecovery,
    ConsoleCapabilities,
    DebugCapabilities,
    ProviderRuntime,
    ProviderSupport,
    ResourceBindingCapabilities,
)
from kdive.providers.fault_inject.capabilities import (
    FAULT_RATE_KEY,
    MAX_LATENCY_S_KEY,
    validate_capabilities,
)
from kdive.providers.fault_inject.console import FaultInjectConsole
from kdive.providers.fault_inject.debug.gdb import (
    FaultInjectDebugEngine,
    fault_inject_attach_seam,
)
from kdive.providers.fault_inject.debug.introspect import FaultInjectIntrospect
from kdive.providers.fault_inject.faulting.engine import FaultEngine
from kdive.providers.fault_inject.inventory import FaultInjectInventory, FaultInjectReaper
from kdive.providers.fault_inject.lifecycle.connect import FaultInjectConnect
from kdive.providers.fault_inject.lifecycle.control import FaultInjectControl
from kdive.providers.fault_inject.lifecycle.external_boot import FaultInjectExternalBoot
from kdive.providers.fault_inject.lifecycle.faulted import (
    FaultedConnect,
    FaultedControl,
    FaultedHotplug,
    FaultedInstall,
    FaultedProvisioning,
    FaultedRetrieve,
)
from kdive.providers.fault_inject.lifecycle.hotplug import (
    ADVERTISED_KINDS,
    FaultInjectHotplug,
    HotplugBehaviour,
)
from kdive.providers.fault_inject.lifecycle.install import FaultInjectInstall
from kdive.providers.fault_inject.lifecycle.provisioning import (
    FaultInjectProvisioning,
    fault_inject_system_handle,
)
from kdive.providers.fault_inject.profile_policy import FaultInjectProfilePolicy
from kdive.providers.fault_inject.retrieve import FaultInjectRetrieve
from kdive.providers.fault_inject.work import FaultInjectWork
from kdive.providers.infra.reaping import InfraReaper
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.store.assembly import UNCONFIGURED_OBJECT_STORE
from kdive.store.objectstore import ObjectStore


def _component_sources() -> ComponentSourceCapabilities:
    # ROOTFS only, mirroring local-libvirt: it is the one kind a caller can supply, and the one
    # kind `reject_unsupported_component_source` is reached for (ADR-0563, #1942). The former
    # KERNEL, VMLINUX, CONFIG, PATCH and INITRD entries declared a rejection that never happened.
    # Re-declare a kind in the same change that adds the caller entry point and its enforcement
    # call site; the guard in `tests/providers/test_capability_parity.py` fails a declaration
    # without one.
    accepted: dict[ComponentKind, frozenset[ComponentSourceKind]] = {
        ROOTFS_COMPONENT: frozenset({"catalog", "local"}),
    }
    return ComponentSourceCapabilities(
        provider=ResourceKind.FAULT_INJECT.value,
        accepted_component_sources=accepted,
    )


def build_reaper(inventory: FaultInjectInventory) -> InfraReaper:
    return FaultInjectReaper(inventory)


def build_runtime(
    *,
    invocation: ProviderInvocation,
    store: ObjectStore = UNCONFIGURED_OBJECT_STORE,
    inventory: FaultInjectInventory | None = None,
    work: FaultInjectWork | None = None,
    engine: FaultEngine | None = None,
    hotplug_behaviour: HotplugBehaviour | None = None,
    secret_registry: SecretRegistry | None = None,
) -> ProviderRuntime:
    """Build fault-inject mock provider ports (ADR-0072 happy path; ADR-0074 faults).

    The runtime also binds per resource row: ``for_resource(name, capabilities)`` re-assembles the
    fault wrappers and hot-plug behaviour from that row's capabilities over the same stateful
    ports (ADR-0074 amendment, #3716). A given ``work`` brings the store that captures write to.
    """
    inventory = inventory if inventory is not None else FaultInjectInventory()
    work = work if work is not None else FaultInjectWork(inventory, store=store)
    introspect = FaultInjectIntrospect(store_factory=lambda: store)
    external_boot = FaultInjectExternalBoot()
    hotplug = FaultInjectHotplug(inventory, hotplug_behaviour)
    connector = FaultInjectConnect(inventory)
    guest_console = FaultInjectConsole(inventory, secret_registry or SecretRegistry())
    console = ConsoleCapabilities(guest_console, reader_factory=lambda: guest_console)
    debug = DebugCapabilities(
        attach_seam=fault_inject_attach_seam,
        engine=FaultInjectDebugEngine(),
        make_recorded=work.make_recorded,
    )

    def assemble(
        engine: FaultEngine | None,
        behaviour: HotplugBehaviour | None,
        invocation: ProviderInvocation,
        host: str | None = None,
    ) -> ProviderRuntime:
        def rebind(
            name: str,
            capabilities: Mapping[str, object] | None,
            next_invocation: ProviderInvocation,
        ) -> ProviderRuntime:
            if capabilities is None:
                return assemble(engine, behaviour, next_invocation, name)
            return _from_capabilities(name, capabilities, next_invocation)

        install = FaultInjectInstall(work, invocation=invocation)
        faulted_install = (
            FaultedInstall(install, engine, invocation=invocation)
            if engine is not None
            else install
        )
        provisioner = FaultInjectProvisioning(inventory, work, invocation=invocation, host=host)
        controller = FaultInjectControl(inventory, work, invocation=invocation)
        retrieve = FaultInjectRetrieve(
            inventory, work, invocation=invocation, store_factory=lambda: store
        )
        port = hotplug.with_behaviour(behaviour)
        return ProviderRuntime(
            system_handle=fault_inject_system_handle,
            profile_policy=FaultInjectProfilePolicy(),
            provisioner=(
                FaultedProvisioning(provisioner, engine, invocation=invocation)
                if engine is not None
                else provisioner
            ),
            installer=faulted_install,
            booter=faulted_install,
            connector=(
                FaultedConnect(connector, engine, inventory, invocation=invocation)
                if engine is not None
                else connector
            ),
            controller=(
                FaultedControl(controller, engine, inventory, invocation=invocation)
                if engine is not None
                else controller
            ),
            retriever=(
                FaultedRetrieve(retrieve, engine, invocation=invocation)
                if engine is not None
                else retrieve
            ),
            crash_postmortem=retrieve,
            vmcore_introspector=introspect,
            live_introspector=introspect,
            support=_support(),
            debug=debug,
            console=console,
            external_boot=external_boot,
            external_boot_preparation=external_boot,
            external_boot_recovery_objects=external_boot,
            device_hotplug=(
                FaultedHotplug(port, engine, inventory) if engine is not None else port
            ),
            work_status=work,
            running_kernel=inventory,
            guest_crash=inventory,
            capture_spool=work,
            change_recovery=ChangeRecovery(
                "fault-inject", reply_lost=lambda exc: isinstance(exc, TimeoutError)
            ),
            binding=ResourceBindingCapabilities(
                rebind_for_resource=lambda name: assemble(engine, behaviour, invocation, name),
                rebind_with_capabilities=rebind,
            ),
        )

    def _from_capabilities(
        name: str, capabilities: Mapping[str, object], invocation: ProviderInvocation
    ) -> ProviderRuntime:
        # The build-time engine and behaviour are defaults a row without the keys inherits.
        return assemble(
            _engine_from(capabilities) or engine,
            HotplugBehaviour.from_capabilities(capabilities) or hotplug_behaviour,
            invocation,
            name,
        )

    return assemble(engine, hotplug_behaviour, invocation)


def _engine_from(capabilities: Mapping[str, object]) -> FaultEngine | None:
    """Return the row's engine, or ``None`` when no fault or latency is configured (ADR-0074)."""
    try:
        validate_capabilities(capabilities)
    except CategorizedError:
        raise CategorizedError(
            "cannot bind fault-inject Resource: invalid fault configuration; "
            "ask the operator to check its capabilities",
            category=ErrorCategory.CONFIGURATION_ERROR,
        ) from None
    if not capabilities.get(FAULT_RATE_KEY) and not capabilities.get(MAX_LATENCY_S_KEY):
        return None
    return FaultEngine.from_capabilities(capabilities)


def _support() -> ProviderSupport:
    return ProviderSupport(
        supports_build=True,
        supports_boot=True,
        supports_diagnostic_sysrq=True,
        supports_crash_watch=True,
        component_sources=_component_sources(),
        capture_methods=frozenset(
            {
                CaptureMethod.CONSOLE,
                CaptureMethod.HOST_DUMP,
                CaptureMethod.GDBSTUB,
                CaptureMethod.KDUMP,
            }
        ),
        # ADR-0208: fault-inject reports its synthetic capability: both connector transports
        # and both introspection modes FaultInjectIntrospect realizes.
        debug_transports=frozenset({"gdbstub", "drgn-live"}),
        introspection=frozenset({"offline-vmcore", "live"}),
        hotplug_devices=ADVERTISED_KINDS,
        forced_unplug_devices=ADVERTISED_KINDS,
    )
