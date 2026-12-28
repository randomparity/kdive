"""Fault-inject provider composition tests."""

from __future__ import annotations

import asyncio
from typing import cast
from uuid import UUID, uuid4

import pytest

from kdive.artifacts.storage import (
    ArtifactWriteRequest,
    ConditionalArtifactWriteRequest,
    FetchedArtifact,
    StoredArtifact,
)
from kdive.components.references import ROOTFS_COMPONENT
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.profiles.provisioning import ProvisioningProfile
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.fault_inject import composition
from kdive.providers.fault_inject._common import SYNTHETIC_BUILD_ID, TENANT, fake_core
from kdive.providers.fault_inject.debug.gdb import (
    FaultInjectDebugEngine,
    fault_inject_attach_seam,
)
from kdive.providers.fault_inject.debug.introspect import FaultInjectIntrospect
from kdive.providers.fault_inject.faulting.engine import FaultEngine, FaultPlane
from kdive.providers.fault_inject.inventory import (
    FaultInjectInventory,
    FaultInjectReaper,
    synthetic_host_id,
)
from kdive.providers.fault_inject.lifecycle.connect import FaultInjectConnect, synthetic_port
from kdive.providers.fault_inject.lifecycle.control import FaultInjectControl
from kdive.providers.fault_inject.lifecycle.external_boot import FaultInjectExternalBoot
from kdive.providers.fault_inject.lifecycle.faulted import FaultedInstall, FaultedProvisioning
from kdive.providers.fault_inject.lifecycle.install import FaultInjectInstall
from kdive.providers.fault_inject.lifecycle.provisioning import FaultInjectProvisioning
from kdive.providers.fault_inject.profile_policy import FaultInjectProfilePolicy
from kdive.providers.fault_inject.retrieve import FaultInjectRetrieve
from kdive.providers.fault_inject.work import FaultInjectWork
from kdive.providers.infra.reaping import HostDomains, OwnedDomain
from kdive.providers.ports.handles import SystemHandle
from kdive.providers.ports.lifecycle import (
    DebugTransportKind,
    InstallRequest,
    TransportHandleData,
)
from kdive.security.artifacts.crash_commands import validate_crash_commands


def test_inventory_owned_runtime_has_no_discovery_registrar() -> None:
    runtime = composition.build_runtime(invocation=ProviderInvocation.synchronous())
    assert runtime.profile_policy.kind is ResourceKind.FAULT_INJECT
    registrar = runtime.discovery_registrar
    assert registrar is None


def test_build_reaper_wraps_the_supplied_inventory() -> None:
    inventory = FaultInjectInventory()
    domain = FaultInjectProvisioning(inventory).provision(
        uuid4(), profile=cast(ProvisioningProfile, object())
    )
    reaper = composition.build_reaper(inventory)

    assert isinstance(reaper, FaultInjectReaper)
    assert reaper._inventory is inventory
    assert [item.name for item in inventory.owned_domains()] == [domain]


def test_build_runtime_wires_fault_inject_ports_and_capabilities() -> None:
    runtime = composition.build_runtime(
        inventory=FaultInjectInventory(), invocation=ProviderInvocation.synchronous()
    )

    assert isinstance(runtime.profile_policy, FaultInjectProfilePolicy)
    assert isinstance(runtime.provisioner, FaultInjectProvisioning)
    assert isinstance(runtime.installer, FaultInjectInstall)
    assert isinstance(runtime.booter, FaultInjectInstall)
    assert isinstance(runtime.connector, FaultInjectConnect)
    assert isinstance(runtime.controller, FaultInjectControl)
    assert isinstance(runtime.retriever, FaultInjectRetrieve)
    assert isinstance(runtime.crash_postmortem, FaultInjectRetrieve)
    assert isinstance(runtime.vmcore_introspector, FaultInjectIntrospect)
    assert isinstance(runtime.live_introspector, FaultInjectIntrospect)
    assert runtime.support.capture_methods == frozenset(
        {
            CaptureMethod.CONSOLE,
            CaptureMethod.HOST_DUMP,
            CaptureMethod.GDBSTUB,
            CaptureMethod.KDUMP,
        }
    )
    # ADR-0208: fault-inject reports its synthetic capability — both transports its connector
    # accepts (gdbstub + drgn-live) and both introspection modes FaultInjectIntrospect realizes.
    assert runtime.support.debug_transports == frozenset({"gdbstub", "drgn-live"})
    assert runtime.support.introspection == frozenset({"offline-vmcore", "live"})
    assert runtime.debug is not None
    assert isinstance(runtime.debug.engine, FaultInjectDebugEngine)
    assert runtime.debug.attach_seam is fault_inject_attach_seam
    assert isinstance(runtime.external_boot, FaultInjectExternalBoot)
    assert runtime.rootfs is None
    assert runtime.support.component_sources.provider == ResourceKind.FAULT_INJECT.value
    # ROOTFS only — the one kind with a caller entry point and an enforcement call site
    # (ADR-0563, #1942). Equality, not containment: an added kind must fail here too.
    assert runtime.support.component_sources.accepted_component_sources == {
        ROOTFS_COMPONENT: frozenset({"catalog", "local"}),
    }


