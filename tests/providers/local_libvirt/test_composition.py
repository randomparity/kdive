"""Local-libvirt provider composition tests."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import inspect
import re
import subprocess
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest

import kdive
from kdive.components.references import ROOTFS_COMPONENT
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.resources import ResourceKind
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.local_libvirt import composition
from kdive.providers.local_libvirt.console import (
    LocalLibvirtConsoleReader,
    LocalLibvirtConsoleSnapshotter,
)
from kdive.providers.local_libvirt.debug.gdbmi import default_attach_seam
from kdive.providers.local_libvirt.debug.introspect import LocalLibvirtVmcoreIntrospect
from kdive.providers.local_libvirt.debug.live_introspect import LocalLibvirtLiveIntrospect
from kdive.providers.local_libvirt.discovery import LocalLibvirtDiscovery
from kdive.providers.local_libvirt.lifecycle.boot import readiness as readiness_module
from kdive.providers.local_libvirt.lifecycle.boot.external_boot import (
    LocalExternalBootIO,
    LocalLibvirtExternalBoot,
    RealLocalExternalBootIO,
)
from kdive.providers.local_libvirt.lifecycle.boot.readiness import (
    LocalExternalBootReadiness,
    prepare_console_readiness_window,
)
from kdive.providers.local_libvirt.lifecycle.boot.running_kernel import LocalLibvirtRunningKernel
from kdive.providers.local_libvirt.lifecycle.boot.session import (
    CleanupPayloads,
    LocalExternalBootSessionFactory,
    OpenArtifactRoot,
    OpenGuest,
    PinOperationLease,
    PrepareConsole,
    ReadinessProbe,
    RunningObserver,
)
from kdive.providers.local_libvirt.lifecycle.boot.session_mechanisms import (
    LocalRunningObserver,
    open_libguestfs_guest,
)
from kdive.providers.local_libvirt.lifecycle.connect import LocalLibvirtConnect
from kdive.providers.local_libvirt.lifecycle.control import LocalLibvirtControl
from kdive.providers.local_libvirt.lifecycle.install import LocalLibvirtInstall
from kdive.providers.local_libvirt.lifecycle.provisioning import LocalLibvirtProvisioning
from kdive.providers.local_libvirt.profile_policy import LocalLibvirtProfilePolicy
from kdive.providers.local_libvirt.reaping import LibvirtInfraReaper
from kdive.providers.local_libvirt.retrieve.provider import LocalLibvirtRetrieve
from kdive.providers.local_libvirt.rootfs_build import LocalLibvirtRootfsBuildPlane
from kdive.providers.shared.debug_common.gdbmi.core.engine import GdbMiEngine
from kdive.security.secrets.redaction import Redactor
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.store.objectstore import ObjectStore


def test_discovery_registration_targets_local_libvirt() -> None:
    registration = composition.discovery_registration()
    target = registration.target_factory()

    assert registration.kind is ResourceKind.LOCAL_LIBVIRT
    assert registration.pool_name == "local-libvirt"
    assert registration.cost_class == "local"
    assert registration.creates is True
    assert isinstance(target.discovery, LocalLibvirtDiscovery)
    assert target.resource_id == target.discovery.host_uri


def test_build_reaper_is_local_libvirt_reaper() -> None:
    assert isinstance(composition.build_reaper(), LibvirtInfraReaper)


def test_external_boot_session_factory_builder_is_lazy_and_unadvertised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = composition.build_runtime(secret_registry=SecretRegistry())
    assert runtime.external_boot is None
    opened: list[str] = []
    monkeypatch.setattr(composition.config, "require", lambda _setting: "qemu:///session")
    monkeypatch.setattr(composition.libvirt, "open", lambda uri: opened.append(uri))
    pin_lease = cast(PinOperationLease, lambda _lease: opened.append("pin"))
    open_artifact_root = cast(OpenArtifactRoot, lambda _ownership: opened.append("artifact") or 41)
    open_guest = cast(OpenGuest, lambda: opened.append("guest"))
    prepare_console = cast(PrepareConsole, lambda _system_id: opened.append("prepare"))
    readiness = cast(ReadinessProbe, lambda _system_id, _window: opened.append("readiness"))
    observe_running = cast(
        RunningObserver, lambda _system_id, _domain: opened.append("observation")
    )
    cleanup_payloads = cast(CleanupPayloads, lambda _descriptor, _binding: opened.append("cleanup"))

    factory = composition.build_external_boot_session_factory(
        pin_lease=pin_lease,
        open_artifact_root=open_artifact_root,
        open_guest=open_guest,
        prepare_console=prepare_console,
        readiness=readiness,
        observe_running=observe_running,
        cleanup_payloads=cleanup_payloads,
    )

    assert isinstance(factory, LocalExternalBootSessionFactory)
    assert opened == []


def test_configuring_a_recovery_root_does_not_advertise_external_boot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #2210 configures and provisions the recovery root; #2212 alone constructs
    # RealLocalExternalBootIO and binds it. A configured root is the one input that could
    # plausibly open the composition advertisement gate (#2199), so configure a valid one
    # and require composition to stay unadvertised anyway. This fails the moment someone
    # binds external_boot off the setting, which is the reordering the criterion exists to
    # catch.
    root = tmp_path / "external-boot-recovery" / "1"
    root.parent.mkdir()
    # mkdir() + chmod(), never mkdir(mode=...): the mode argument is masked by the umask.
    root.parent.chmod(0o711)
    root.mkdir()
    root.chmod(0o700)
    monkeypatch.setenv("KDIVE_LIBVIRT_RECOVERY_ROOT", str(root))
    composition.config.reset()
    # Force the OTHER half of ADR-0584's precondition open. build_external_boot returns None
    # when `io is None` OR the authority is unconfigured, and the authority is unconfigured
    # in tests — so without this the assertion below would hold for a reason that has
    # nothing to do with #2210, and would keep holding even if someone did wire the recovery
    # root into external_boot_io. Pinning the authority half True isolates the half this
    # issue owns: the primitives must still be absent.
    monkeypatch.setattr(composition, "external_boot_authority_is_configured", lambda: True)

    runtime = composition.build_runtime(secret_registry=SecretRegistry())

    # Presence before value. Without this line the assertion below would pass vacuously if
    # the attribute were ever renamed or removed, and a gate test that passes on nothing is
    # worse than no gate test: it reads as proof the gate is still closed. Both halves were
    # fault-proven: a stub binding fails the value assertion, and a renamed attribute fails
    # this one while the getattr form silently passes.
    assert hasattr(runtime, "external_boot")
    assert runtime.external_boot is None


def test_build_runtime_wires_the_running_kernel_check() -> None:
    runtime = composition.build_runtime(secret_registry=SecretRegistry())

    assert isinstance(runtime.running_kernel, LocalLibvirtRunningKernel)


def test_build_runtime_wires_local_ports_and_capabilities() -> None:
    registry = SecretRegistry()
    runtime = composition.build_runtime(secret_registry=registry)

    assert isinstance(runtime.profile_policy, LocalLibvirtProfilePolicy)
    assert isinstance(runtime.provisioner, LocalLibvirtProvisioning)
    assert isinstance(runtime.installer, LocalLibvirtInstall)
    assert isinstance(runtime.booter, LocalLibvirtInstall)
    assert isinstance(runtime.connector, LocalLibvirtConnect)
    assert isinstance(runtime.controller, LocalLibvirtControl)
    assert isinstance(runtime.retriever, LocalLibvirtRetrieve)
    assert isinstance(runtime.crash_postmortem, LocalLibvirtRetrieve)
    assert isinstance(runtime.vmcore_introspector, LocalLibvirtVmcoreIntrospect)
    assert isinstance(runtime.live_introspector, LocalLibvirtLiveIntrospect)
    assert runtime.rootfs is not None
    assert isinstance(runtime.rootfs.build_plane, LocalLibvirtRootfsBuildPlane)
    # ADR-0208/0210/0211/0218/0219/0349: local advertises the core-producing capture methods it can
    # fetch — KDUMP (overlay harvest), FADUMP (the pseries firmware-assisted variant sharing that
    # harvest; host support gated at admission), and HOST_DUMP (libvirt domain core dump, B4) — both
    # debug transports (gdbstub B1 #675, drgn-live-over-SSH #697/ADR-0218), and both introspection
    # modes: offline-vmcore (B2 #676) and live (B3 #677/ADR-0219, drgn-live SSH-exec of in-guest).
    assert runtime.support.capture_methods == frozenset(
        {CaptureMethod.KDUMP, CaptureMethod.FADUMP, CaptureMethod.HOST_DUMP}
    )
    assert runtime.support.debug_transports == frozenset({"gdbstub", "drgn-live"})
    assert runtime.support.introspection == frozenset({"offline-vmcore", "live", "live-script"})
    assert runtime.debug is not None
    assert isinstance(runtime.debug.engine, GdbMiEngine)
    # Direct-kernel boot: the platform owns the whole-disk root device (ADR-0183).
    assert runtime.platform_root_cmdline == "root=/dev/vda"
    assert runtime.support.component_sources.provider == ResourceKind.LOCAL_LIBVIRT.value
    # ROOTFS only — the one kind with a caller entry point and an enforcement call site
    # (ADR-0563, #1942). Equality, not containment: an added kind must fail here too.
    assert runtime.support.component_sources.accepted_component_sources == {
        ROOTFS_COMPONENT: frozenset({"catalog", "local"}),
    }
    assert runtime.rootfs is not None
    assert runtime.rootfs.validator is not None


def test_build_runtime_threads_store_to_the_provisioner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = cast(ObjectStore, object())
    seen: list[object] = []

    class CapturingProvisioning:
        @classmethod
        def from_env(
            cls, *, store: ObjectStore, guest_egress: bool = False
        ) -> LocalLibvirtProvisioning:
            del cls, guest_egress
            seen.append(store)
            return LocalLibvirtProvisioning(connect=cast(Any, lambda: object()))

    monkeypatch.setattr(composition, "LocalLibvirtProvisioning", CapturingProvisioning)

    composition.build_runtime(secret_registry=SecretRegistry(), store=store)

    assert seen == [store]


def test_build_runtime_threads_store_to_module_debuginfo_resolver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = cast(ObjectStore, object())
    seen: list[ObjectStore] = []

    def fake_resolver(store_arg: ObjectStore) -> object:
        seen.append(store_arg)
        return object()

    monkeypatch.setattr(composition, "real_module_debuginfo_resolver", fake_resolver)

    composition.build_runtime(secret_registry=SecretRegistry(), store=store)

    assert len(seen) == 1
    assert seen[0] is store


def test_local_runtime_sets_rebind_for_resource() -> None:
    # ADR-0313/0187: local now carries a per-Resource rebind hook so the resolver binds the
    # operator's guest_egress opt-in to the allocated Resource by name (previously identity/no-op).
    runtime = composition.build_runtime(secret_registry=SecretRegistry())
    assert runtime.binding is not None
    assert runtime.binding.rebind_for_resource is not None


def test_rebind_threads_guest_egress_into_provisioner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ADR-0313: for_resource(name) must bind the operator's resolved guest_egress to the
    # provisioner it hands back; a name with no matching [[local_libvirt]] block resolves to the
    # secure default (egress off). The resolver is monkeypatched here (the real-loader path is
    # covered in test_egress_config.py; provisioner->restrict rendering in test_provisioning.py).
    monkeypatch.setattr(
        composition,
        "local_guest_egress_for_resource",
        lambda name: name == "egress-on",
    )
    runtime = composition.build_runtime(secret_registry=SecretRegistry())

    on = cast(
        "LocalLibvirtProvisioning",
        runtime.for_resource("egress-on", invocation=ProviderInvocation.synchronous()).provisioner,
    )
    off = cast(
        "LocalLibvirtProvisioning",
        runtime.for_resource("egress-off", invocation=ProviderInvocation.synchronous()).provisioner,
    )
    assert on._guest_egress is True
    assert off._guest_egress is False
    # The host-agnostic build (no resource bound) keeps the secure default.
    base = cast("LocalLibvirtProvisioning", runtime.provisioner)
    assert base._guest_egress is False


def test_build_runtime_threads_secret_registry_into_secret_aware_ports() -> None:
    registry = SecretRegistry()
    runtime = composition.build_runtime(secret_registry=registry)

    # The single caller-supplied registry must reach every secret-aware port, not be
    # dropped (which would silently disable redaction for that port). The runtime fields
    # are typed as ports (Protocols); narrow to the concrete impls to inspect the wiring.
    retriever = cast("LocalLibvirtRetrieve", runtime.retriever)
    vmcore_introspector = cast("LocalLibvirtVmcoreIntrospect", runtime.vmcore_introspector)
    live_introspector = cast("LocalLibvirtLiveIntrospect", runtime.live_introspector)
    assert retriever._secret_registry is registry
    assert vmcore_introspector._secret_registry is registry
    assert live_introspector._secret_registry is registry


def test_build_runtime_debug_uses_default_attach_seam() -> None:
    runtime = composition.build_runtime(secret_registry=SecretRegistry())
    assert runtime.debug is not None
    assert runtime.debug.attach_seam is default_attach_seam


def test_build_runtime_redactor_factory_masks_values_from_the_registry() -> None:
    registry = SecretRegistry()
    # Seed before composing: the factory's Redactor snapshots the registry it is given,
    # so a value registered now proves the factory was wired to THIS registry.
    registry.register("local-libvirt-capability-secret", scope=object())
    runtime = composition.build_runtime(secret_registry=registry)
    assert runtime.debug is not None

    # ty resolves the name `_redactor_factory` to the module-level helper of the same
    # name, masking the instance attribute set in GdbMiEngine.__init__; it exists at runtime.
    redactor = runtime.debug.engine._redactor_factory()  # ty: ignore[unresolved-attribute]
    assert isinstance(redactor, Redactor)
    masked = redactor.redact_text("prefix local-libvirt-capability-secret suffix")
    assert "local-libvirt-capability-secret" not in masked


# --------------------------------------------------------------------------------------
# External-boot advertisement gate (ADR-0584, #2199 acceptance criterion 11)
# --------------------------------------------------------------------------------------


def _external_boot_io() -> LocalExternalBootIO:
    """A stand-in for the local primitives; the gate must never dereference it."""
    return cast(LocalExternalBootIO, object())


def test_authority_service_host_boundary_is_unconfigured_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)

    assert composition.external_boot_authority_is_configured() is False


def test_runtime_without_the_authority_boundary_leaves_external_boot_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)

    runtime = composition.build_runtime(
        secret_registry=SecretRegistry(), external_boot_io=_external_boot_io()
    )

    assert runtime.external_boot is None


def test_runtime_without_the_local_primitives_leaves_external_boot_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(composition, "external_boot_authority_is_configured", lambda: True)

    runtime = composition.build_runtime(secret_registry=SecretRegistry())

    assert runtime.external_boot is None


def test_runtime_advertises_external_boot_only_with_boundary_and_primitives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(composition, "external_boot_authority_is_configured", lambda: True)

    runtime = composition.build_runtime(
        secret_registry=SecretRegistry(), external_boot_io=_external_boot_io()
    )

    assert isinstance(runtime.external_boot, LocalLibvirtExternalBoot)


def test_build_external_boot_refuses_each_half_of_the_precondition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(composition, "external_boot_authority_is_configured", lambda: False)
    assert composition.build_external_boot(_external_boot_io()) is None

    monkeypatch.setattr(composition, "external_boot_authority_is_configured", lambda: True)
    assert composition.build_external_boot(None) is None
    assert isinstance(
        composition.build_external_boot(_external_boot_io()), LocalLibvirtExternalBoot
    )


@pytest.fixture
def seam(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Resolve the composition seam per setting, and record any host open.

    Deliberately not the blanket `lambda _setting: "qemu:///session"` the older laziness test
    uses. Copying that idiom here would construct `LocalArtifactRoot` and `LocalPayloadCleanup`
    with the *string* `"qemu:///session"` as their recovery root; the test would still pass,
    because nothing opens it, and would still type-check, because the patched callable is
    untyped -- asserting laziness while proving nothing about the value actually resolved.
    """
    recovery_root = tmp_path / "recovery"
    recovery_root.mkdir()
    recovery_root.chmod(0o700)

    def require(setting: object) -> object:
        if setting is composition.LIBVIRT_RECOVERY_ROOT:
            # A *fresh, equal* Path per call, deliberately. Returning the one object would
            # make `is` identity hold whether the builder resolved the setting once or
            # twice, so the single-resolution test could not fail -- fault injection caught
            # exactly that. A distinct object per resolution is also what the real
            # `config.require` produces, since it re-parses the setting.
            return Path(str(recovery_root))
        if setting is composition.LIBVIRT_URI:
            return "qemu:///session"
        raise AssertionError(f"unexpected setting: {setting}")

    monkeypatch.setattr(composition.config, "require", require)
    return recovery_root


