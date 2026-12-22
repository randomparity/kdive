"""Tests for provider runtime composition."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest
from psycopg_pool import AsyncConnectionPool

import kdive.config as config
from kdive.artifacts.storage import StoredArtifact
from kdive.components.references import ROOTFS_COMPONENT
from kdive.domain.capacity.state import ResourceStatus
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.catalog.discovery import ResourceRecord
from kdive.domain.catalog.resource_capabilities import CONCURRENT_ALLOCATION_CAP_KEY
from kdive.domain.catalog.resources import ResourceKind
from kdive.observability.console_telemetry import ConsoleTelemetry
from kdive.profiles.provisioning import ProvisioningProfile
from kdive.providers.assembly import composition
from kdive.providers.core.discovery_registration import (
    DiscoveryRegistrationTarget,
    ProviderDiscoveryRegistration,
)
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.profile_policy import FaultInjectProfilePolicy
from kdive.providers.infra.reaping import OwnedDomain
from kdive.providers.local_libvirt.debug.fault_inject import LocalLibvirtFaultInjection
from kdive.providers.local_libvirt.profile_policy import LocalLibvirtProfilePolicy
from kdive.providers.local_libvirt.rootfs_build import LocalLibvirtRootfsBuildPlane
from kdive.providers.ports.authority import AuthorityRequestSender
from kdive.providers.ports.handles import (
    SystemHandle,
    TransportHandle,
)
from kdive.providers.ports.lifecycle import InstallRequest
from kdive.providers.ports.retrieve import (
    CaptureOutput,
    CrashOutput,
    IntrospectOutput,
    LiveScriptOutput,
)
from kdive.providers.remote_libvirt.config import RemoteAuthorityBinding
from kdive.providers.remote_libvirt.lifecycle.control import RemoteLibvirtControl
from kdive.providers.remote_libvirt.lifecycle.install import RemoteLibvirtInstall
from kdive.providers.remote_libvirt.lifecycle.provisioning import RemoteLibvirtProvisioning
from kdive.providers.remote_libvirt.profile_policy import RemoteLibvirtProfilePolicy
from kdive.providers.remote_libvirt.retrieve.postmortem import CrashPostmortemAdapter
from kdive.providers.remote_libvirt.retrieve.provider import RemoteLibvirtRetrieve
from kdive.providers.remote_libvirt.rootfs_build import RemoteLibvirtRootfsBuildPlane
from kdive.providers.shared.runtime_paths import libvirt_system_handle
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.store.objectstore import ObjectStore
from tests.db.conftest import (  # noqa: F401 -- pytest fixture re-exports
    _migrated_db,
    migrated_url,
    postgres_url,
)

_REMOTE_INVENTORY = """
schema_version = 2
[[image]]
provider = "remote-libvirt"
name = "base"
arch = "x86_64"
format = "qcow2"
root_device = "/dev/vda"
visibility = "public"
[image.source]
kind = "staged"
volume = "base.qcow2"
[[remote_libvirt]]
name = "host"
uri = "qemu+tls://host.example/system"
gdb_addr = "192.168.10.20"
gdbstub_range = "47000:47099"
client_cert_ref = "clientcert.pem"
client_key_ref = "clientkey.pem"  # pragma: allowlist secret
ca_cert_ref = "cacert.pem"
base_image = "base"
cost_class = "remote"
vcpus = 8
memory_mb = 16384
"""


def _declare_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "systems.toml"
    path.write_text(_REMOTE_INVENTORY)
    monkeypatch.setenv("KDIVE_SYSTEMS_TOML", str(path))
    config.load()


def _declare_no_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KDIVE_SYSTEMS_TOML", str(tmp_path / "absent.toml"))


def _provisioning_profile() -> ProvisioningProfile:
    return ProvisioningProfile.parse(
        {
            "schema_version": 1,
            "arch": "x86_64",
            "vcpu": 1,
            "memory_mb": 1024,
            "disk_gb": 10,
            "boot_method": "direct-kernel",
            "kernel_source_ref": "git+https://git.kernel.org/pub/scm/linux.git#v6.9",
            "provider": {
                "local-libvirt": {
                    "rootfs": {"kind": "local", "path": "/var/lib/kdive/rootfs/x.qcow2"},
                }
            },
        }
    )


class _ProvisionProvider:
    def provision(
        self,
        system_id: UUID,
        profile: object,
        *,
        overlay_customizers: tuple[object, ...] = (),
        bootstrap_pubkey: str | None = None,
        job_id: UUID | None = None,
    ) -> str:
        del overlay_customizers, bootstrap_pubkey, job_id
        return f"domain-{system_id}"

    def teardown(self, domain_name: str) -> None:
        self.torn_down = domain_name

    def read_resolved_cpu(self, system_id: UUID) -> None:
        del system_id
        return None

    def reprovision(
        self,
        system_id: UUID,
        profile: object,
        *,
        overlay_customizers: tuple[object, ...] = (),
        bootstrap_pubkey: str | None = None,
        job_id: UUID | None = None,
    ) -> str:
        del overlay_customizers, bootstrap_pubkey, job_id
        return f"domain-{system_id}"


class _InstallProvider:
    def install(self, request: InstallRequest) -> None:
        self.installed = request

    def boot(self, system_id: UUID, *, accel: str | None = None) -> None:
        del accel
        self.booted = system_id


class _ConnectorProvider:
    def open_transport(
        self, system: SystemHandle, kind: str, *, ssh_forward_port: int | None = None
    ) -> TransportHandle:
        return TransportHandle(f"{kind}://{system}")

    def close_transport(self, handle: TransportHandle) -> None:
        self.closed = handle

    def recorded_ssh_endpoint(
        self, system: SystemHandle, *, ssh_forward_port: int | None = None
    ) -> tuple[str, int] | None:
        return None


class _ControllerProvider:
    def power(self, domain_name: str, action: object) -> None:
        self.powered = (domain_name, action)

    def force_crash(self, domain_name: str) -> None:
        self.crashed = domain_name

    def diagnostic_sysrq(self, domain_name: str, trigger: str) -> None:
        self.sysrq = (domain_name, trigger)


class _RetrieveProvider:
    def capture(
        self, system_id: UUID, run_id: UUID, method: CaptureMethod, *, execution_id: UUID
    ) -> CaptureOutput:
        artifact = StoredArtifact(
            "key", "etag", Sensitivity.SENSITIVE, "vmcore", version_id="test-version"
        )
        return CaptureOutput(
            raw=artifact, redacted=artifact, vmcore_build_id="deadbeef", raw_size_bytes=0
        )

    def run_crash_postmortem(
        self,
        *,
        vmcore_ref: str,
        debuginfo_ref: str,
        debuginfo_version_id: str | None = None,
        expected_build_id: str,
        commands: list[str],
    ) -> CrashOutput:
        return CrashOutput(results={}, transcript="", truncated=False)


class _IntrospectorProvider:
    def from_vmcore(
        self,
        *,
        vmcore_ref: str,
        debuginfo_ref: str,
        debuginfo_version_id: str | None = None,
        expected_build_id: str,
    ) -> IntrospectOutput:
        return IntrospectOutput(tasks={}, modules={}, sysinfo={}, truncated=False)

    def introspect_live(
        self, *, transport_handle: str, helper: str, key_path: str
    ) -> IntrospectOutput:
        return IntrospectOutput(tasks={}, modules={}, sysinfo={}, truncated=False)

    def run_script(
        self, *, transport_handle: str, script: str, timeout_sec: float, key_path: str
    ) -> LiveScriptOutput:
        return LiveScriptOutput(output="", truncated=False)


def test_provider_runtime_returns_typed_provider_ports_directly() -> None:
    install = _InstallProvider()
    retrieve = _RetrieveProvider()
    introspect = _IntrospectorProvider()
    runtime = ProviderRuntime(
        system_handle=libvirt_system_handle,
        profile_policy=LocalLibvirtProfilePolicy(),
        provisioner=_ProvisionProvider(),
        installer=install,
        booter=install,
        connector=_ConnectorProvider(),
        controller=_ControllerProvider(),
        retriever=retrieve,
        crash_postmortem=retrieve,
        vmcore_introspector=introspect,
        live_introspector=introspect,
    )

    assert runtime.installer is install
    assert runtime.booter is install


def test_default_runtime_advertises_implemented_component_sources_only() -> None:
    runtime = _runtime(ResourceKind.LOCAL_LIBVIRT)

    assert isinstance(runtime.profile_policy, LocalLibvirtProfilePolicy)
    assert runtime.support.component_sources.provider == "local-libvirt"
    # "Implemented" is now the literal claim: ROOTFS is the only kind a caller can supply and the
    # only kind `reject_unsupported_component_source` is reached for (ADR-0563, #1942).
    assert runtime.support.component_sources.accepted_component_sources == {
        "rootfs": frozenset({"catalog", "local"}),
    }


def test_default_runtime_exposes_rootfs_build_plane() -> None:
    runtime = _runtime(ResourceKind.LOCAL_LIBVIRT)

    assert runtime.rootfs is not None
    assert isinstance(runtime.rootfs.build_plane, LocalLibvirtRootfsBuildPlane)


def test_default_runtime_wires_the_fault_injection_inspector() -> None:
    runtime = _runtime(ResourceKind.LOCAL_LIBVIRT)

    assert isinstance(runtime.fault_injection, LocalLibvirtFaultInjection)


def test_provider_runtime_discovery_hook_is_optional() -> None:
    install = _InstallProvider()
    retrieve = _RetrieveProvider()
    introspect = _IntrospectorProvider()
    calls: list[AsyncConnectionPool] = []

    async def _register(pool: AsyncConnectionPool) -> None:
        calls.append(pool)

    runtime = ProviderRuntime(
        system_handle=libvirt_system_handle,
        profile_policy=LocalLibvirtProfilePolicy(),
        provisioner=_ProvisionProvider(),
        installer=install,
        booter=install,
        connector=_ConnectorProvider(),
        controller=_ControllerProvider(),
        retriever=retrieve,
        crash_postmortem=retrieve,
        vmcore_introspector=introspect,
        live_introspector=introspect,
        discovery_registrar=_register,
    )
    pool = cast(AsyncConnectionPool, object())

    asyncio.run(runtime.register_discovery(pool))

    assert calls == [pool]


def test_provider_runtime_discovery_hook_noops_when_absent() -> None:
    install = _InstallProvider()
    retrieve = _RetrieveProvider()
    introspect = _IntrospectorProvider()
    runtime = ProviderRuntime(
        system_handle=libvirt_system_handle,
        profile_policy=LocalLibvirtProfilePolicy(),
        provisioner=_ProvisionProvider(),
        installer=install,
        booter=install,
        connector=_ConnectorProvider(),
        controller=_ControllerProvider(),
        retriever=retrieve,
        crash_postmortem=retrieve,
        vmcore_introspector=introspect,
        live_introspector=introspect,
    )

    asyncio.run(runtime.register_discovery(cast(AsyncConnectionPool, object())))


def test_default_resolver_registers_only_local_libvirt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KDIVE_FAULT_INJECT", raising=False)  # default = opt-in OFF
    _declare_no_remote(tmp_path, monkeypatch)
    resolver = composition.ProviderComposition().build_provider_resolver()
    assert resolver.registered_kinds() == frozenset({ResourceKind.LOCAL_LIBVIRT})
    local = resolver.resolve(ResourceKind.LOCAL_LIBVIRT)
    assert local.support.component_sources.provider == "local-libvirt"


def test_enabling_fault_inject_registers_both_kinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kdive.domain.catalog.resources import ResourceKind

    _declare_no_remote(tmp_path, monkeypatch)
    resolver = composition.ProviderComposition().build_provider_resolver(enable_fault_inject=True)

    assert resolver.registered_kinds() == frozenset(
        {ResourceKind.LOCAL_LIBVIRT, ResourceKind.FAULT_INJECT}
    )


def test_fault_inject_runtime_advertises_its_provider_identity() -> None:
    runtime = _runtime(ResourceKind.FAULT_INJECT)

    assert isinstance(runtime.profile_policy, FaultInjectProfilePolicy)
    assert runtime.support.component_sources.provider == "fault-inject"
    registrar = runtime.discovery_registrar
    assert registrar is None


def test_fault_inject_runtime_provision_is_visible_to_a_reaper_on_the_same_inventory() -> None:
    import asyncio
    from uuid import UUID

    from kdive.providers.fault_inject.inventory import FaultInjectInventory

    inventory = FaultInjectInventory()
    owner = composition.ProviderComposition(fault_inject_inventory=inventory)
    runtime = owner.build_provider_resolver(
        enable_local_libvirt=False,
        enable_remote_libvirt=False,
        enable_fault_inject=True,
        enable_byo_host=False,
    ).resolve(ResourceKind.FAULT_INJECT)
    system_id = UUID("33333333-3333-3333-3333-333333333333")

    domain = runtime.provisioner.provision(system_id, _provisioning_profile())

    # The shared-inventory seam: a domain the runtime provisions is reapable through a
    # FaultInjectReaper built over the same inventory (the reconciler leaked-domain seam).
    reaper = owner.build_reconciler_reaper(
        enable_local_libvirt=False, enable_remote_libvirt=False, enable_fault_inject=True
    )
    owned = asyncio.run(reaper.list_owned())
    assert [d.name for d in owned] == [domain]


@dataclass(frozen=True)
class _FakeOwnedDomain:
    """An OwnedDomain stand-in (structural: ``name`` + ``system_id``)."""

    name: str
    system_id: UUID | None = None


class _FakeLibvirtReaper:
    """A hermetic stand-in for the libvirt-backed reaper (no live connection in tests)."""

    def __init__(self, *owned: OwnedDomain) -> None:
        self._owned: list[OwnedDomain] = list(owned)
        self.destroyed: list[str] = []

    async def list_owned(self) -> list[OwnedDomain]:
        return list(self._owned)

    async def destroy(self, name: str) -> None:
        self.destroyed.append(name)


def test_reconciler_reaper_is_libvirt_backed_without_fault_inject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #372: a stock deployment's reaper is the libvirt-backed reaper (not NullReaper), so a
    # name-orphaned domain reaches repair_leaked_domains. (Previously asserted NullReaper —
    # that encoded the inert-predicate bug.)
    import asyncio

    monkeypatch.delenv("KDIVE_FAULT_INJECT", raising=False)
    owner = composition.ProviderComposition()

    sentinel = _FakeOwnedDomain(name="kdive-sentinel")
    reaper = owner.build_reconciler_reaper(libvirt_reaper=_FakeLibvirtReaper(sentinel))

    # No fault-inject → the single libvirt reaper is returned directly (not composed/Null).
    assert asyncio.run(reaper.list_owned()) == [sentinel]


def test_configured_fault_inject_runtime_is_visible_to_reconciler_reaper() -> None:
    import asyncio
    from uuid import UUID

    from kdive.domain.catalog.resources import ResourceKind

    owner = composition.ProviderComposition()
    resolver = owner.build_provider_resolver(enable_fault_inject=True)
    # Inject a hermetic libvirt reaper so the composite never opens a live qemu:/// connection.
    fake_libvirt = _FakeLibvirtReaper()
    reaper = owner.build_reconciler_reaper(enable_fault_inject=True, libvirt_reaper=fake_libvirt)
    system_id = UUID("44444444-4444-4444-4444-444444444444")

    domain = resolver.resolve(ResourceKind.FAULT_INJECT).provisioner.provision(
        system_id, _provisioning_profile()
    )

    # The composite unions the (empty) libvirt reaper rows with the fault-inject rows, so the
    # fault-inject domain is still visible and reapable by its owning child reaper.
    owned = asyncio.run(reaper.list_owned())
    assert domain in [item.name for item in owned]
    asyncio.run(reaper.destroy(domain))
    owned_after = asyncio.run(reaper.list_owned())
    assert domain not in [item.name for item in owned_after]
    assert fake_libvirt.destroyed == []


def test_composite_reaper_destroy_fans_out_for_unlisted_name() -> None:
    """An unlisted name is fanned out to every child, not silently dropped (#840).

    The reconciler's leaked-probe sweep calls destroy(name) without a preceding list_owned for
    that name, and kdive-egress-probe-* names never match the kdive-<uuid> discovery convention —
    so routing only via the list_owned side effect would no-op and leak the libvirt domain.
    """
    child_a = _FakeLibvirtReaper()
    child_b = _FakeLibvirtReaper()
    reaper = composition._CompositeReaper((child_a, child_b))

    asyncio.run(reaper.destroy("kdive-egress-probe-xyz"))  # never returned by list_owned()

    assert child_a.destroyed == ["kdive-egress-probe-xyz"]
    assert child_b.destroyed == ["kdive-egress-probe-xyz"]


class _RaisingReaper:
    """A child reaper whose list_owned/destroy both raise (an unreachable-host stand-in)."""

    def __init__(self) -> None:
        self.destroy_attempts: list[str] = []

    async def list_owned(self) -> list[OwnedDomain]:
        raise RuntimeError("remote host unreachable")

    async def destroy(self, name: str) -> None:
        self.destroy_attempts.append(name)
        raise RuntimeError("remote host unreachable")


def test_composite_list_owned_isolates_a_failing_child() -> None:
    """#1429: one child raising (an unreachable remote host) must not strand the others.

    A remote-only deployment now composes a second reaper, so a persistently unreachable remote
    host must not abort the whole sweep — local's leaked domains are still listed.
    """
    local = _FakeLibvirtReaper(_FakeOwnedDomain(name="kdive-local"))
    remote = _RaisingReaper()
    reaper = composition._CompositeReaper((remote, local))

    owned = asyncio.run(reaper.list_owned())

    assert [d.name for d in owned] == ["kdive-local"]


def test_composite_destroy_fan_out_attempts_every_child_then_surfaces() -> None:
    """A raising child in the destroy fan-out must not mask another child's destroy (#1429).

    The reconciler's egress-probe sweep fans destroy out to every child; a raising remote child
    must still let the local child destroy its probe guest, and the fault must surface (be
    re-raised), never be silently absorbed.
    """
    remote = _RaisingReaper()  # listed first, raises
    local = _FakeLibvirtReaper()
    reaper = composition._CompositeReaper((remote, local))

    with pytest.raises(RuntimeError, match="unreachable"):
        asyncio.run(reaper.destroy("kdive-egress-probe-xyz"))

    # The local child's destroy was still attempted despite the remote child raising first.
    assert local.destroyed == ["kdive-egress-probe-xyz"]
    assert remote.destroy_attempts == ["kdive-egress-probe-xyz"]


def test_composite_destroy_routes_to_the_recorded_owner_only() -> None:
    # After list_owned records the owner, destroy routes to that child alone (no fan-out), so a
    # failing sibling never sees an owned domain's destroy.
    local = _FakeLibvirtReaper(_FakeOwnedDomain(name="kdive-local"))
    remote = _RaisingReaper()
    reaper = composition._CompositeReaper((remote, local))

    asyncio.run(reaper.list_owned())
    asyncio.run(reaper.destroy("kdive-local"))

    assert local.destroyed == ["kdive-local"]
    assert remote.destroy_attempts == []


def test_remote_only_deployment_composes_the_remote_reaper() -> None:
    """#1429: a remote-only deployment reaps its own domains instead of getting a NullReaper.

    With local libvirt disabled and remote enabled, the reconciler reaper is the remote-libvirt
    fleet reaper (buildable without a live connection, ADR-0076) — not :class:`NullReaper`.
    """
    from kdive.providers.remote_libvirt.reaping.domains import RemoteLibvirtInfraReaper

    comp = composition.ProviderComposition()
    reaper = comp.build_reconciler_reaper(enable_local_libvirt=False, enable_remote_libvirt=True)

    assert isinstance(reaper, RemoteLibvirtInfraReaper)


def test_local_and_remote_compose_a_fault_isolating_composite() -> None:
    # Both providers enabled → a _CompositeReaper (so a down remote host cannot strand local).
    comp = composition.ProviderComposition()
    reaper = comp.build_reconciler_reaper(
        enable_local_libvirt=True,
        enable_remote_libvirt=True,
        libvirt_reaper=_FakeLibvirtReaper(),
    )

    assert isinstance(reaper, composition._CompositeReaper)


def test_reconciler_reaper_is_null_when_local_libvirt_disabled() -> None:
    # A deployment with no local libvirt (e.g. k8s, remote-libvirt only) opts the local reaper
    # out so repair_leaked_domains never tries to open a non-existent qemu:///system socket.
    import asyncio

    from kdive.providers.infra.reaping import NullReaper

    comp = composition.ProviderComposition()
    reaper = comp.build_reconciler_reaper(
        enable_local_libvirt=False,
        libvirt_reaper=_FakeLibvirtReaper(_FakeOwnedDomain(name="kdive-should-not-appear")),
    )

    assert isinstance(reaper, NullReaper)
    assert asyncio.run(reaper.list_owned()) == []


def test_reconciler_reaper_is_fault_inject_only_when_local_disabled() -> None:
    # Local disabled but fault-inject enabled: the reaper is the fault-inject one alone — the
    # injected libvirt sentinel must not surface (no composite with the opted-out local reaper).
    import asyncio

    comp = composition.ProviderComposition()
    reaper = comp.build_reconciler_reaper(
        enable_local_libvirt=False,
        enable_fault_inject=True,
        libvirt_reaper=_FakeLibvirtReaper(_FakeOwnedDomain(name="kdive-should-not-appear")),
    )

    owned = [item.name for item in asyncio.run(reaper.list_owned())]
    assert "kdive-should-not-appear" not in owned


def test_local_libvirt_enabled_by_default_and_opt_out_via_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kdive.providers.assembly.composition import _local_libvirt_enabled

    monkeypatch.delenv("KDIVE_LOCAL_LIBVIRT_ENABLED", raising=False)
    config.reset()
    assert _local_libvirt_enabled(None) is True

    monkeypatch.setenv("KDIVE_LOCAL_LIBVIRT_ENABLED", "false")
    config.reset()
    assert _local_libvirt_enabled(None) is False

    # An explicit flag wins over the environment.
    assert _local_libvirt_enabled(True) is True


@pytest.mark.parametrize("truthy", ["1", "true", "TRUE", "yes", "YES", " yes "])
def test_fault_inject_env_truthy_tokens_enable(
    monkeypatch: pytest.MonkeyPatch, truthy: str
) -> None:
    # The env gate accepts 1/true/yes case-insensitively (whitespace stripped); each must
    # turn the default-off fault-inject opt-in on.
    from kdive.providers.assembly.composition import _fault_inject_enabled

    monkeypatch.setenv("KDIVE_FAULT_INJECT", truthy)
    config.reset()
    assert _fault_inject_enabled(None) is True


@pytest.mark.parametrize("falsy", ["0", "false", "no", "off", "anything"])
def test_fault_inject_env_non_truthy_tokens_stay_disabled(
    monkeypatch: pytest.MonkeyPatch, falsy: str
) -> None:
    from kdive.providers.assembly.composition import _fault_inject_enabled

    monkeypatch.setenv("KDIVE_FAULT_INJECT", falsy)
    config.reset()
    assert _fault_inject_enabled(None) is False


@pytest.mark.parametrize("falsy", ["0", "false", "FALSE", "no", "NO", " no "])
def test_local_libvirt_env_falsy_tokens_disable(
    monkeypatch: pytest.MonkeyPatch, falsy: str
) -> None:
    # local-libvirt is on by default; only the 0/false/no tokens (case-insensitive,
    # whitespace stripped) turn it off.
    from kdive.providers.assembly.composition import _local_libvirt_enabled

    monkeypatch.setenv("KDIVE_LOCAL_LIBVIRT_ENABLED", falsy)
    config.reset()
    assert _local_libvirt_enabled(None) is False


@pytest.mark.parametrize("truthy", ["1", "true", "yes", "on", "anything"])
def test_local_libvirt_env_other_tokens_stay_enabled(
    monkeypatch: pytest.MonkeyPatch, truthy: str
) -> None:
    from kdive.providers.assembly.composition import _local_libvirt_enabled

    monkeypatch.setenv("KDIVE_LOCAL_LIBVIRT_ENABLED", truthy)
    config.reset()
    assert _local_libvirt_enabled(None) is True


def test_resolver_excludes_local_libvirt_when_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ADR-0131: disabling local-libvirt must drop its runtime from the resolver entirely, so
    # the reconciler's register_all_discovery never composes the local discovery registrar
    # (which would connect to a non-existent qemu:///system socket).
    _declare_remote(tmp_path, monkeypatch)
    resolver = composition.ProviderComposition().build_provider_resolver(enable_local_libvirt=False)

    assert ResourceKind.LOCAL_LIBVIRT not in resolver.registered_kinds()
    assert ResourceKind.REMOTE_LIBVIRT in resolver.registered_kinds()


def test_resolver_excludes_local_libvirt_via_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KDIVE_LOCAL_LIBVIRT_ENABLED", "false")
    _declare_remote(tmp_path, monkeypatch)

    resolver = composition.ProviderComposition().build_provider_resolver()

    assert ResourceKind.LOCAL_LIBVIRT not in resolver.registered_kinds()


def test_disabled_local_libvirt_does_not_compose_local_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The local-libvirt discovery registration (creates=True) builds a LocalLibvirtDiscovery,
    # which opens the libvirt socket. With local disabled its runtime is not composed, so
    # register_all_discovery must never construct that target. (Remote registration is absent,
    # so it cannot be the failing sibling — see test_resolver.py for the
    # raise-isolation property over synthetic creates=True runtimes.)
    constructed: list[str] = []
    monkeypatch.setattr(
        "kdive.providers.local_libvirt.composition._discovery_target",
        lambda: constructed.append("local") or _unreachable_target(),
    )
    _declare_remote(tmp_path, monkeypatch)
    resolver = composition.ProviderComposition().build_provider_resolver(enable_local_libvirt=False)

    asyncio.run(resolver.register_all_discovery(cast(AsyncConnectionPool, object())))

    assert constructed == []


def _unreachable_target() -> object:
    raise AssertionError("local discovery target must not be constructed when local disabled")


def test_transport_resetter_is_null_without_remote() -> None:
    from kdive.providers.core.transport_reset import NullResetter

    comp = composition.ProviderComposition()
    resetter = comp.build_reconciler_transport_resetter(enable_remote_libvirt=False)
    assert isinstance(resetter, NullResetter)


def test_transport_resetter_is_remote_when_enabled() -> None:
    from kdive.providers.remote_libvirt.connection.transport_reset import (
        RemoteLibvirtTransportResetter,
    )

    comp = composition.ProviderComposition()
    resetter = comp.build_reconciler_transport_resetter(enable_remote_libvirt=True)
    assert isinstance(resetter, RemoteLibvirtTransportResetter)


def test_dump_volume_reaper_is_null_without_remote() -> None:
    from kdive.providers.infra.reaping import NullDumpVolumeReaper

    comp = composition.ProviderComposition()
    reaper = comp.build_reconciler_dump_volume_reaper(enable_remote_libvirt=False)
    assert isinstance(reaper, NullDumpVolumeReaper)


def test_dump_volume_reaper_is_remote_when_enabled() -> None:
    from kdive.providers.remote_libvirt.reaping.dump_volume import RemoteLibvirtDumpVolumeReaper

    comp = composition.ProviderComposition()
    reaper = comp.build_reconciler_dump_volume_reaper(enable_remote_libvirt=True)
    assert isinstance(reaper, RemoteLibvirtDumpVolumeReaper)


def test_module_volume_reaper_is_null_without_remote() -> None:
    from kdive.providers.infra.reaping import NullModuleVolumeReaper

    reaper = composition.ProviderComposition().build_worker_module_volume_reaper(
        enable_remote_libvirt=False
    )
    assert isinstance(reaper, NullModuleVolumeReaper)


def test_module_volume_reaper_is_remote_when_enabled() -> None:
    from kdive.providers.remote_libvirt.reaping.module_volumes import (
        RemoteLibvirtModuleVolumeReaper,
    )

    reaper = composition.ProviderComposition().build_worker_module_volume_reaper(
        enable_remote_libvirt=True
    )
    assert isinstance(reaper, RemoteLibvirtModuleVolumeReaper)


def test_console_hosting_is_none_without_remote() -> None:
    import asyncio

    comp = composition.ProviderComposition()

    assert asyncio.run(comp.build_reconciler_console_hosting(enable_remote_libvirt=False)) is None


def test_console_hosting_delegates_to_remote_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    expected_hosting = object()
    expected_registry = SecretRegistry()
    seen: dict[str, object] = {}

    async def _build_console_hosting(
        *,
        secret_registry: SecretRegistry,
        store: object,
        running_systems_factory: object,
        console_telemetry: object | None = None,
    ) -> object:
        seen["secret_registry"] = secret_registry
        seen["store"] = store
        seen["running_systems_factory"] = running_systems_factory
        seen["console_telemetry"] = console_telemetry
        return expected_hosting

    monkeypatch.setattr(
        composition.remote_composition, "build_console_hosting", _build_console_hosting
    )

    comp = composition.ProviderComposition(secret_registry=expected_registry)
    expected_telemetry = cast(ConsoleTelemetry, object())

    assert (
        asyncio.run(
            comp.build_reconciler_console_hosting(
                enable_remote_libvirt=True, console_telemetry=expected_telemetry
            )
        )
        is expected_hosting
    )
    assert seen["secret_registry"] is expected_registry
    assert seen["running_systems_factory"] is composition.DbRunningRemoteSystems
    # The caller's telemetry is threaded all the way through the factory, not dropped/Noned.
    assert seen["console_telemetry"] is expected_telemetry


def test_fault_inject_opt_in_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from kdive.domain.catalog.resources import ResourceKind

    monkeypatch.setenv("KDIVE_FAULT_INJECT", "1")

    resolver = composition.ProviderComposition().build_provider_resolver()

    assert ResourceKind.FAULT_INJECT in resolver.registered_kinds()


def test_fault_inject_runtime_without_engine_uses_bare_happy_path_ports() -> None:
    from kdive.providers.fault_inject.lifecycle.install import FaultInjectInstall
    from kdive.providers.fault_inject.lifecycle.provisioning import FaultInjectProvisioning

    runtime = composition.fault_inject_composition.build_runtime(
        invocation=ProviderInvocation.synchronous()
    )

    # No engine -> the happy-path ports are used unchanged (no faulting wrapper).
    assert isinstance(runtime.provisioner, FaultInjectProvisioning)
    assert isinstance(runtime.installer, FaultInjectInstall)
    assert isinstance(runtime.booter, FaultInjectInstall)


def test_fault_inject_runtime_with_engine_wraps_ports_in_faulting_decorators() -> None:
    from kdive.providers.fault_inject.faulting.engine import FaultEngine
    from kdive.providers.fault_inject.lifecycle.faulted import FaultedInstall, FaultedProvisioning

    engine = FaultEngine(seed=7, fault_rate={"provision": 1.0}, max_latency_s={})
    runtime = composition.fault_inject_composition.build_runtime(
        engine=engine, invocation=ProviderInvocation.synchronous()
    )

    assert isinstance(runtime.provisioner, FaultedProvisioning)
    assert isinstance(runtime.installer, FaultedInstall)
    assert isinstance(runtime.booter, FaultedInstall)


def test_remote_libvirt_registers_via_inventory_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _declare_remote(tmp_path, monkeypatch)

    resolver = composition.ProviderComposition().build_provider_resolver()

    assert ResourceKind.REMOTE_LIBVIRT in resolver.registered_kinds()


def test_remote_libvirt_explicit_flag_wins_over_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _declare_remote(tmp_path, monkeypatch)

    resolver = composition.ProviderComposition().build_provider_resolver(
        enable_remote_libvirt=False
    )

    assert ResourceKind.REMOTE_LIBVIRT not in resolver.registered_kinds()


def test_remote_libvirt_absent_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _declare_no_remote(tmp_path, monkeypatch)

    resolver = composition.ProviderComposition().build_provider_resolver()

    assert ResourceKind.REMOTE_LIBVIRT not in resolver.registered_kinds()


def test_remote_runtime_buildable_without_operator_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("KDIVE_REMOTE_LIBVIRT_URI", raising=False)

    # Construction stays independent of operator connection config (ADR-0076).
    runtime = composition.remote_composition.build_runtime(secret_registry=SecretRegistry())

    assert isinstance(runtime.profile_policy, RemoteLibvirtProfilePolicy)
    registrar = runtime.discovery_registrar
    assert registrar is None


def test_remote_provider_runtime_has_no_discovery_registrar() -> None:
    runtime = composition.remote_composition.build_runtime(secret_registry=SecretRegistry())
    registrar = runtime.discovery_registrar
    assert registrar is None


def test_descriptor_without_registration_builds_its_runtime_once() -> None:
    runtime = composition.fault_inject_composition.build_runtime(
        invocation=ProviderInvocation.synchronous()
    )
    calls = 0

    def build() -> ProviderRuntime:
        nonlocal calls
        calls += 1
        return runtime

    descriptor = composition._RuntimeDescriptor(
        kind=ResourceKind.FAULT_INJECT, enabled=lambda: True, runtime_factory=build
    )
    built = descriptor.build_runtime()
    assert calls == 1
    assert built.discovery_registrar is None
    assert built.provisioner is runtime.provisioner


@pytest.mark.parametrize("kind", [ResourceKind.FAULT_INJECT, ResourceKind.REMOTE_LIBVIRT])
def test_inventory_owned_provider_builders_have_no_registrar(kind: ResourceKind) -> None:
    runtime = (
        composition.fault_inject_composition.build_runtime(
            invocation=ProviderInvocation.synchronous()
        )
        if kind is ResourceKind.FAULT_INJECT
        else composition.remote_composition.build_runtime(secret_registry=SecretRegistry())
    )
    registrar = runtime.discovery_registrar
    assert registrar is None


@pytest.mark.parametrize(
    "kind", [ResourceKind.BYO_HOST, ResourceKind.FAULT_INJECT, ResourceKind.REMOTE_LIBVIRT]
)
def test_inventory_owned_resolver_never_registers_discovery(
    kind: ResourceKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []

    async def register(*args: object, **kwargs: object) -> None:
        calls.append(args)
        raise AssertionError("inventory-owned provider attempted discovery registration")

    monkeypatch.setattr(composition, "register_or_refresh_discovered_resource", register)
    resolver = composition.ProviderComposition().build_provider_resolver(
        enable_local_libvirt=False,
        enable_remote_libvirt=kind is ResourceKind.REMOTE_LIBVIRT,
        enable_fault_inject=kind is ResourceKind.FAULT_INJECT,
        enable_byo_host=kind is ResourceKind.BYO_HOST,
    )
    assert resolver.registered_kinds() == frozenset({kind})
    registrar = resolver.resolve(kind).discovery_registrar
    assert registrar is None
    asyncio.run(resolver.register_all_discovery(cast(AsyncConnectionPool, object())))
    assert calls == []


def test_local_resolver_discovery_registers_one_stable_row(
    migrated_url: str,  # noqa: F811 -- pytest resolves the re-exported fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Discovery:
        def list_resources(self) -> list[ResourceRecord]:
            return [
                ResourceRecord(
                    resource_id="qemu:///system",
                    kind=ResourceKind.LOCAL_LIBVIRT,
                    capabilities={
                        "arch": "x86_64",
                        "vcpus": 8,
                        "memory_mb": 16384,
                        CONCURRENT_ALLOCATION_CAP_KEY: 2,
                    },
                    status=ResourceStatus.AVAILABLE,
                )
            ]

    monkeypatch.setattr(
        composition.local_composition,
        "_discovery_target",
        lambda: DiscoveryRegistrationTarget(discovery=Discovery(), resource_id="qemu:///system"),
    )
    resolver = composition.ProviderComposition().build_provider_resolver(
        enable_local_libvirt=True,
        enable_remote_libvirt=False,
        enable_fault_inject=False,
        enable_byo_host=False,
    )
    assert resolver.resolve(ResourceKind.LOCAL_LIBVIRT).discovery_registrar is not None

    async def run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await resolver.register_all_discovery(pool)
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    "SELECT id,kind,host_uri FROM resources WHERE kind='local-libvirt'"
                )
                before = await cur.fetchall()
            assert len(before) == 1
            assert before[0][1:] == ("local-libvirt", "qemu:///system")
            await resolver.register_all_discovery(pool)
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    "SELECT id,kind,host_uri FROM resources WHERE kind='local-libvirt'"
                )
                assert await cur.fetchall() == before

    asyncio.run(run())


def test_creates_false_registrar_never_resolves_target_or_writes() -> None:
    # The creates=False early return in _discovery_registrar must fire before the discovery
    # target is resolved, so explicit bind-only metadata never reaches
    # register_or_refresh_discovered_resource (preserving the no-remote-connect safety, ADR-0384).
    resolved = False

    def _target_factory() -> DiscoveryRegistrationTarget:
        nonlocal resolved
        resolved = True
        raise AssertionError("creates=False must not resolve the discovery target")

    registration = ProviderDiscoveryRegistration(
        target_factory=_target_factory,
        kind=ResourceKind.FAULT_INJECT,
        pool_name="fault-inject",
        cost_class="fault",
        creates=False,
    )
    registrar = composition._discovery_registrar(registration)
    # A sentinel pool: the no-op must never touch it.
    asyncio.run(registrar(cast(AsyncConnectionPool, object())))
    assert resolved is False


def test_resolver_threads_shared_registry_into_provider_runtimes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}
    registrations: list[ProviderDiscoveryRegistration] = []
    real_local = composition.local_composition.build_runtime
    real_remote = composition.remote_composition.build_runtime
    real_fault = composition.fault_inject_composition.build_runtime
    real_with = composition._with_discovery_registration
    expected_registry = SecretRegistry()
    expected_store = ObjectStore(object(), "bucket")

    def authority_factory(_binding: RemoteAuthorityBinding) -> AuthorityRequestSender:
        raise AssertionError("runtime construction must not contact an authority")

    def attach(
        runtime: ProviderRuntime, registration: ProviderDiscoveryRegistration
    ) -> ProviderRuntime:
        assert registration is not None
        registrations.append(registration)
        return real_with(runtime, registration)

    def local(
        *, secret_registry: SecretRegistry, store: ObjectStore, authority_sender: object
    ) -> ProviderRuntime:
        assert authority_sender is None
        seen["local_registry"] = secret_registry
        seen["local_store"] = store
        return real_local(secret_registry=secret_registry, store=store)

    def remote(
        *,
        secret_registry: SecretRegistry,
        store: ObjectStore,
        authority_sender_factory: Callable[[RemoteAuthorityBinding], AuthorityRequestSender] | None,
    ) -> ProviderRuntime:
        seen["remote_registry"] = secret_registry
        seen["remote_store"] = store
        seen["authority_factory"] = authority_sender_factory
        return real_remote(
            secret_registry=secret_registry,
            store=store,
            authority_sender_factory=authority_sender_factory,
        )

    def fault(
        *, inventory: FaultInjectInventory, store: ObjectStore, invocation: ProviderInvocation
    ) -> ProviderRuntime:
        seen["fault_store"] = store
        return real_fault(inventory=inventory, store=store, invocation=invocation)

    monkeypatch.setattr(composition, "_with_discovery_registration", attach)
    monkeypatch.setattr(composition.local_composition, "build_runtime", local)
    monkeypatch.setattr(composition.remote_composition, "build_runtime", remote)
    monkeypatch.setattr(composition.fault_inject_composition, "build_runtime", fault)
    resolver = composition.ProviderComposition(
        secret_registry=expected_registry, object_store=expected_store
    ).build_provider_resolver(
        enable_local_libvirt=True,
        enable_remote_libvirt=True,
        enable_fault_inject=True,
        enable_byo_host=False,
        authority_sender_factory=authority_factory,
    )

    assert seen["local_registry"] is expected_registry
    assert seen["remote_registry"] is expected_registry
    assert seen["local_store"] is expected_store
    assert seen["remote_store"] is expected_store
    assert seen["fault_store"] is expected_store
    assert seen["authority_factory"] is authority_factory
    assert len(registrations) == 1
    assert registrations[0].kind is ResourceKind.LOCAL_LIBVIRT
    assert resolver.resolve(ResourceKind.LOCAL_LIBVIRT).discovery_registrar is not None
    assert resolver.resolve(ResourceKind.REMOTE_LIBVIRT).discovery_registrar is None
    assert resolver.resolve(ResourceKind.FAULT_INJECT).discovery_registrar is None


def test_remote_factory_builders_thread_the_shared_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each remote-libvirt reconciler port is constructed with the composition's shared
    # secret registry (it drives credential redaction); a null registry would silently
    # disable that redaction. Patch the remote builders to capture the registry they receive.
    seen: dict[str, object] = {}

    def _capture(key: str, result: object):
        def builder(*, secret_registry: SecretRegistry) -> object:
            seen[key] = secret_registry
            return result

        return builder

    resetter_obj = object()
    dump_obj = object()
    module_obj = object()
    monkeypatch.setattr(
        composition.remote_composition,
        "build_transport_resetter",
        _capture("resetter", resetter_obj),
    )
    monkeypatch.setattr(
        composition.remote_composition,
        "build_dump_volume_reaper",
        _capture("dump", dump_obj),
    )

    def module_builder(
        *, secret_registry: SecretRegistry, authority_sender_factory: object
    ) -> object:
        seen["module"] = secret_registry
        seen["authority_factory"] = authority_sender_factory
        return module_obj

    monkeypatch.setattr(
        composition.remote_composition,
        "build_module_volume_reaper",
        module_builder,
    )

    expected_registry = SecretRegistry()
    comp = composition.ProviderComposition(secret_registry=expected_registry)
    authority_factory = object()

    assert comp.build_reconciler_transport_resetter(enable_remote_libvirt=True) is resetter_obj
    assert comp.build_reconciler_dump_volume_reaper(enable_remote_libvirt=True) is dump_obj
    assert (
        comp.build_worker_module_volume_reaper(
            enable_remote_libvirt=True,
            authority_sender_factory=cast(Any, authority_factory),
        )
        is module_obj
    )

    assert seen["resetter"] is expected_registry
    assert seen["dump"] is expected_registry
    assert seen["module"] is expected_registry
    assert seen["authority_factory"] is authority_factory


def test_remote_runtime_advertises_all_four_capture_methods() -> None:
    # M2.5 brings remote to 4/4 advertised methods: the two-phase kdump path (ADR-0084), the
    # host-side core-dump host_dump path (ADR-0094, #301), the already-wired gdbstub transport
    # (ADR-0083/0085, #302), and the reconciler-owned console collector (#303, ADR-0095).
    runtime = _runtime(ResourceKind.REMOTE_LIBVIRT)

    assert runtime.support.capture_methods == frozenset(
        {
            CaptureMethod.KDUMP,
            CaptureMethod.HOST_DUMP,
            CaptureMethod.GDBSTUB,
            CaptureMethod.CONSOLE,
        }
    )


def test_remote_runtime_advertises_its_debug_and_introspection_descriptor() -> None:
    # ADR-0208: remote reports what it already implements — both live-debug transports
    # (gdbstub + drgn-live, ADR-0083/0085) and both introspection modes (offline-vmcore +
    # live, the wired RemoteLibvirtVmcoreIntrospect / RemoteLibvirtLiveIntrospect ports).
    runtime = _runtime(ResourceKind.REMOTE_LIBVIRT)

    assert runtime.support.debug_transports == frozenset({"gdbstub", "drgn-live"})
    assert runtime.support.introspection == frozenset({"offline-vmcore", "live", "live-script"})


def test_remote_runtime_advertises_host_dump_as_a_capture_method() -> None:
    # #301: HOST_DUMP is in vmcore.fetch's VMCORE_METHODS, so advertising it admits
    # vmcore.fetch(method=host_dump) on remote through the existing tool.
    runtime = _runtime(ResourceKind.REMOTE_LIBVIRT)

    assert CaptureMethod.HOST_DUMP in runtime.support.capture_methods


def test_remote_runtime_advertises_gdbstub_as_a_capture_method() -> None:
    # AC2: GDBSTUB is counted by the advertised capability surface. gdbstub is not
    # consumed through vmcore.fetch (only HOST_DUMP/KDUMP are), so there is no selection
    # path to gate; the assertion is membership in the advertised set.
    runtime = _runtime(ResourceKind.REMOTE_LIBVIRT)

    assert CaptureMethod.GDBSTUB in runtime.support.capture_methods


def test_remote_runtime_advertises_console_as_a_capture_method() -> None:
    # #303 (ADR-0095): CONSOLE is in the advertised set so the reconciler-owned collector's
    # artifact is selectable. Like gdbstub, console is consumed off the boot/diagnostic plane,
    # not through vmcore.fetch, so the assertion is membership in the advertised set.
    runtime = _runtime(ResourceKind.REMOTE_LIBVIRT)

    assert CaptureMethod.CONSOLE in runtime.support.capture_methods


def test_remote_runtime_gdbstub_debug_path_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # AC2 no-regression: advertising GDBSTUB does not alter the existing connect/attach
    # debug path (ADR-0083/0085) — the remote attach seam and connector are unchanged.
    monkeypatch.delenv("KDIVE_REMOTE_LIBVIRT_URI", raising=False)
    from kdive.providers.remote_libvirt.debug.gdbmi import remote_attach_seam
    from kdive.providers.remote_libvirt.lifecycle.connect import RemoteLibvirtConnect

    runtime = composition.remote_composition.build_runtime(secret_registry=SecretRegistry())

    assert runtime.debug is not None
    assert runtime.debug.attach_seam is remote_attach_seam
    assert isinstance(runtime.connector, RemoteLibvirtConnect)


def test_remote_runtime_has_real_control_and_retrieve() -> None:
    runtime = composition.remote_composition.build_runtime(secret_registry=SecretRegistry())

    assert isinstance(runtime.profile_policy, RemoteLibvirtProfilePolicy)
    assert isinstance(runtime.controller, RemoteLibvirtControl)
    assert isinstance(runtime.retriever, RemoteLibvirtRetrieve)
    assert isinstance(runtime.crash_postmortem, CrashPostmortemAdapter)
    assert runtime.crash_postmortem is not runtime.retriever


def test_remote_runtime_has_real_provisioner(monkeypatch: pytest.MonkeyPatch) -> None:
    # The provisioning plane is real from this issue on; it must construct without
    # any operator config (config is read per op, ADR-0076/0080).
    monkeypatch.delenv("KDIVE_REMOTE_LIBVIRT_URI", raising=False)

    runtime = composition.remote_composition.build_runtime(secret_registry=SecretRegistry())

    assert isinstance(runtime.provisioner, RemoteLibvirtProvisioning)


def test_remote_runtime_has_no_rootfs_validator(monkeypatch: pytest.MonkeyPatch) -> None:
    # Remote owns rootfs image builds, but profile admission has no provider-specific
    # rootfs validation to add; the registrar supplies the no-op boundary behavior.
    monkeypatch.delenv("KDIVE_REMOTE_LIBVIRT_URI", raising=False)

    runtime = composition.remote_composition.build_runtime(secret_registry=SecretRegistry())

    assert runtime.rootfs is not None
    assert runtime.rootfs.validator is None


def test_remote_runtime_exposes_rootfs_build_plane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KDIVE_REMOTE_LIBVIRT_URI", raising=False)

    runtime = composition.remote_composition.build_runtime(secret_registry=SecretRegistry())

    assert runtime.rootfs is not None
    assert isinstance(runtime.rootfs.build_plane, RemoteLibvirtRootfsBuildPlane)


def test_remote_runtime_has_real_installer_and_booter(monkeypatch: pytest.MonkeyPatch) -> None:
    # The remote Install/Boot plane is real from this issue on (ADR-0082); it must construct
    # without operator config, and one object realizes both ports (as local does).
    monkeypatch.delenv("KDIVE_REMOTE_LIBVIRT_URI", raising=False)

    runtime = composition.remote_composition.build_runtime(secret_registry=SecretRegistry())

    assert isinstance(runtime.installer, RemoteLibvirtInstall)
    assert runtime.booter is runtime.installer


def test_remote_runtime_wires_connect_and_introspect_ports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The connect/debug + introspection planes are real (ADR-0083); control/retrieve are
    # real from issue #206 on (ADR-0084), asserted in test_remote_runtime_has_real_control_*.
    monkeypatch.delenv("KDIVE_REMOTE_LIBVIRT_URI", raising=False)
    from kdive.providers.remote_libvirt.debug.gdbmi import remote_attach_seam
    from kdive.providers.remote_libvirt.debug.introspect import (
        RemoteLibvirtLiveIntrospect,
        RemoteLibvirtVmcoreIntrospect,
    )
    from kdive.providers.remote_libvirt.lifecycle.connect import RemoteLibvirtConnect

    runtime = composition.remote_composition.build_runtime(secret_registry=SecretRegistry())

    assert isinstance(runtime.connector, RemoteLibvirtConnect)
    assert runtime.debug is not None
    assert runtime.debug.attach_seam is remote_attach_seam
    assert isinstance(runtime.vmcore_introspector, RemoteLibvirtVmcoreIntrospect)
    assert isinstance(runtime.live_introspector, RemoteLibvirtLiveIntrospect)


def test_remote_runtime_accepts_a_supplied_local_rootfs_and_declares_nothing_else() -> None:
    # ADR-0440 (#1433): a supplied ROOTFS base image from the worker-host `local` source kind — the
    # one declaration remote carries, because it is the one an enforcement call site reads. CONFIG
    # and PATCH (ADR-0081/0096) and KERNEL/VMLINUX (ADR-0430, #1432) were removed by ADR-0563
    # (#1942): the server-build plane that would have supplied a config or patch ref is gone
    # (`fde55d70e`), so nothing ever asked the map about them.
    runtime = _runtime(ResourceKind.REMOTE_LIBVIRT)

    accepted = runtime.support.component_sources.accepted_component_sources
    assert accepted == {ROOTFS_COMPONENT: frozenset({"local"})}
    assert runtime.support.component_sources.provider == ResourceKind.REMOTE_LIBVIRT.value


def test_production_assembly_has_no_alternate_runtime_exports() -> None:
    names = ("build_local_runtime", "build_remote_runtime", "build_fault_inject_runtime")
    assert not any(hasattr(composition, name) for name in names)
    assert set(names).isdisjoint(composition.__all__)


def _runtime(kind: ResourceKind) -> ProviderRuntime:
    owner = composition.ProviderComposition(secret_registry=SecretRegistry())
    return owner.build_provider_resolver(
        enable_local_libvirt=kind is ResourceKind.LOCAL_LIBVIRT,
        enable_remote_libvirt=kind is ResourceKind.REMOTE_LIBVIRT,
        enable_fault_inject=kind is ResourceKind.FAULT_INJECT,
        enable_byo_host=False,
    ).resolve(kind)