def test_build_runtime_wires_the_supplied_inventory_into_the_provisioner() -> None:
    inventory = FaultInjectInventory()
    runtime = composition.build_runtime(
        inventory=inventory, invocation=ProviderInvocation.synchronous()
    )
    provisioner = cast(FaultInjectProvisioning, runtime.provisioner)

    system_id = uuid4()
    domain = provisioner.provision(system_id, profile=cast(ProvisioningProfile, object()))

    assert [item.name for item in inventory.owned_domains()] == [domain]


@pytest.mark.parametrize("capabilities", [None, {}, {"fault_rate": {"provision": 0.0}}])
def test_a_bound_runtime_puts_its_domains_on_the_bound_host(
    capabilities: dict[str, object] | None,
) -> None:
    inventory = FaultInjectInventory()
    invocation = ProviderInvocation.synchronous()
    runtime = composition.build_runtime(inventory=inventory, invocation=invocation)
    bound = runtime.for_resource("host-a", capabilities, invocation=invocation)
    system_id = uuid4()
    domain = bound.provisioner.provision(system_id, cast(ProvisioningProfile, object()))

    assert asyncio.run(composition.build_reaper(inventory).list_owned()) == [
        HostDomains(
            ResourceKind.FAULT_INJECT,
            (OwnedDomain(domain, system_id),),
            resource_name="host-a",
            host_id=synthetic_host_id("host-a"),
        )
    ]


def test_build_runtime_without_engine_uses_unwrapped_happy_path_ports() -> None:
    runtime = composition.build_runtime(
        inventory=FaultInjectInventory(), invocation=ProviderInvocation.synchronous()
    )

    assert not isinstance(runtime.provisioner, FaultedProvisioning)
    assert not isinstance(runtime.installer, FaultedInstall)
    assert not isinstance(runtime.booter, FaultedInstall)


def test_build_runtime_with_engine_wraps_provision_and_install_planes() -> None:
    inventory = FaultInjectInventory()
    engine = FaultEngine(
        seed=7,
        fault_rate={FaultPlane.PROVISION.value: 1.0, FaultPlane.INSTALL.value: 1.0},
        max_latency_s={},
    )
    runtime = composition.build_runtime(
        inventory=inventory, engine=engine, invocation=ProviderInvocation.synchronous()
    )

    assert isinstance(runtime.provisioner, FaultedProvisioning)
    assert isinstance(runtime.installer, FaultedInstall)
    assert isinstance(runtime.booter, FaultedInstall)

    system_id = uuid4()
    with pytest.raises(CategorizedError):
        runtime.provisioner.provision(system_id, profile=cast(ProvisioningProfile, object()))


def test_build_runtime_engine_install_wrapper_draws_then_delegates() -> None:
    engine = FaultEngine(
        seed=7,
        fault_rate={FaultPlane.INSTALL.value: 0.0, FaultPlane.BOOT.value: 0.0},
        max_latency_s={},
    )
    runtime = composition.build_runtime(
        inventory=FaultInjectInventory(), engine=engine, invocation=ProviderInvocation.synchronous()
    )

    system_id = uuid4()
    request = InstallRequest(
        system_id=system_id,
        run_id=uuid4(),
        kernel_ref="kernel-ref",
        cmdline="console=ttyS0",
    )

    assert runtime.installer.install(request) is None
    assert runtime.booter.boot(system_id) is None