def test_build_external_boot_session_mechanisms_opens_nothing(
    seam: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(composition.libvirt, "open", lambda uri: opened.append(uri))

    mechanisms = composition.build_external_boot_session_mechanisms()

    assert isinstance(mechanisms, composition.LocalExternalBootMechanisms)
    assert isinstance(mechanisms.factory, LocalExternalBootSessionFactory)
    assert mechanisms.recovery_root == seam
    assert opened == []
    assert sorted(seam.iterdir()) == []


def test_local_authority_builder_shares_scope_with_real_io(
    seam: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_require = composition.config.require

    def require(setting: object) -> object:
        if setting is composition.LIBVIRT_EXTERNAL_BOOT_CAPACITY_BYTES:
            return 4096
        return original_require(setting)  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr(composition.config, "require", require)
    opened: list[str] = []
    monkeypatch.setattr(composition.libvirt, "open", lambda uri: opened.append(uri))
    _patch_authority_manifest(monkeypatch, None)
    provider_socket = seam / "libvirt?socket=foreign"
    binding = composition.build_local_external_boot_authority(
        cast(ObjectStore, object()), provider_socket
    )
    io = cast(RealLocalExternalBootIO, binding.provider._io)  # noqa: SLF001

    assert opened == []
    io._session_factory._connect()  # noqa: SLF001
    assert opened == [f"qemu+unix:///session?socket={seam}/libvirt%3Fsocket%3Dforeign"]
    pin = cast(Any, io._session_factory._pin_lease)  # noqa: SLF001
    assert pin.__self__ is not None
    resolver = cast(Any, io._resolve_operation_lease)  # noqa: SLF001
    assert binding.adapter._lease_scope is resolver.__self__  # noqa: SLF001
    assert io._recovery_root == seam  # noqa: SLF001


def test_mechanisms_share_one_recovery_root(seam: Path) -> None:
    # Checked on the built object rather than described in a comment: this is the only
    # in-change control on the #2212 divergence, where cleanup's archive removal and
    # RecoveryMetadataStore must resolve the same root or cleanup silently no-ops.
    mechanisms = composition.build_external_boot_session_mechanisms()
    cleanup = mechanisms.factory._cleanup_payloads

    assert cleanup.__self__._root is mechanisms.recovery_root  # ty: ignore[unresolved-attribute]
    assert mechanisms.factory._open_artifact_root.__self__._root is mechanisms.recovery_root  # ty: ignore[unresolved-attribute]


def test_production_builder_binds_open_guest(seam: Path) -> None:
    # By identity. Without this, dropping the argument leaves the class falling back to a
    # fail-closed default and nothing goes red.
    factory = composition.build_external_boot_session_mechanisms().factory

    assert factory._open_guest is open_libguestfs_guest


def test_production_builder_binds_anchored_readiness(seam: Path) -> None:
    factory = composition.build_external_boot_session_mechanisms().factory

    assert factory._prepare_console is prepare_console_readiness_window
    assert isinstance(factory._readiness, LocalExternalBootReadiness)


def test_authority_readiness_probes_domain_exit_on_the_provider_socket(
    seam: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The authority's domains live in its session libvirtd; the system URI cannot see them.
    calls: list[list[str]] = []
    monkeypatch.setattr(readiness_module, "resolve_provider_tool", lambda tool: f"/usr/bin/{tool}")

    def domstate(args: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="shut off", stderr="")

    monkeypatch.setattr(readiness_module.subprocess, "run", domstate)
    _patch_authority_manifest(monkeypatch, None)
    factory = composition.build_external_boot_session_mechanisms(
        provider_socket=seam / "libvirt-sock"
    ).factory
    readiness = cast(LocalExternalBootReadiness, factory._readiness)

    assert readiness._domain_exit_probe("kdive-abc").exited
    assert calls[0][1:3] == ["-c", f"qemu+unix:///session?socket={seam / 'libvirt-sock'}"]


def test_production_builder_binds_running_observer(seam: Path) -> None:
    factory = composition.build_external_boot_session_mechanisms().factory

    assert isinstance(factory._observe_running, LocalRunningObserver)


def test_mechanisms_builder_does_not_advertise_external_boot(
    seam: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    composition.build_external_boot_session_mechanisms()
    # `build_runtime` resolves many settings the seam deliberately refuses, so the seam is
    # lifted before it runs. Keeping the seam strict is what makes it evidence: a blanket
    # patch would have answered every setting with the recovery root.
    monkeypatch.undo()

    assert composition.build_runtime(secret_registry=SecretRegistry()).external_boot is None


def test_configuration_comes_only_from_the_composition_seam(
    seam: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Charter criterion 8, tested by provenance rather than by signature shape.

    `inspect.signature` reports arity, never where an argument came from: it cannot tell
    "the composition seam supplied this Path" from "a protocol handler supplied it". And both
    constructors *do* take a `Path`, so a "no parameter accepts a path" assertion would have
    to fail on the very constructors it inspects.
    """
    source = Path(kdive.__file__).parent
    sites = {
        name: sorted(
            path.relative_to(source).as_posix()
            for path in source.rglob("*.py")
            if re.search(rf"\b{name}\(", path.read_text())
        )
        for name in ("LocalArtifactRoot", "LocalPayloadCleanup")
    }

    # The builder is the only construction site in src/, so there is no second path in.
    assert sites == {
        "LocalArtifactRoot": ["providers/local_libvirt/composition.py"],
        "LocalPayloadCleanup": ["providers/local_libvirt/composition.py"],
    }
    # The only optional input is the host-validated provider socket; all filesystem roots
    # still come from the registry rather than a request.
    assert tuple(
        inspect.signature(composition.build_external_boot_session_mechanisms).parameters
    ) == ("provider_socket",)
    # And the value it constructs them with is the one config.require returned.
    # Equality, not identity: the seam hands out a fresh Path per resolution (see the
    # fixture), and what this asserts is provenance -- the value came from require.
    assert composition.build_external_boot_session_mechanisms().recovery_root == seam


class _AuthorityHost:
    authority_system_manifest = Path("/authority/manifest.json")
    authority_system_local_root = Path("/authority/local")
    authority_uid = 1
    authority_gid = 2


def _patch_authority_manifest(monkeypatch: pytest.MonkeyPatch, manifest: object) -> None:
    monkeypatch.setattr(
        composition.AuthorityHostConfig,
        "from_environment",
        classmethod(lambda _cls: _AuthorityHost()),
    )
    monkeypatch.setattr(composition, "load_authority_system_manifest", lambda *_a, **_k: manifest)


def test_authority_resolvers_use_the_authority_root_for_a_local_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = composition.LocalAuthoritySystemManifestV1.model_construct()
    _patch_authority_manifest(monkeypatch, manifest)
    system_id = UUID(int=5)

    overlay_for, baseline_for = composition.authority_system_path_resolvers()

    assert overlay_for(system_id) == f"/authority/local/rootfs/systems/{system_id}.qcow2"
    assert baseline_for(system_id) == f"/authority/local/rootfs/baselines/{system_id}-baseline"


@pytest.mark.parametrize("manifest", [None, object()])
def test_authority_resolvers_keep_the_legacy_layout_without_a_local_manifest(
    monkeypatch: pytest.MonkeyPatch, manifest: object
) -> None:
    _patch_authority_manifest(monkeypatch, manifest)

    assert composition.authority_system_path_resolvers() == (
        composition.overlay_path,
        composition.baseline_dir,
    )


def test_authority_mechanisms_install_the_resolvers_in_the_session_factory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: dict[str, Any] = {}

    def overlay(_system_id: UUID) -> str:
        return "overlay"

    def baseline(_system_id: UUID) -> str:
        return "baseline"

    def fake_factory(**kwargs: Any) -> Any:
        seen.update(kwargs)
        return object()

    monkeypatch.setattr(composition, "authority_system_path_resolvers", lambda: (overlay, baseline))
    monkeypatch.setattr(composition, "build_external_boot_session_factory", fake_factory)
    monkeypatch.setattr(composition.config, "require", lambda _setting: tmp_path)

    composition.build_external_boot_session_mechanisms(provider_socket=Path("/s"))

    assert seen["overlay_path_for"] is overlay
    assert seen["baseline_dir_for"] is baseline


def test_worker_mechanisms_keep_the_legacy_resolvers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: dict[str, Any] = {}

    def fake_factory(**kwargs: Any) -> Any:
        seen.update(kwargs)
        return object()

    monkeypatch.setattr(composition, "build_external_boot_session_factory", fake_factory)
    monkeypatch.setattr(composition.config, "require", lambda _setting: tmp_path)

    composition.build_external_boot_session_mechanisms()

    assert seen["overlay_path_for"] is composition.overlay_path
    assert seen["baseline_dir_for"] is composition.baseline_dir


def test_artifact_stager_has_one_independent_owner() -> None:
    staging = importlib.import_module(
        "kdive.providers.local_libvirt.lifecycle.boot._artifact_staging"
    )
    lifecycle = importlib.import_module(
        "kdive.providers.local_libvirt.lifecycle.boot.external_boot"
    )
    store = cast(ObjectStore, object())
    stager = composition.build_external_boot_artifact_stager(store)

    assert type(stager) is staging.RealLocalExternalBootMaterializer
    assert type(stager).__module__ == staging.__name__
    assert cast(Any, stager)._object_store is store
    assert not hasattr(lifecycle, "RealLocalExternalBootMaterializer")


def test_artifact_staging_never_imports_lifecycle_orchestration() -> None:
    package = "kdive.providers.local_libvirt.lifecycle.boot"
    module = importlib.util.find_spec(package + "._artifact_staging")
    assert module is not None and module.origin is not None
    dependencies: set[str] = set()
    for node in ast.walk(ast.parse(Path(module.origin).read_text())):
        if isinstance(node, ast.Import):
            dependencies.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            name = node.module or ""
            if node.level:
                name = importlib.util.resolve_name("." * node.level + name, package)
            dependencies.add(name)
            dependencies.update(name + "." + alias.name for alias in node.names)

    assert package + ".external_boot" not in dependencies


def test_runtime_owns_console_collaborators_and_injected_dependencies() -> None:
    registry = SecretRegistry()
    store = cast(ObjectStore, object())
    runtime = composition.build_runtime(secret_registry=registry, store=store)
    assert runtime.console is not None
    assert runtime.console.reader_factory is not None
    assert isinstance(runtime.console.reader_factory(), LocalLibvirtConsoleReader)
    snapshotter = runtime.console.snapshotter
    assert isinstance(snapshotter, LocalLibvirtConsoleSnapshotter)
    assert snapshotter._secret_registry is registry