def test_build_runtime_engine_wrapper_delegates_to_the_supplied_inventory() -> None:
    inventory = FaultInjectInventory()
    engine = FaultEngine(seed=7, fault_rate={FaultPlane.PROVISION.value: 0.0}, max_latency_s={})
    runtime = composition.build_runtime(
        inventory=inventory, engine=engine, invocation=ProviderInvocation.synchronous()
    )

    system_id = uuid4()
    domain = runtime.provisioner.provision(system_id, profile=cast(ProvisioningProfile, object()))

    assert [item.name for item in inventory.owned_domains()] == [domain]


class _RecordingStore:
    """A StorePort double that records each write and returns a key-bearing result."""

    def __init__(self) -> None:
        self.requests: list[ConditionalArtifactWriteRequest] = []
        self.reads: list[tuple[str, str | None]] = []

    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
        return StoredArtifact(
            key=request.key(),
            etag="etag",
            sensitivity=request.sensitivity,
            retention_class=request.retention_class,
            version_id="test-version",
        )

    def create_if_absent(self, request: ConditionalArtifactWriteRequest) -> StoredArtifact:
        self.requests.append(request)
        assert request.metadata == {"vmcore-execution": str(UUID(int=1)), "vmcore-kind": "capture"}
        return StoredArtifact(
            request.key, "etag", request.sensitivity, request.retention_class, "test-version"
        )

    def get_artifact(
        self, key: str, etag: str | None, *, version_id: str | None = None
    ) -> FetchedArtifact:
        self.reads.append((key, version_id))
        return FetchedArtifact(b"core", Sensitivity.SENSITIVE, "vmcore")


def _retrieve(store: _RecordingStore) -> FaultInjectRetrieve:
    inventory = FaultInjectInventory()
    return FaultInjectRetrieve(
        inventory,
        FaultInjectWork(inventory, store=store),
        invocation=ProviderInvocation.synchronous(),
        store_factory=lambda: store,
    )


def test_introspect_outputs_are_empty_but_non_null_collections() -> None:
    introspect = FaultInjectIntrospect(store_factory=_RecordingStore)

    offline = introspect.from_vmcore(
        vmcore_ref="v", vmcore_version_id="core-v1", debuginfo_ref="d", expected_build_id="b"
    )
    live = introspect.introspect_live(
        transport_handle="gdbstub://127.0.0.1:1234", helper="drgn", key_path="/tmp/key"
    )

    for output in (offline, live):
        assert output.tasks == {}
        assert output.modules == {}
        assert output.sysinfo == {}
        assert output.truncated is False


def test_synthetic_port_is_stable_and_within_the_documented_range() -> None:
    # "fi-38" hashes to a digest above the 64512-wide modulus and is byte-order
    # sensitive, so its exact port pins the modulus bounds and the big-endian read.
    port = synthetic_port("fi-38")

    assert port == 1089
    assert 1024 <= port <= 65535
    assert synthetic_port("fi-38") == port
    assert synthetic_port("fault-inject-other") != port


def test_open_transport_encodes_the_handle_derived_loopback_port() -> None:
    connect = FaultInjectConnect()
    system = SystemHandle("fault-inject-domain")

    handle = connect.open_transport(system, "gdbstub")

    decoded = TransportHandleData.decode(handle)
    assert decoded.kind == "gdbstub"
    assert decoded.host == "127.0.0.1"
    assert decoded.port == synthetic_port(str(system))


def test_open_transport_error_names_the_rejected_kind() -> None:
    connect = FaultInjectConnect()

    with pytest.raises(CategorizedError) as excinfo:
        connect.open_transport(
            SystemHandle("fault-inject-domain"), cast(DebugTransportKind, "bogus")
        )

    assert "bogus" in str(excinfo.value)


def test_attach_seam_attachment_carries_a_live_controller(tmp_path) -> None:
    attachment = fault_inject_attach_seam(
        host="127.0.0.1", port=1234, run_id="run", transcript_path=tmp_path / "s.log"
    )

    assert attachment.controller is not None
    assert attachment.rsp_host == "127.0.0.1"
    assert attachment.rsp_port == 1234


def test_debug_engine_breakpoints_number_sequentially_with_full_fields(tmp_path) -> None:
    engine = FaultInjectDebugEngine()
    attachment = fault_inject_attach_seam(
        host="127.0.0.1", port=1234, run_id="run", transcript_path=tmp_path / "s.log"
    )

    first = engine.set_breakpoint(attachment, "vfs_read")
    second = engine.set_breakpoint(attachment, "do_exit")

    assert first.number == "1"
    assert second.number == "2"
    assert first.type == "breakpoint"
    assert first.func == "vfs_read"
    assert first.enabled is True


def test_clear_breakpoint_removes_only_the_named_one(tmp_path) -> None:
    engine = FaultInjectDebugEngine()
    attachment = fault_inject_attach_seam(
        host="127.0.0.1", port=1234, run_id="run", transcript_path=tmp_path / "s.log"
    )
    first = engine.set_breakpoint(attachment, "vfs_read")
    second = engine.set_breakpoint(attachment, "do_exit")

    engine.clear_breakpoint(attachment, first.number)

    remaining = engine.list_breakpoints(attachment)
    assert [ref.number for ref in remaining] == [second.number]


def test_clear_breakpoint_is_a_noop_for_an_unknown_number(tmp_path) -> None:
    engine = FaultInjectDebugEngine()
    attachment = fault_inject_attach_seam(
        host="127.0.0.1", port=1234, run_id="run", transcript_path=tmp_path / "s.log"
    )
    kept = engine.set_breakpoint(attachment, "vfs_read")

    engine.clear_breakpoint(attachment, "999")

    remaining = engine.list_breakpoints(attachment)
    assert [ref.number for ref in remaining] == [kept.number]


def test_capture_writes_sensitive_and_redacted_vmcore_artifacts() -> None:
    store = _RecordingStore()
    retrieve = _retrieve(store)
    system_id = uuid4()

    run_id = uuid4()
    output = retrieve.capture(system_id, run_id, CaptureMethod.HOST_DUMP, execution_id=UUID(int=1))

    raw_req, redacted_req = store.requests
    assert raw_req.key == f"{TENANT}/runs/{run_id}/vmcore-host_dump-{UUID(int=1)}"
    assert raw_req.sensitivity is Sensitivity.SENSITIVE
    assert redacted_req.key == raw_req.key + "-redacted"
    assert redacted_req.sensitivity is Sensitivity.REDACTED

    for req in store.requests:
        assert req.data == fake_core(system_id, None)
        assert req.retention_class == "vmcore"

    assert output.raw.key == raw_req.key
    assert output.raw.sensitivity is Sensitivity.SENSITIVE
    assert output.redacted.key == redacted_req.key
    assert output.redacted.sensitivity is Sensitivity.REDACTED
    assert output.vmcore_build_id == SYNTHETIC_BUILD_ID
    assert output.raw_size_bytes == len(fake_core(system_id, None))


def test_crash_postmortem_maps_each_command_to_a_synthetic_result() -> None:
    retrieve = _retrieve(_RecordingStore())

    output = retrieve.run_crash_postmortem(
        vmcore_ref="v",
        vmcore_version_id="core-v1",
        debuginfo_ref="d",
        expected_build_id="b",
        commands=["bt", "ps"],
    )

    assert output.results == {"bt": "synthetic", "ps": "synthetic"}
    assert output.transcript == "fault-inject postmortem"
    assert output.truncated is False


def test_crash_postmortem_rejection_carries_the_reason_in_details() -> None:
    retrieve = _retrieve(_RecordingStore())
    bad_command = "bt | sh"
    reason = validate_crash_commands([bad_command])
    assert reason is not None

    with pytest.raises(CategorizedError) as excinfo:
        retrieve.run_crash_postmortem(
            vmcore_ref="v",
            vmcore_version_id="core-v1",
            debuginfo_ref="d",
            expected_build_id="b",
            commands=[bad_command],
        )

    error = excinfo.value
    assert str(error) == "crash command batch rejected"
    assert error.category is ErrorCategory.CONFIGURATION_ERROR
    assert error.details == {"reason": reason}
