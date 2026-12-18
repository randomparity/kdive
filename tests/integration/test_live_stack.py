"""The phase-structured local-libvirt live-stack spine driver (#100, ADR-0042 §1/§4/§5, ADR-0045).

Drives the full kdive spine — allocate → provision → open-investigation → create-run → upload-build
→ install → boot → attach → crash → capture → introspect → release → (reconciler) teardown → report
— over the **live MCP HTTP transport** via the merged harness (``mint_token`` + ``LiveStackClient``)
— each step a tool call under a specific OIDC role token, the async job kinds drained by the real
host ``worker`` + ``reconciler``. The provider-agnostic spine scaffolding (phase naming, drain /
state polling, role tokens, out-of-band DB seeding, audit / ledger / report helpers) lives in
``tests.integration.live_stack.spine`` and is shared with the remote spine; this module keeps the
local-libvirt profile factories, the spine body, the RBAC-negative wire tests, and the
local-libvirt owned-infra teardown check.

Acceptance asserted over the wire / against the stack's Postgres + MinIO: protocol (well-formed
envelopes, JWKS-validated tokens), #1 (redacted vmcore in MinIO), #2 (audit per transition +
force_crash, split by attributing principal — driver vs ``system:reconciler``), #3 (redaction does
not leak through the wire), #5 (``torn_down`` + ``Discovery.list_owned()`` empty), the report phase
(``accounting.report`` at ``all-projects`` scope under a ``platform_auditor`` token, windowed —
ADR-0046), and the RBAC negatives (viewer denied an operator op at the dispatch boundary, naming
the role it lacked; operator force_crash ``authorization_denied`` envelope; project-only token
denied the all-projects report — all three envelopes since ADR-0486).

The shared phase-naming contract has its own non-gated unit tests in
``tests/integration/live_stack/test_spine.py``; the spine + RBAC tests here are
``live_stack``-marked and skip without a stack.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import platform
import re
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from uuid import uuid4

import pytest

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.sizing import AllocationSizing
from kdive.domain.platform.arch_traits import arch_traits
from kdive.mcp.dev_harness import (
    LiveStackClient,
    OidcIssuer,
)
from kdive.mcp.responses import ToolResponse
from kdive.profiles.provisioning import ProvisioningProfile, reconcile_profile_sizing
from kdive.providers.local_libvirt.profile_policy import LocalLibvirtProfilePolicy
from tests.integration.live_stack.baseline_observation import BaselineObserver
from tests.integration.live_stack.conftest import (
    expected_accel,
    require_guest_arch,
    require_issuer,
    require_stack,
)
from tests.integration.live_stack.live_script_scenario import exercise_named_driver
from tests.integration.live_stack.spine import (
    LOCAL_ALLOCATION_DISK_GB,
    SpinePhaseError,
    assert_audit,
    assert_report,
    await_system_state,
    build_and_upload_kernel,
    build_profile,
    captured_vmcore_refs,
    check_spine_kernel_config,
    drain_job,
    mint_role_token,
    ok,
    phase,
    put_presigned,
    raw_vmcore_refs,
    record_provision_evidence_target,
    scalar,
    seed_metering,
    sha256_b64,
    system_torn_down,
    worker_libvirt_uri,
)
from tests.live_vm import require_native_guest_arch
from tests.live_vm.installed_local_authority_support import release_external_boot
from tests.mcp.json_data import data_mapping, data_str

_GUEST_IMAGE_ENV = "KDIVE_GUEST_IMAGE"
_KERNEL_TREE_ENV = "KDIVE_KERNEL_SRC"
_DATABASE_URL_ENV = "KDIVE_DATABASE_URL"
_PROJECT = "spine-proj"
_AGENT_SESSION = "spine-sess"
_ARTIFACT_NAME = "accounting-report.json"

# Per-family *-kdive-ready rootfs images for the SSH-reachability proof (#956, ADR-0294). Each is a
# distinct artifact; a host with only one family's image proves that family and skips the other.
_FAMILY_IMAGE_ENV = {
    "debian": "KDIVE_GUEST_IMAGE_DEBIAN",
    "rhel": "KDIVE_GUEST_IMAGE_RHEL",
    "suse-tumbleweed": "KDIVE_GUEST_IMAGE_SUSE_TUMBLEWEED",
    "suse-leap-15.6": "KDIVE_GUEST_IMAGE_SUSE_LEAP_15_6",
}
_SUSE_FAMILIES = ("suse-tumbleweed", "suse-leap-15.6")
_SUSE_KDUMP_SHUTOFF_DEADLINE_S = 90.0
# The ppc64le rootfs for the live TCG boot proof (#1144, epic #1139): a Fedora ppc64le image
# published under rootfs/local/. Distinct from the x86_64 family images — it boots under TCG
# emulation on the x86_64 host, so the preflight also gates on that emulator via require_guest_arch.
_PPC64LE_IMAGE_ENV = "KDIVE_GUEST_IMAGE_PPC64LE"
# A Fedora ppc64le guest under TCG boots far slower than a native KVM guest — the first boot
# runs the SELinux relabel and reboots, then the second boot brings up cloud-init networking and
# sshd (~several minutes wall-clock on the x86_64 host). Poll the reachability probe under a
# generous deadline rather than the fast KVM-tuned authorize_ssh_key pre-flight (#1144).
_PPC64LE_REACHABLE_DEADLINE_S = 900.0
_PPC64LE_REACHABLE_POLL_S = 20.0
# The #1146 boot proof also uploads a ppc64le kernel *bundle* and boots it via the install plane.
# KDIVE_PPC64LE_BUNDLE points at a directory holding `kernel.tar.gz` (the ADR-0343 combined tar:
# an ELF `boot/vmlinuz` + `lib/modules/<ver>/`) and `initrd.img`. Build it from the published
# ppc64le rootfs per docs/design/2026-07-13-ppc64le-boot-bundle-proof-record-1146.md; the test
# skips cleanly when it is absent.
_PPC64LE_BUNDLE_ENV = "KDIVE_PPC64LE_BUNDLE"
# The per-phase window for every ppc64le driver: these run under TCG, and on an emulated-POWER
# host under TCG *inside* TCG, where provision alone measured 2157s and the libguestfs appliance
# is emulated too (#2383, ADR-0636). Every ppc64le drain passes this rather than the spine's
# shared DRAIN_DEADLINE_S, which stays sized for the accelerated hosts the other drivers run on.
# A phase that reaches this bound is a recorded timeout, not a capture result.
_PPC64LE_PHASE_DEADLINE_S = 7200.0
# A throwaway ed25519 public key (public half only; KDIVE never needs the private key to append it).
# Fixed is fine: authorize_ssh_key dedups on the key fingerprint, so a re-run is idempotent.
_REACHABILITY_PUBKEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINEaCXYW3lMCAliMtbmJIW1X7VbPd51hhXaFT5VOBwSU "
    "kdive-956-reachability-e2e"
)

_MAX_SCRIPT_BYTES = 256 * 1024
# A real drgn script only a live kernel can answer: `drgn -k -q <file>` provides `prog` (the live
# drgn.Program). The marker makes the genuine in-guest output unmistakable in the returned envelope.
_PROOF_SCRIPT = """\
from drgn.helpers.linux.pid import for_each_task

release = prog["init_uts_ns"].name.release.string_().decode()
init_comm = prog["init_task"].comm.string_().decode()
ntasks = sum(1 for _ in for_each_task(prog))
print(f"DRGN_LIVE_PROOF release={release} init_comm={init_comm} ntasks={ntasks}")
"""
# Over the 256 KiB inbound cap: the tool rejects it as configuration_error before any guest send.
_OVERSIZE_SCRIPT = "# pad\n" + ("x" * (_MAX_SCRIPT_BYTES + 16))


# --- preflight helpers ----------------------------------------------------------------------


def _spine_preflight() -> tuple[OidcIssuer, str, str]:
    """Resolve issuer + stack URL + DB URL, or skip with the exact fix (ADR-0035 §4)."""
    image = os.environ.get(_GUEST_IMAGE_ENV)
    if not image or not Path(image).exists():
        pytest.skip(
            f"{_GUEST_IMAGE_ENV} unset or points at a missing file; build the local-libvirt "
            f"rootfs with `python -m kdive build-fs` and set {_GUEST_IMAGE_ENV} to its "
            "--dest path (see docs/operating/runbooks/image-lifecycle.md)"
        )
    tree = os.environ.get(_KERNEL_TREE_ENV)
    if not tree or not Path(tree).exists():
        pytest.skip(
            f"{_KERNEL_TREE_ENV} unset or missing; run the fetch-kernel-tree fixture script"
        )
    db_url = os.environ.get(_DATABASE_URL_ENV)
    if not db_url:
        pytest.skip(f"{_DATABASE_URL_ENV} unset; bring up the stack (see the live-stack runbook)")
    issuer = require_issuer()  # skips if the OIDC issuer is unset/unreachable
    base_url = require_stack()  # skips if KDIVE_STACK_BASE_URL is unset
    return issuer, base_url, db_url


def _wire_preflight() -> tuple[OidcIssuer, str]:
    """Resolve issuer + stack URL for the RBAC-negative wire checks (no VM, no DB).

    These tests exercise a denial that fires in the auth/RBAC layer before any provisioning or DB
    read, so they need only a reachable issuer and a running server — not the guest image / kernel
    tree the booting spine requires. Gating them behind ``_spine_preflight`` would make them skip
    forever on any host without the (currently unbuildable) VM fixtures.
    """
    issuer = require_issuer()  # skips if the OIDC issuer is unset/unreachable
    base_url = require_stack()  # skips if KDIVE_STACK_BASE_URL is unset
    return issuer, base_url


# --- per-role tokens + profiles -------------------------------------------------------------


def _token(issuer: OidcIssuer, *, role: str, platform_roles: list[str] | None = None) -> str:
    return mint_role_token(
        issuer,
        project=_PROJECT,
        agent_session=_AGENT_SESSION,
        role=role,
        platform_roles=platform_roles,
    )


def _provision_profile(arch: str, *, gdbstub: bool = False) -> dict[str, object]:
    """A provisioning profile that opts force_crash in (the gate's profile factor, ADR-0045).

    ``arch`` is the native guest arch (``require_native_guest_arch``); the kernel tree and image
    are that arch's, and ``crashkernel`` is its trait default (#2694).
    """
    profile: dict[str, object] = {
        "schema_version": 1,
        "arch": arch,
        "vcpu": 2,
        "memory_mb": 2048,
        "disk_gb": LOCAL_ALLOCATION_DISK_GB,
        "boot_method": "direct-kernel",
        "kernel_source_ref": os.environ[_KERNEL_TREE_ENV],
        "provider": {
            "local-libvirt": {
                "rootfs": {"kind": "local", "path": os.environ[_GUEST_IMAGE_ENV]},
                "crashkernel": arch_traits(arch).default_crashkernel,
                "destructive_ops": ["force_crash"],
            }
        },
    }
    if gdbstub:
        provider = cast(dict[str, dict[str, object]], profile["provider"])
        provider["local-libvirt"]["debug"] = {"gdbstub": True}
    return profile


_SPINE_PC_REGISTER = {"x86_64": "rip", "ppc64le": "pc"}


@pytest.mark.parametrize("arch, register", [("x86_64", "rip"), ("ppc64le", "pc")])
def test_spine_gdbstub_profile_and_register(
    monkeypatch: pytest.MonkeyPatch, arch: str, register: str
) -> None:
    monkeypatch.setenv(_KERNEL_TREE_ENV, "/nonexistent/kernel-src")
    monkeypatch.setenv(_GUEST_IMAGE_ENV, "/nonexistent/guest-image.qcow2")
    profile = _provision_profile(arch, gdbstub=True)
    parsed = ProvisioningProfile.parse(profile)
    assert LocalLibvirtProfilePolicy().gdbstub_provisioned(parsed) is True
    assert _SPINE_PC_REGISTER[arch] == register


def _live_script_provision_profile(arch: str) -> dict[str, object]:
    """Provision profile for the online drgn-live path: no force_crash.

    drgn-live needs no credential provisioning (ADR-0315): the loopback SSH forward renders on
    every domain (ADR-0281) and the transport authenticates with the per-System bootstrap key
    (ADR-0289). The introspect.script proof never crashes the guest, so this profile omits the
    `force_crash` destructive opt-in the crash spine needs.
    """
    return {
        "schema_version": 1,
        "arch": arch,
        "vcpu": 2,
        "memory_mb": 2048,
        "disk_gb": LOCAL_ALLOCATION_DISK_GB,
        "boot_method": "direct-kernel",
        "kernel_source_ref": os.environ[_KERNEL_TREE_ENV],
        "provider": {
            "local-libvirt": {
                "rootfs": _pinned_local_rootfs(os.environ[_GUEST_IMAGE_ENV]),
                "crashkernel": arch_traits(arch).default_crashkernel,
            }
        },
    }


def _pinned_local_rootfs(path: str) -> dict[str, str]:
    """A local rootfs pinned to its digest, which the external-boot authority requires.

    An authority install refuses a System whose root image carries no digest
    (``root_provenance_missing``); the fixed worker accepts and checks the same pin (#3135).
    """
    with open(path, "rb") as image:
        digest = hashlib.file_digest(image, "sha256").hexdigest()
    return {"kind": "local", "path": path, "sha256": f"sha256:{digest}"}


# --- non-gated unit tests (CI-runnable; pin the equality invariant, ADR-0205) ----------------


@pytest.mark.parametrize("arch", ["x86_64", "ppc64le"])
def test_provision_profile_disk_gb_equals_allocation_request(
    monkeypatch: pytest.MonkeyPatch, arch: str
) -> None:
    """The spine's provision profile disk_gb equals the allocate request's (ADR-0205, #656).

    ``reconcile_profile_sizing`` rejects a profile whose ``disk_gb`` differs from the
    allocation's resolved size, so the spine's ``_provision_profile()`` and the
    ``allocations.request`` it provisions against must declare the *same* disk. Both read one
    constant; this pins them so a future edit to either site can't silently re-introduce the
    self-conflict #656 named (provision profile ``disk_gb=20`` vs request ``disk_gb=10``).

    The passing case: reconciling the real spine profile against a snapshot built from the same
    constant succeeds and yields that disk. The conflicting case: a profile that over-asks is
    rejected as ``CONFIGURATION_ERROR``. The factory reads the kernel-tree / guest-image paths
    from the environment (real values gate the live spine); stub them so this stays CI-runnable.
    """
    monkeypatch.setenv(_KERNEL_TREE_ENV, "/nonexistent/kernel-src")
    monkeypatch.setenv(_GUEST_IMAGE_ENV, "/nonexistent/guest-image.qcow2")
    profile = _provision_profile(arch)
    assert profile["disk_gb"] == LOCAL_ALLOCATION_DISK_GB
    # The spine provisions the native guest arch with that arch's crashkernel default (#2694).
    assert profile["arch"] == arch
    section = cast(dict[str, dict[str, object]], profile["provider"])["local-libvirt"]
    assert section["crashkernel"] == arch_traits(arch).default_crashkernel

    snapshot = AllocationSizing(vcpu=2, memory_mb=2048, disk_gb=LOCAL_ALLOCATION_DISK_GB)
    reconciled = reconcile_profile_sizing(profile, snapshot)
    assert reconciled["disk_gb"] == LOCAL_ALLOCATION_DISK_GB

    over_asking = dict(profile, disk_gb=LOCAL_ALLOCATION_DISK_GB + 1)
    with pytest.raises(CategorizedError) as caught:
        reconcile_profile_sizing(over_asking, snapshot)
    assert caught.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert caught.value.details["field"] == "disk_gb"


def test_ppc64le_provision_profile_disk_gb_equals_allocation_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ppc64le reachability profile obeys the same disk-equality invariant, at arch=ppc64le.

    The live proof (#1144) is ``live_stack``-gated, so this non-gated companion keeps a CI
    assertion on the new ppc64le factory: its ``disk_gb`` equals the allocation constant (ADR-0205)
    and its ``arch`` is ``ppc64le`` (the field that routes provisioning through the pseries traits).
    """
    monkeypatch.setenv(_KERNEL_TREE_ENV, "/nonexistent/kernel-src")
    profile = _reachability_provision_profile(
        "/nonexistent/fedora-ppc64le.qcow2", arch="ppc64le", crashkernel="512M"
    )
    assert profile["arch"] == "ppc64le"
    assert profile["disk_gb"] == LOCAL_ALLOCATION_DISK_GB

    snapshot = AllocationSizing(vcpu=2, memory_mb=2048, disk_gb=LOCAL_ALLOCATION_DISK_GB)
    reconciled = reconcile_profile_sizing(profile, snapshot)
    assert reconciled["disk_gb"] == LOCAL_ALLOCATION_DISK_GB


# --- RBAC negative: the dispatch-boundary path (no real system needed) -----------------------


@pytest.mark.live_stack
def test_viewer_denied_operator_op_over_the_wire() -> None:
    """A viewer token is denied an operator op; the denial arrives as an envelope over HTTP.

    The viewer token carries the spine project (role ``viewer``), so the denial exercises the
    ``require_role`` (role) boundary, not the ``require_project`` (membership) boundary that
    ``allocations.request`` checks first. ``allocations.request`` does not catch ``RoleDenied``
    locally, so this is the one wire test that reaches ``DenialAuditMiddleware`` itself.

    Until ADR-0486 it asserted a raised ``LiveStackToolError``: the denial escaped as FastMCP's
    ``ToolError`` because the middleware never saw it. Now the boundary unwraps that wrapper and
    returns the uniform envelope, so this joins its two sibling negatives in asserting the
    envelope — and additionally pins ADR-0490's named role, which reaches a client through this
    boundary and nowhere else on this tool.
    """
    issuer, base_url = _wire_preflight()

    async def _run() -> ToolResponse:
        viewer = LiveStackClient.over_http(base_url, _token(issuer, role="viewer"))
        async with viewer:
            # The sizing triple must be COMPLETE. `allocations.request` validates its sizing
            # source before any `require_role`, so omitting `disk_gb` returns a
            # `configuration_error` envelope ("supplied neither a shape nor a full
            # {vcpus, memory_gb, disk_gb} triple") and the call never reaches the RBAC
            # boundary this test exists to exercise.
            return await scalar(
                viewer,
                "allocations.request",
                project=_PROJECT,
                **{"vcpus": 1, "memory_gb": 1, "disk_gb": 10, "resource": {"mode": "kind"}},
            )

    denied = asyncio.run(_run())
    assert denied.status == "error", "viewer was not denied the operator op"
    # Pins the CATEGORY, not merely that something failed: an incomplete request fails with
    # `configuration_error` without ever reaching `require_role`. Under the former
    # `pytest.raises(LiveStackToolError)` assertion that did not pass silently — it FAILED with
    # DID NOT RAISE, because a sizing rejection is a *returned* envelope (`is_error` false) and
    # the harness raises only on `is_error`. The test was red whenever it ran; it simply never
    # ran, since `just test` excludes the `live_stack` marker. Category-pinning is what makes
    # the difference visible when it does run.
    assert denied.error_category == "authorization_denied", "wrong denial category"
    # `allocations.request` builds no denial envelope of its own, so `contributor` can only have
    # come from the RoleDenied the dispatch boundary unwrapped (ADR-0486, ADR-0490).
    assert denied.data["missing_roles"] == ["contributor"], "the boundary lost the named role"


@pytest.mark.live_stack
def test_report_all_projects_denied_to_project_token() -> None:
    """A project-only token asking for scope='all-projects' is denied over the wire.

    Verified against the tool: the all-projects form catches the raised AuthorizationError and
    *returns* ToolResponse.failure(..., AUTHORIZATION_DENIED) — a well-formed error envelope, not a
    raised tool error. So assert the envelope shape (like crash-rbac-negative), not a raised
    LiveStackToolError (ADR-0046 §3).
    """
    issuer, base_url = _wire_preflight()

    async def _run() -> None:
        project_only = LiveStackClient.over_http(base_url, _token(issuer, role="viewer"))
        async with project_only:
            denied = await scalar(
                project_only, "accounting.report", request={"scope": "all-projects"}
            )
        assert denied.status == "error", "project-only token was not denied (#101)"
        assert denied.error_category == "authorization_denied", "wrong denial category (#101)"

    asyncio.run(_run())


# --- the full spine -------------------------------------------------------------------------


@pytest.mark.live_stack
def test_spine_over_the_wire() -> None:
    """Drive allocate → … → teardown over HTTP; assert #1/#2/#3/#5; name the failing phase."""
    issuer, base_url, db_url = _spine_preflight()
    arch = require_native_guest_arch()
    operator_token = _token(issuer, role="operator")
    admin_token = _token(issuer, role="admin")
    auditor_token = _token(issuer, role="viewer", platform_roles=["platform_auditor"])

    async def _run() -> None:
        from tests.integration.live_stack.spine import db_now  # noqa: PLC0415

        op = LiveStackClient.over_http(base_url, operator_token)
        admin = LiveStackClient.over_http(base_url, admin_token)
        system_id = allocation_id = run_id = ""
        released = False
        async with op, admin:
            # out-of-band: meter the project (admission is fail-closed, ADR-0046 §0), then capture
            # the report window start from the DB clock (shares ledger.ts's clock).
            await seed_metering(db_url, _PROJECT)
            window_start = await db_now(db_url)
            try:
                async with phase("allocate"):
                    env = ok(
                        await scalar(
                            op,
                            "allocations.request",
                            project=_PROJECT,
                            **{
                                "vcpus": 2,
                                "memory_gb": 2,
                                "disk_gb": LOCAL_ALLOCATION_DISK_GB,
                                "resource": {"mode": "kind"},
                            },
                        ),
                        "allocate",
                    )
                    allocation_id = env.object_id
                async with phase("provision"):
                    env = ok(
                        await scalar(
                            op,
                            "systems.provision",
                            allocation_id=allocation_id,
                            profile=_provision_profile(arch, gdbstub=True),
                        ),
                        "provision",
                    )
                    system_id = data_str(env, "system_id")  # in data, NOT object_id (the job id)
                    await await_system_state(op, "provision", system_id, "ready")
                async with phase("open-investigation"):
                    env = ok(
                        await scalar(
                            op,
                            "investigations.open",
                            **{"project": _PROJECT, "title": "spine"},
                        ),
                        "open-investigation",
                    )
                    investigation_id = env.object_id
                async with phase("create-run"):
                    env = ok(
                        await scalar(
                            op,
                            "runs.create",
                            investigation_id=investigation_id,
                            system_id=system_id,
                            build_profile=build_profile(arch),
                        ),
                        "create-run",
                    )
                    run_id = env.object_id
                async with phase("upload-build"):
                    # Every arch needs vmlinux: introspect.from_vmcore resolves debuginfo from it.
                    await build_and_upload_kernel(
                        op,
                        run_id=run_id,
                        arch=arch,
                        with_vmlinux=True,
                        root_fs="ext4",
                        require_kdump=True,
                    )
                for step in ("install", "boot"):
                    async with phase(step):
                        env = ok(await scalar(op, f"runs.{step}", run_id=run_id), step)
                        await drain_job(op, step, env.object_id)
                async with phase("attach"):
                    env = ok(
                        await scalar(op, "debug.start_session", run_id=run_id, transport="gdbstub"),
                        "attach",
                    )
                    session_id = env.object_id
                    ok(
                        await scalar(
                            op,
                            "debug.read_registers",
                            session_id=session_id,
                            registers=[_SPINE_PC_REGISTER[arch]],
                        ),
                        "attach",
                    )
                    ok(await scalar(op, "debug.end_session", session_id=session_id), "attach")
                async with phase("crash-rbac-negative"):
                    denied = await scalar(op, "control.force_crash", system_id=system_id)
                    if denied.status != "error" or denied.error_category != "authorization_denied":
                        raise SpinePhaseError("crash-rbac-negative", "operator was not denied")
                async with phase("crash"):
                    ok(await scalar(admin, "control.force_crash", system_id=system_id), "crash")
                    await await_system_state(admin, "crash", system_id, "crashed")
                async with phase("capture"):
                    env = ok(await scalar(op, "vmcore.fetch", run_id=run_id), "capture")
                    drained = await drain_job(op, "capture", env.object_id)
                    refs = await captured_vmcore_refs(op, "capture", drained, run_id=run_id)
                    assert refs, "capture published no vmcore reference (#1)"
                    # A raw core is `.../vmcore-{method}` (no `-redacted`); it must never surface.
                    leaked = raw_vmcore_refs(refs)
                    assert not leaked, f"raw vmcore leaked (#1) — {leaked!r}"
                async with phase("introspect"):
                    env = ok(
                        await scalar(op, "introspect.from_vmcore", run_id=run_id), "introspect"
                    )
                    report = json.dumps(data_mapping(env, "report"), sort_keys=True)
                    assert "hunter2" not in report and "password=" not in report, (
                        "secret leaked (#3)"
                    )
                async with phase("release"):
                    ok(
                        await scalar(op, "allocations.release", allocation_id=allocation_id),
                        "release",
                    )
                    released = True
                async with phase("teardown"):  # reconciler-driven (≥30s) → torn_down
                    await await_system_state(op, "teardown", system_id, "torn_down")
                async with phase("report"):  # all-projects rollup under platform_auditor
                    await assert_report(
                        base_url,
                        auditor_token,
                        db_url,
                        window_start,
                        project=_PROJECT,
                        artifact_name=_ARTIFACT_NAME,
                    )
            finally:
                # Failure-path net (#2520) — the "release" phase is the success-path assertion.
                if allocation_id and not released:
                    await scalar(op, "allocations.release", allocation_id=allocation_id)

        await assert_audit(
            db_url, project=_PROJECT, allocation_id=allocation_id, system_id=system_id
        )
        await _assert_teardown(db_url, system_id)

    asyncio.run(_run())


@pytest.mark.live_stack
def test_install_cmdline_sweep_two_boots_one_build_over_the_wire() -> None:
    """#988 acceptance: sweep two boot cmdlines, one uploaded kernel, no re-upload (ADR-0299).

    allocate → provision → upload-build (once) → install(loglevel=4) → boot →
    install(loglevel=7) → boot. Asserts each install's ``runs.get`` ``installed_cmdline``
    reflects the swept value and that the ``build`` step stays ``succeeded`` across the sweep
    (install re-stages, boot re-runs — no re-upload). Self-cleans (release).
    """
    issuer, base_url, _ = _spine_preflight()
    arch = require_native_guest_arch()
    operator_token = _token(issuer, role="operator")

    async def _run() -> None:
        op = LiveStackClient.over_http(base_url, operator_token)
        allocation_id = ""
        released = False
        async with op:
            try:
                async with phase("allocate"):
                    env = ok(
                        await scalar(
                            op,
                            "allocations.request",
                            project=_PROJECT,
                            **{
                                "vcpus": 2,
                                "memory_gb": 2,
                                "disk_gb": LOCAL_ALLOCATION_DISK_GB,
                                "resource": {"mode": "kind"},
                            },
                        ),
                        "allocate",
                    )
                    allocation_id = env.object_id
                async with phase("provision"):
                    env = ok(
                        await scalar(
                            op,
                            "systems.provision",
                            allocation_id=allocation_id,
                            profile=_provision_profile(arch),
                        ),
                        "provision",
                    )
                    system_id = data_str(env, "system_id")
                    await await_system_state(op, "provision", system_id, "ready")
                async with phase("create-run"):
                    env = ok(
                        await scalar(
                            op,
                            "investigations.open",
                            **{"project": _PROJECT, "title": "sweep"},
                        ),
                        "create-run",
                    )
                    investigation_id = env.object_id
                    env = ok(
                        await scalar(
                            op,
                            "runs.create",
                            investigation_id=investigation_id,
                            system_id=system_id,
                            build_profile=build_profile(arch),
                        ),
                        "create-run",
                    )
                    run_id = env.object_id
                async with phase("upload-build"):
                    # The System reserves the arch's default crashkernel and the uploaded
                    # effective_config arms install's crash-config gate, so check it here first.
                    await build_and_upload_kernel(
                        op, run_id=run_id, arch=arch, root_fs="ext4", require_kdump=True
                    )

                for variant in ("loglevel=4", "loglevel=7"):
                    async with phase(f"install:{variant}"):
                        env = ok(
                            await scalar(op, "runs.install", run_id=run_id, cmdline=variant),
                            variant,
                        )
                        await drain_job(op, "install", env.object_id)
                    async with phase(f"boot:{variant}"):
                        env = ok(await scalar(op, "runs.boot", run_id=run_id), variant)
                        await drain_job(op, "boot", env.object_id)
                    got = ok(await scalar(op, "runs.get", run_id=run_id), "read-back")
                    assert data_str(got, "installed_cmdline") == variant, (
                        f"runs.get installed_cmdline must reflect the swept variant {variant}"
                    )
                    # The build step stays succeeded across the sweep (no re-upload).
                    steps = data_mapping(got, "steps")
                    assert steps["build"] == "succeeded"

                async with phase("release"):
                    ok(
                        await scalar(op, "allocations.release", allocation_id=allocation_id),
                        "release",
                    )
                    released = True
            finally:
                # Failure-path net (#2520) — the "release" phase is the success-path assertion.
                if allocation_id and not released:
                    await scalar(op, "allocations.release", allocation_id=allocation_id)

    asyncio.run(_run())


@pytest.mark.parametrize(
    "defect",
    [
        "none",
        "ordinary",
        "bytes",
        "kernel",
        "job",
        "observer",
        "target-bytes",
        "target-release",
        "drgn",
    ],
)
def test_named_driver_observes_before_install_and_after_restore(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, defect: str
) -> None:
    exercise_named_driver(request.module, monkeypatch, tmp_path, defect)


@pytest.mark.live_stack
@pytest.mark.parametrize(
    "with_observer",
    [BaselineObserver.requested()],
    ids=lambda enabled: "restoration" if enabled else "http",
)
def test_spine_live_script_over_the_wire(with_observer: bool) -> None:
    """Boot a guest, attach drgn-live, and run a real caller drgn script via introspect.script.

    The online half of the introspect surface (#762, ADR-0240): allocate → … → boot →
    debug.start_session("drgn-live") → introspect.script(real `drgn -k` script). Asserts the script
    ran in the live guest kernel (a proof marker + a non-empty live task walk) and that an
    over-cap script is rejected before any guest send. With the observer, release the external
    boot and compare the restored kernel and debug file with the original guest before teardown.
    """
    issuer, base_url, db_url = _spine_preflight()
    arch = require_native_guest_arch()
    operator_token = _token(issuer, role="operator")
    admin_token = _token(issuer, role="admin")

    observer = BaselineObserver.configured() if with_observer else None
    upload_release = ""
    if observer is not None:
        tree = Path(os.environ[_KERNEL_TREE_ENV])
        upload_release = (tree / "include/config/kernel.release").read_text().strip()

    async def teardown(op: LiveStackClient, system_id: str) -> None:
        async with LiveStackClient.over_http(base_url, admin_token) as admin:
            ok(await scalar(admin, "systems.teardown", system_id=system_id), "teardown")
        await await_system_state(op, "teardown", system_id, "torn_down")

    async def _run() -> None:
        op = LiveStackClient.over_http(base_url, operator_token)
        allocation_id = session_id = system_id = ""
        teardown_started = False
        released = False
        async with op:
            await seed_metering(db_url, _PROJECT)
            try:
                async with phase("allocate"):
                    env = ok(
                        await scalar(
                            op,
                            "allocations.request",
                            project=_PROJECT,
                            **{
                                "vcpus": 2,
                                "memory_gb": 2,
                                "disk_gb": LOCAL_ALLOCATION_DISK_GB,
                                "resource": {"mode": "kind"},
                            },
                        ),
                        "allocate",
                    )
                    allocation_id = env.object_id
                async with phase("provision"):
                    env = ok(
                        await scalar(
                            op,
                            "systems.provision",
                            allocation_id=allocation_id,
                            profile=_live_script_provision_profile(arch),
                        ),
                        "provision",
                    )
                    system_id = data_str(env, "system_id")
                    await await_system_state(op, "provision", system_id, "ready")
                async with phase("open-investigation"):
                    env = ok(
                        await scalar(
                            op,
                            "investigations.open",
                            **{"project": _PROJECT, "title": "live-script"},
                        ),
                        "open-investigation",
                    )
                    investigation_id = env.object_id
                async with phase("create-run"):
                    env = ok(
                        await scalar(
                            op,
                            "runs.create",
                            investigation_id=investigation_id,
                            system_id=system_id,
                            build_profile=build_profile(arch),
                        ),
                        "create-run",
                    )
                    run_id = env.object_id
                async with phase("upload-build"):
                    with TemporaryDirectory() as directory:
                        evidence = Path(directory) / "upload"
                        await build_and_upload_kernel(
                            op,
                            run_id=run_id,
                            arch=arch,
                            root_fs="ext4",
                            require_network=True,
                            require_live_debug=True,
                            require_kdump=True,
                            with_vmlinux=True,
                            evidence_dir=evidence,
                        )
                        (declaration,) = (
                            item
                            for item in json.loads((evidence / "upload.json").read_text())[
                                "artifacts"
                            ]
                            if item["name"] == "vmlinux"
                        )
                        uploaded_file = {
                            "size": declaration["size_bytes"],
                            "sha256": base64.b64decode(declaration["sha256"], validate=True).hex(),
                        }
                if observer is not None:
                    async with phase("observe-baseline"):
                        baseline = await observer.read(
                            op, system_id, arch=arch, upload_release=upload_release
                        )
                for step in ("install", "boot"):
                    async with phase(step):
                        env = ok(await scalar(op, f"runs.{step}", run_id=run_id), step)
                        await drain_job(op, step, env.object_id)
                if observer is not None:
                    async with phase("observe-installed-target"):
                        target = await observer.read(
                            op, system_id, arch=arch, upload_release=upload_release
                        )
                        assert target["release"] == upload_release, (
                            "guest did not boot the uploaded release"
                        )
                        assert target["debug_file"] == uploaded_file, (
                            "guest debug file differs from upload"
                        )
                        assert (baseline["release"], baseline["kernel_notes_sha256"]) != (
                            target["release"],
                            target["kernel_notes_sha256"],
                        ), "fixture baseline and uploaded kernel are indistinguishable"
                        assert baseline["debug_file"] != uploaded_file, (
                            "fixture already contains the uploaded debug file"
                        )
                async with phase("attach-drgn-live"):
                    env = ok(
                        await scalar(
                            op, "debug.start_session", run_id=run_id, transport="drgn-live"
                        ),
                        "attach-drgn-live",
                    )
                    assert "missing_debuginfo" not in env.data, (
                        f"drgn-live attach lacked DWARF: {env.data!r}"
                    )
                    session_id = env.object_id
                async with phase("introspect-script"):
                    env = ok(
                        await scalar(
                            op,
                            "introspect.script",
                            session_id=session_id,
                            script=_PROOF_SCRIPT,
                            timeout_sec=30.0,
                        ),
                        "introspect-script",
                    )
                    assert "missing_debuginfo" not in env.data, (
                        f"introspect.script lacked DWARF: {env.data!r}"
                    )
                    output = data_str(env, "output")
                    proof_lines = [
                        line for line in output.splitlines() if line.startswith("DRGN_LIVE_PROOF")
                    ]
                    assert len(proof_lines) == 1, f"expected one drgn proof line: {output!r}"
                    marker = re.fullmatch(
                        r"DRGN_LIVE_PROOF release=(?P<release>\S+) "
                        r"init_comm=(\S[^\r\n]*) ntasks=([1-9][0-9]*)",
                        proof_lines[0],
                    )
                    assert marker, f"unexpected drgn task walk: {output!r}"
                    if observer is not None:
                        assert marker["release"] == upload_release, (
                            f"unexpected drgn task walk for {upload_release}: {output!r}"
                        )
                    assert env.data["truncated"] is False, "unexpected truncation under cap"
                async with phase("oversize-script-rejected"):
                    denied = await scalar(
                        op,
                        "introspect.script",
                        session_id=session_id,
                        script=_OVERSIZE_SCRIPT,
                        timeout_sec=30.0,
                    )
                    if denied.status != "error" or denied.error_category != "configuration_error":
                        raise SpinePhaseError(
                            "oversize-script-rejected",
                            "over-cap script not rejected",
                            error_category=denied.error_category,
                        )
                async with phase("end-session"):
                    ok(await scalar(op, "debug.end_session", session_id=session_id), "end-session")
                if observer is not None:
                    async with phase("restore-baseline"):
                        restore = await release_external_boot(op, run_id)
                        await drain_job(op, "restore-baseline", restore.object_id)
                    async with phase("verify-restored-baseline"):
                        restored = await observer.read(
                            op, system_id, arch=arch, upload_release=upload_release
                        )
                        assert restored == baseline, (
                            f"restored guest differs: {baseline=} {restored=}"
                        )
                async with phase("teardown"):
                    teardown_started = True
                    await teardown(op, system_id)
                async with phase("release"):
                    ok(
                        await scalar(op, "allocations.release", allocation_id=allocation_id),
                        "release",
                    )
                    released = True
            finally:
                # Failure-path net (#2520) — the "release" phase is the success-path assertion.
                try:
                    if system_id and not teardown_started:
                        await teardown(op, system_id)
                finally:
                    if allocation_id and not released:
                        ok(
                            await scalar(op, "allocations.release", allocation_id=allocation_id),
                            "release",
                        )

    asyncio.run(_run())


# --- per-family SSH-reachability proof (#956, ADR-0294) -------------------------------------


def _require_x86_64_host() -> None:
    """Skip, naming the host arch, on a host these x86_64-only spines cannot run on (#2718).

    The per-family reachability profile and the SUSE v7.0 kernel preflight (an x86 ``bzImage``)
    are x86_64-specific; a POWER host skips here rather than failing with a ``SpinePhaseError``.
    """
    host_arch = platform.machine()
    if host_arch != "x86_64":
        pytest.skip(
            f"the per-family reachability and SUSE kdump spines provision x86_64 guests; host "
            f"arch is {host_arch!r} (ppc64le guests: test_ppc64le_* drivers)"
        )


def _reachability_preflight(family: str) -> tuple[OidcIssuer, str, str, str]:
    """Resolve issuer + stack + db + the per-family ready image, or skip with the exact fix.

    Reuses the spine's stack/issuer/db + kernel-tree skip idiom (ADR-0035 §4) and adds the
    per-family image env var, so a host that lacks this family's image (or the kernel tree) skips
    *this parameter* cleanly rather than erroring at provision-time.
    """
    _require_x86_64_host()
    image_env = _FAMILY_IMAGE_ENV[family]
    image = os.environ.get(image_env)
    if not image or not Path(image).exists():
        pytest.skip(
            f"{image_env} unset or points at a missing file; build a {family}-family "
            f"*-kdive-ready rootfs with `python -m kdive build-fs` and set {image_env} to its "
            "--dest path (see docs/operating/runbooks/image-lifecycle.md)"
        )
    tree = os.environ.get(_KERNEL_TREE_ENV)
    if not tree or not Path(tree).exists():
        pytest.skip(
            f"{_KERNEL_TREE_ENV} unset or missing; run the fetch-kernel-tree fixture script"
        )
    db_url = os.environ.get(_DATABASE_URL_ENV)
    if not db_url:
        pytest.skip(f"{_DATABASE_URL_ENV} unset; bring up the stack (see the live-stack runbook)")
    issuer = require_issuer()  # skips if the OIDC issuer is unset/unreachable
    base_url = require_stack()  # skips if KDIVE_STACK_BASE_URL is unset
    return issuer, base_url, db_url, image


def _reachability_provision_profile(
    image: str, *, arch: str = "x86_64", crashkernel: str = "256M"
) -> dict[str, object]:
    """A minimal direct-kernel profile for the reachability proof.

    The loopback SSH forward + virtio NIC render on *every* local-libvirt provision (ADR-0281), so
    the profile carries no credential field — drgn-live authenticates with the per-System bootstrap
    key (ADR-0289/0315). No ``force_crash`` (no destructive op needed).

    ``arch`` selects the guest arch (``ppc64le`` for the #1144 TCG boot proof; admission then
    persists ``accel=tcg`` and the provisioner renders a pseries/qemu domain). ``kernel_source_ref``
    is a required-but-unread ``direct-kernel`` token — provision boots the rootfs's *own* baseline
    kernel (ADR-0272), so the x86_64 kernel tree is a valid arch-opaque value for a ppc64le guest.
    """
    return {
        "schema_version": 1,
        "arch": arch,
        "vcpu": 2,
        "memory_mb": 2048,
        "disk_gb": LOCAL_ALLOCATION_DISK_GB,
        "boot_method": "direct-kernel",
        "kernel_source_ref": os.environ[_KERNEL_TREE_ENV],
        "provider": {
            "local-libvirt": {
                "rootfs": {"kind": "local", "path": image},
                "crashkernel": crashkernel,
            }
        },
    }


@pytest.mark.live_stack
@pytest.mark.parametrize("family", ["debian", "rhel", *_SUSE_FAMILIES])
def test_family_guest_is_ssh_reachable_over_the_wire(family: str) -> None:
    """Prove the always-rendered loopback SSH forward reaches a per-family guest sshd (#956).

    allocate → provision (no build/install/boot; the baseline kernel boots to ``ready`` and the
    forward renders at provision) → ``systems.ssh_info`` returns a ``worker_loopback`` endpoint →
    ``systems.authorize_ssh_key`` drains to a *succeeded* job. The drained success is the
    load-bearing proof: the worker SSHes into the guest over the per-System managed key, which only
    succeeds if the NIC leased, the forward bridged, and sshd answered — the exact contract #956
    said was proven per family only by assumption. Self-cleans (release) on exit.
    """
    issuer, base_url, db_url, image = _reachability_preflight(family)
    operator_token = _token(issuer, role="operator")

    async def _run() -> None:
        op = LiveStackClient.over_http(base_url, operator_token)
        allocation_id = ""
        async with op:
            await seed_metering(db_url, _PROJECT)
            try:
                async with phase(f"{family}:allocate"):
                    env = ok(
                        await scalar(
                            op,
                            "allocations.request",
                            project=_PROJECT,
                            **{
                                "vcpus": 2,
                                "memory_gb": 2,
                                "disk_gb": LOCAL_ALLOCATION_DISK_GB,
                                "resource": {"mode": "kind"},
                            },
                        ),
                        f"{family}:allocate",
                    )
                    allocation_id = env.object_id
                async with phase(f"{family}:provision"):
                    env = ok(
                        await scalar(
                            op,
                            "systems.provision",
                            allocation_id=allocation_id,
                            profile=_reachability_provision_profile(image),
                        ),
                        f"{family}:provision",
                    )
                    system_id = data_str(env, "system_id")
                    await await_system_state(op, f"{family}:provision", system_id, "ready")
                async with phase(f"{family}:ssh_info"):
                    info = ok(
                        await scalar(op, "systems.ssh_info", system_id=system_id),
                        f"{family}:ssh_info",
                    )
                    ssh = data_mapping(info, "ssh")
                    assert ssh["host_scope"] == "worker_loopback", f"unexpected ssh_info: {ssh!r}"
                    assert ssh["host"] and isinstance(ssh["port"], int), (
                        f"ssh_info returned no endpoint on a ready System: {ssh!r}"
                    )
                async with phase(f"{family}:authorize_ssh_key"):
                    env = ok(
                        await scalar(
                            op,
                            "systems.authorize_ssh_key",
                            system_id=system_id,
                            public_key=_REACHABILITY_PUBKEY,
                        ),
                        f"{family}:authorize_ssh_key",
                    )
                    # A *succeeded* drain is the reachability proof: a non-succeeded drain raises a
                    # SpinePhaseError naming this family + the job's error_category.
                    await drain_job(op, f"{family}:authorize_ssh_key", env.object_id)
            finally:
                if allocation_id:
                    await scalar(op, "allocations.release", allocation_id=allocation_id)

    asyncio.run(_run())


def _suse_kdump_provision_profile(image: str) -> dict[str, object]:
    """A SUSE profile that opts into KDUMP and the force-crash gate."""
    profile = _reachability_provision_profile(image)
    provider = cast(dict[str, object], profile["provider"])
    local = cast(dict[str, object], provider["local-libvirt"])
    local["destructive_ops"] = ["force_crash"]
    return profile


def _bzimage_release(path: Path) -> str:
    """Read the x86 boot-protocol version banner from a bzImage without host tools."""
    try:
        with path.open("rb") as stream:
            stream.seek(0x202)
            if stream.read(4) != b"HdrS":
                return ""
            stream.seek(0x20E)
            offset_bytes = stream.read(2)
            if len(offset_bytes) != 2:
                return ""
            stream.seek(0x200 + int.from_bytes(offset_bytes, "little"))
            banner = stream.read(256).split(b"\0", 1)[0].decode("ascii")
    except OSError, UnicodeDecodeError:
        return ""
    return banner.partition(" ")[0]


def _require_v7_0_kernel_tree() -> str:
    """Require an initrd-less-bootable Linux v7.0 artifact and return its release."""
    tree = os.environ[_KERNEL_TREE_ENV]
    values: dict[str, str] = {}
    for target in ("kernelversion", "kernelrelease"):
        result = subprocess.run(
            ["make", "-s", "-C", tree, target],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0 or not result.stdout.strip():
            raise SpinePhaseError(
                "suse-kdump:kernel-preflight",
                f"could not read {target} from KDIVE_KERNEL_SRC (returncode={result.returncode})",
            )
        values[target] = result.stdout.strip()
    if values["kernelversion"] != "7.0.0":
        raise SpinePhaseError(
            "suse-kdump:kernel-preflight",
            f"KDIVE_KERNEL_SRC is Linux {values['kernelversion']!r}, expected '7.0.0'",
        )
    release = values["kernelrelease"]
    bzimage = Path(tree) / "arch/x86/boot/bzImage"
    artifact_release = _bzimage_release(bzimage)
    if artifact_release != release:
        raise SpinePhaseError(
            "suse-kdump:kernel-preflight",
            f"bzImage release {artifact_release!r} does not match kernelrelease {release!r}",
        )
    check_spine_kernel_config(
        Path(tree), "x86_64", "suse-kdump:kernel-preflight", require_kdump=True, root_fs="ext4"
    )
    return release


async def _await_domain_shutoff(
    system_id: str,
    *,
    deadline_s: float = _SUSE_KDUMP_SHUTOFF_DEADLINE_S,
    interval_s: float = 2.0,
) -> None:
    """Wait until kdump powers off the named domain before the 120s harvester fallback."""
    deadline = time.monotonic() + deadline_s
    domain = f"kdive-{system_id}"
    last_state = ""
    while True:
        result = subprocess.run(
            ["virsh", "-c", worker_libvirt_uri(), "domstate", domain],
            capture_output=True,
            text=True,
            check=False,
        )
        last_state = result.stdout.strip().lower()
        if result.returncode == 0 and last_state in {"shut off", "shutoff"}:
            return
        if time.monotonic() >= deadline:
            raise SpinePhaseError(
                "suse-kdump:shutoff",
                f"domain did not shut off within {deadline_s:g}s "
                f"(returncode={result.returncode}, state={last_state!r})",
            )
        await asyncio.sleep(interval_s)


def _assert_incomplete_core_failure(env: ToolResponse) -> None:
    """Require the specific, recoverable incomplete-core terminal envelope."""
    assert env.status == "failed", f"capture did not fail as expected: {env.model_dump()!r}"
    assert env.error_category == "readiness_failure", (
        f"capture failed under the wrong category: {env.model_dump()!r}"
    )
    assert env.data.get("failure_detail_reason") == "kdump_core_incomplete", (
        f"capture did not disclose an incomplete core: {env.model_dump()!r}"
    )
    remediation = env.data.get("failure_detail_remediation")
    assert isinstance(remediation, str) and 'method="host_dump"' in remediation, (
        f"capture did not name the host_dump recovery: {env.model_dump()!r}"
    )


def test_await_domain_shutoff_polls_the_named_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SUSE proof waits through a running state and addresses only its own domain."""
    states = iter(["running\n", "shut off\n"])
    calls: list[list[str]] = []

    def _run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout=next(states), stderr="")

    monkeypatch.setattr(subprocess, "run", _run)
    asyncio.run(_await_domain_shutoff("system-7", deadline_s=1.0, interval_s=0.0))

    assert len(calls) == 2
    assert all(call[-2:] == ["domstate", "kdive-system-7"] for call in calls)


def test_await_domain_shutoff_rejects_a_running_domain_at_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A running domain at the deadline is not misreported as kdump completion."""
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **_kwargs: subprocess.CompletedProcess(args, 0, stdout="running\n", stderr=""),
    )

    with pytest.raises(SpinePhaseError, match="domain did not shut off within 0s"):
        asyncio.run(_await_domain_shutoff("system-8", deadline_s=0.0, interval_s=0.0))


def test_reachability_preflight_skips_on_a_non_x86_64_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(platform, "machine", lambda: "ppc64le")
    with pytest.raises(pytest.skip.Exception, match="host arch is 'ppc64le'"):
        _reachability_preflight("debian")


def test_require_v7_0_kernel_tree_returns_the_built_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(_KERNEL_TREE_ENV, str(tmp_path))
    (tmp_path / ".config").write_text(
        "CONFIG_VIRTIO_PCI=y\nCONFIG_VIRTIO_BLK=y\nCONFIG_EXT4_FS=y\n"
        "CONFIG_KEXEC_FILE=y\nCONFIG_CRASH_DUMP=y\nCONFIG_PROC_VMCORE=y\n"
        "CONFIG_FW_CFG_SYSFS=y\nCONFIG_RELOCATABLE=y\n",
        encoding="utf-8",
    )

    def _run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        value = "7.0.0\n" if args[-1] == "kernelversion" else "7.0.0-1-default\n"
        return subprocess.CompletedProcess(args, 0, stdout=value, stderr="")

    monkeypatch.setattr(subprocess, "run", _run)
    monkeypatch.setattr(
        "tests.integration.test_live_stack._bzimage_release",
        lambda _path: "7.0.0-1-default",
    )
    assert _require_v7_0_kernel_tree() == "7.0.0-1-default"


def test_require_v7_0_kernel_tree_rejects_missing_kdump_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(_KERNEL_TREE_ENV, str(tmp_path))
    (tmp_path / ".config").write_text(
        "CONFIG_VIRTIO_PCI=y\nCONFIG_VIRTIO_BLK=y\nCONFIG_EXT4_FS=y\n",
        encoding="utf-8",
    )

    def _run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        value = "7.0.0\n" if args[-1] == "kernelversion" else "7.0.0-1-default\n"
        return subprocess.CompletedProcess(args, 0, stdout=value, stderr="")

    monkeypatch.setattr(subprocess, "run", _run)
    monkeypatch.setattr(
        "tests.integration.test_live_stack._bzimage_release", lambda _path: "7.0.0-1-default"
    )
    with pytest.raises(SpinePhaseError, match="CONFIG_KEXEC"):
        _require_v7_0_kernel_tree()


def test_require_v7_0_kernel_tree_rejects_another_source_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_KERNEL_TREE_ENV, "/kernel")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda args, **_kwargs: subprocess.CompletedProcess(args, 0, stdout="7.1.0\n", stderr=""),
    )

    with pytest.raises(SpinePhaseError, match="expected '7.0.0'"):
        _require_v7_0_kernel_tree()


def test_require_v7_0_kernel_tree_rejects_a_stale_bzimage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_KERNEL_TREE_ENV, "/kernel")

    def _run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        value = "7.0.0\n" if args[-1] == "kernelversion" else "7.0.0-1-default\n"
        return subprocess.CompletedProcess(args, 0, stdout=value, stderr="")

    monkeypatch.setattr(subprocess, "run", _run)
    monkeypatch.setattr(
        "tests.integration.test_live_stack._bzimage_release", lambda _path: "6.15.0-stale"
    )
    with pytest.raises(SpinePhaseError, match="bzImage release '6.15.0-stale'"):
        _require_v7_0_kernel_tree()


def test_require_v7_0_kernel_tree_rejects_modular_rootfs_drivers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(_KERNEL_TREE_ENV, str(tmp_path))
    (tmp_path / ".config").write_text(
        "CONFIG_VIRTIO_PCI=y\nCONFIG_VIRTIO_BLK=m\nCONFIG_EXT4_FS=m\n",
        encoding="utf-8",
    )

    def _run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        value = "7.0.0\n" if args[-1] == "kernelversion" else "7.0.0-1-default\n"
        return subprocess.CompletedProcess(args, 0, stdout=value, stderr="")

    monkeypatch.setattr(subprocess, "run", _run)
    monkeypatch.setattr(
        "tests.integration.test_live_stack._bzimage_release",
        lambda _path: "7.0.0-1-default",
    )

    with pytest.raises(SpinePhaseError, match="CONFIG_VIRTIO_BLK=y.*CONFIG_EXT4_FS=y"):
        _require_v7_0_kernel_tree()


def test_bzimage_release_reads_the_artifact_header(tmp_path: Path) -> None:
    version_offset = 0x40
    image = bytearray(0x200 + version_offset + 64)
    image[0x202:0x206] = b"HdrS"
    image[0x20E:0x210] = version_offset.to_bytes(2, "little")
    banner = b"7.0.0-proof (builder) #1 SMP\0"
    image[0x200 + version_offset : 0x200 + version_offset + len(banner)] = banner
    path = tmp_path / "bzImage"
    path.write_bytes(image)

    assert _bzimage_release(path) == "7.0.0-proof"


@pytest.mark.parametrize(
    "envelope",
    [
        ToolResponse(
            object_id="job-1",
            status="failed",
            error_category=ErrorCategory.READINESS_FAILURE.value,
        ),
        ToolResponse(
            object_id="job-1",
            status="failed",
            error_category=ErrorCategory.READINESS_FAILURE.value,
            data={"failure_detail_reason": "no_core"},
        ),
        ToolResponse(
            object_id="job-1",
            status="failed",
            error_category=ErrorCategory.CONFIGURATION_ERROR.value,
            data={
                "failure_detail_reason": "kdump_core_incomplete",
                "failure_detail_remediation": 'Retry with method="host_dump".',
            },
        ),
        ToolResponse(
            object_id="job-1",
            status="failed",
            error_category=ErrorCategory.READINESS_FAILURE.value,
            data={
                "failure_detail_reason": "kdump_core_incomplete",
                "failure_detail_remediation": "Use a newer rootfs.",
            },
        ),
        ToolResponse.success("job-1", "succeeded"),
        ToolResponse.success("job-1", "canceled"),
        ToolResponse.success("job-1", "running"),
    ],
    ids=[
        "generic-failure",
        "no-core",
        "wrong-category",
        "wrong-remediation",
        "success",
        "canceled",
        "running",
    ],
)
def test_incomplete_core_assertion_rejects_every_other_terminal(envelope: ToolResponse) -> None:
    """Generic failure, no-core, success, cancellation, and timeout-like states do not pass."""
    with pytest.raises(AssertionError):
        _assert_incomplete_core_failure(envelope)


def test_incomplete_core_assertion_accepts_exact_recovery_contract() -> None:
    """The accepted failure names its category, reason, and usable host_dump recovery."""
    _assert_incomplete_core_failure(
        ToolResponse(
            object_id="job-1",
            status="failed",
            error_category=ErrorCategory.READINESS_FAILURE.value,
            data={
                "failure_detail_reason": "kdump_core_incomplete",
                "failure_detail_remediation": 'Retry with method="host_dump".',
            },
        )
    )


@pytest.mark.live_stack
@pytest.mark.parametrize("family", _SUSE_FAMILIES)
def test_suse_current_kernel_reports_incomplete_kdump_core(family: str) -> None:
    """Prove each SUSE image boots KDIVE's kernel and exposes incomplete-core recovery (#825)."""
    issuer, base_url, db_url, image = _reachability_preflight(family)
    kernel_release = _require_v7_0_kernel_tree()
    kernel_proof = f"kdive_issue825_kernel={kernel_release}"
    operator_token = _token(issuer, role="operator")
    admin_token = _token(issuer, role="admin")

    async def _run() -> None:
        op = LiveStackClient.over_http(base_url, operator_token)
        admin = LiveStackClient.over_http(base_url, admin_token)
        allocation_id = ""
        async with op, admin:
            await seed_metering(db_url, _PROJECT)
            try:
                async with phase(f"{family}:allocate"):
                    env = ok(
                        await scalar(
                            op,
                            "allocations.request",
                            project=_PROJECT,
                            **{
                                "vcpus": 2,
                                "memory_gb": 2,
                                "disk_gb": LOCAL_ALLOCATION_DISK_GB,
                                "resource": {"mode": "kind"},
                            },
                        ),
                        f"{family}:allocate",
                    )
                    allocation_id = env.object_id
                async with phase(f"{family}:provision"):
                    env = ok(
                        await scalar(
                            op,
                            "systems.provision",
                            allocation_id=allocation_id,
                            profile=_suse_kdump_provision_profile(image),
                        ),
                        f"{family}:provision",
                    )
                    system_id = data_str(env, "system_id")
                    await await_system_state(op, f"{family}:provision", system_id, "ready")
                async with phase(f"{family}:create-run"):
                    investigation = ok(
                        await scalar(
                            op,
                            "investigations.open",
                            project=_PROJECT,
                            title=f"{family}-kdump-825",
                        ),
                        f"{family}:create-run",
                    )
                    run = ok(
                        await scalar(
                            op,
                            "runs.create",
                            investigation_id=investigation.object_id,
                            system_id=system_id,
                            build_profile=build_profile(),
                        ),
                        f"{family}:create-run",
                    )
                    run_id = run.object_id
                async with phase(f"{family}:upload-build"):
                    await build_and_upload_kernel(
                        op,
                        run_id=run_id,
                        arch="x86_64",
                        phase_name=f"{family}:upload-build",
                        require_kdump=True,
                        root_fs="ext4",
                    )
                for step in ("install", "boot"):
                    phase_name = f"{family}:{step}"
                    async with phase(phase_name):
                        kwargs = {"cmdline": kernel_proof} if step == "install" else {}
                        env = ok(
                            await scalar(op, f"runs.{step}", run_id=run_id, **kwargs), phase_name
                        )
                        await drain_job(op, phase_name, env.object_id)
                async with phase(f"{family}:attribute-kernel"):
                    xml = subprocess.run(
                        ["virsh", "-c", worker_libvirt_uri(), "dumpxml", f"kdive-{system_id}"],
                        capture_output=True,
                        text=True,
                        check=True,
                    ).stdout
                    assert run_id in xml, "domain did not boot the per-Run uploaded kernel"
                    assert kernel_proof in xml, "v7.0 proof token did not reach the booted cmdline"
                async with phase(f"{family}:crash"):
                    ok(
                        await scalar(admin, "control.force_crash", system_id=system_id),
                        f"{family}:crash",
                    )
                    await await_system_state(admin, f"{family}:crash", system_id, "crashed")
                async with phase(f"{family}:shutoff"):
                    await _await_domain_shutoff(system_id)
                async with phase(f"{family}:capture"):
                    env = ok(
                        await scalar(op, "vmcore.fetch", run_id=run_id, method="kdump"),
                        f"{family}:capture",
                    )
                    deadline = time.monotonic() + 180.0
                    while True:
                        terminal = await scalar(
                            op, "jobs.wait", job_id=env.object_id, timeout_s=60.0
                        )
                        if terminal.status in {"succeeded", "failed", "canceled"}:
                            break
                        if time.monotonic() >= deadline:
                            raise SpinePhaseError(f"{family}:capture", "drain_timeout")
                    _assert_incomplete_core_failure(terminal)
            finally:
                if allocation_id:
                    await scalar(op, "allocations.release", allocation_id=allocation_id)

    asyncio.run(_run())


# --- ppc64le live TCG boot proof (#1144, epic #1139) ---------------------------------------


def _ppc64le_reachability_preflight() -> tuple[OidcIssuer, str, str, str]:
    """Resolve issuer + stack + db + the ppc64le image, or skip with the exact fix.

    Adds the ppc64le emulator gate to the reachability preflight idiom: a host without
    ``qemu-system-ppc64`` cannot boot a pseries guest under TCG, so it skips this proof cleanly
    rather than erroring at define-time.
    """
    require_guest_arch("ppc64le")
    image = os.environ.get(_PPC64LE_IMAGE_ENV)
    if not image or not Path(image).exists():
        pytest.skip(
            f"{_PPC64LE_IMAGE_ENV} unset or points at a missing file; publish the Fedora ppc64le "
            "rootfs (see docs/operating/runbooks/image-lifecycle.md) and set "
            f"{_PPC64LE_IMAGE_ENV} to its path"
        )
    tree = os.environ.get(_KERNEL_TREE_ENV)
    if not tree or not Path(tree).exists():
        pytest.skip(
            f"{_KERNEL_TREE_ENV} unset or missing; run the fetch-kernel-tree fixture script"
        )
    db_url = os.environ.get(_DATABASE_URL_ENV)
    if not db_url:
        pytest.skip(f"{_DATABASE_URL_ENV} unset; bring up the stack (see the live-stack runbook)")
    issuer = require_issuer()  # skips if the OIDC issuer is unset/unreachable
    base_url = require_stack()  # skips if KDIVE_STACK_BASE_URL is unset
    return issuer, base_url, db_url, image


@pytest.mark.live_stack
@pytest.mark.live_vm_tcg
def test_ppc64le_guest_is_ssh_reachable_over_the_wire() -> None:
    """Prove a Fedora ppc64le guest boots end-to-end over the wire (#1144; native KVM-HV #1156).

    allocate → provision (``arch=ppc64le``: admission persists the host-resolved accel, ADR-0339 —
    ``accel=tcg`` on the x86_64 CI host, ``accel=kvm`` on a POWER host; the provisioner renders a
    pseries/qemu/emulator domain, ADR-0340; the boot handler applies the accel-scaled deadline,
    ADR-0341, and direct-kernel-boots the rootfs's own baseline ppc64le kernel under QEMU/SLOF,
    ADR-0272) → the System reaches ``ready`` (the domain is defined+started;
    the baseline boot is optimistic, ADR-0272) → poll ``systems.check_ssh_reachable`` until the
    guest answers an SSH banner. That reachable verdict is the load-bearing proof: it means the
    ppc64le kernel booted to userspace under TCG (no ISA/CPU fault), the virtio NIC leased its DHCP
    address without a pinned PCI slot (retiring PR #1070's ``pin_nic_slot=False``), and sshd is up.

    The ``kdive-ready`` marker on ``hvc0`` (spapr-vty, retiring PR #1070's ``console_device``) is
    proven separately in the committed boot-console record
    (``docs/design/2026-07-13-ppc64le-tcg-boot-proof-record-1144.md``): reaching ``ready`` here is
    optimistic (ADR-0272 provision does not await the console marker), so this test asserts SSH
    reachability, not the marker.

    Vehicle note: ``live_stack`` is the repo's only end-to-end provision→boot path; this is a
    live-VM-class proof under the host-resolved accelerator (TCG on x86_64, KVM-HV on a POWER host,
    #1156). The distinct ``live_vm``/``live_vm_tcg`` marker split is epic issue 15's scope, not
    here. Self-cleans (release) on exit.
    """
    issuer, base_url, db_url, image = _ppc64le_reachability_preflight()
    operator_token = _token(issuer, role="operator")

    async def _run() -> None:
        op = LiveStackClient.over_http(base_url, operator_token)
        allocation_id = ""
        async with op:
            await seed_metering(db_url, _PROJECT)
            try:
                async with phase("ppc64le:allocate"):
                    env = ok(
                        await scalar(
                            op,
                            "allocations.request",
                            project=_PROJECT,
                            **{
                                "vcpus": 2,
                                "memory_gb": 2,
                                "disk_gb": LOCAL_ALLOCATION_DISK_GB,
                                "resource": {"mode": "kind"},
                            },
                        ),
                        "ppc64le:allocate",
                    )
                    allocation_id = env.object_id
                async with phase("ppc64le:provision"):
                    env = ok(
                        await scalar(
                            op,
                            "systems.provision",
                            allocation_id=allocation_id,
                            profile=_reachability_provision_profile(
                                image, arch="ppc64le", crashkernel="512M"
                            ),
                        ),
                        "ppc64le:provision",
                    )
                    system_id = data_str(env, "system_id")
                    evidence_target = os.environ.get("KDIVE_PROVISION_EVIDENCE_TARGET")
                    if evidence_target:
                        record_provision_evidence_target(
                            Path(evidence_target), env.object_id, system_id
                        )
                    await await_system_state(
                        op,
                        "ppc64le:provision",
                        system_id,
                        "ready",
                        deadline_s=_PPC64LE_PHASE_DEADLINE_S,
                    )
                async with phase("ppc64le:systems_get"):
                    got = ok(
                        await scalar(op, "systems.get", system_id=system_id),
                        "ppc64le:systems_get",
                    )
                    # The persisted accel is the recorded fact the deadline scaling keyed off. It
                    # is host-resolved (ADR-0339): ``tcg`` for a foreign-arch guest (ppc64le on the
                    # x86_64 CI host), ``kvm`` for a native guest (ppc64le on a POWER host, #1156).
                    want_accel = expected_accel("ppc64le")
                    assert data_str(got, "accel") == want_accel, (
                        f"expected accel={want_accel}: {got!r}"
                    )
                async with phase("ppc64le:ssh_info"):
                    info = ok(
                        await scalar(op, "systems.ssh_info", system_id=system_id),
                        "ppc64le:ssh_info",
                    )
                    ssh = data_mapping(info, "ssh")
                    assert ssh["host_scope"] == "worker_loopback", f"unexpected ssh_info: {ssh!r}"
                    assert ssh["host"] and isinstance(ssh["port"], int), (
                        f"ssh_info returned no endpoint on a ready System: {ssh!r}"
                    )
                async with phase("ppc64le:await_ssh_reachable"):
                    # A reachable verdict is the load-bearing proof: an SSH banner from the guest
                    # means the ppc64le kernel booted end-to-end under TCG, the virtio NIC leased
                    # its DHCP address without a pinned PCI slot (pin_nic_slot=False), and sshd is
                    # up. authorize_ssh_key's pre-flight fails a not-yet-booted guest terminally, so
                    # the slow TCG boot is spanned by polling the read-only reachability probe
                    # (which succeeds whether reachable or not, carrying the verdict inline) under a
                    # generous deadline.
                    deadline = time.monotonic() + _PPC64LE_REACHABLE_DEADLINE_S
                    while True:
                        probe = ok(
                            await scalar(op, "systems.check_ssh_reachable", system_id=system_id),
                            "ppc64le:await_ssh_reachable",
                        )
                        done = await drain_job(op, "ppc64le:await_ssh_reachable", probe.object_id)
                        verdict_json = done.refs.get("result")
                        assert verdict_json is not None, (
                            f"check_ssh_reachable succeeded with no result verdict: {done!r}"
                        )
                        verdict = json.loads(verdict_json)
                        if verdict.get("reachable"):
                            break
                        # On an unreachable verdict the probe attaches a redacted console tail
                        # (ADR-0306) — the boot-stall evidence a timeout most needs; surface it so a
                        # guest that never boots (e.g. a future ISA/CPU regression) self-diagnoses.
                        detail = verdict.get("detail")
                        tail = verdict.get("console_tail")
                        assert time.monotonic() < deadline, (
                            f"guest never became SSH-reachable under TCG ({detail!r}); "
                            f"console tail: {tail!r}"
                        )
                        await asyncio.sleep(_PPC64LE_REACHABLE_POLL_S)
            finally:
                if allocation_id:
                    await scalar(op, "allocations.release", allocation_id=allocation_id)

    asyncio.run(_run())


# --- #1146: uploaded ppc64le kernel bundle boots via the install plane (epic #1139) ----------


def _ppc64le_bundle_preflight() -> tuple[OidcIssuer, str, str, Path, Path]:
    """Reachability preflight + the uploaded-bundle artifacts, or skip with the exact fix."""
    issuer, base_url, _, image = _ppc64le_reachability_preflight()
    bundle = os.environ.get(_PPC64LE_BUNDLE_ENV)
    if not bundle:
        pytest.skip(
            f"{_PPC64LE_BUNDLE_ENV} unset; build kernel.tar.gz + initrd.img from the ppc64le "
            "rootfs (see the #1146 proof-record doc) and point it here"
        )
    kernel_tar, initrd = Path(bundle) / "kernel.tar.gz", Path(bundle) / "initrd.img"
    if not kernel_tar.exists() or not initrd.exists():
        pytest.skip(f"{_PPC64LE_BUNDLE_ENV} must contain kernel.tar.gz and initrd.img")
    return issuer, base_url, image, kernel_tar, initrd


@pytest.mark.live_stack
@pytest.mark.live_vm_tcg
def test_ppc64le_uploaded_kernel_bundle_boots_over_the_wire() -> None:
    """Prove an *uploaded* ppc64le bundle installs and direct-kernel-boots on pseries (#1146).

    Extends the #1144 baseline-boot proof through the **install plane**: a provisioned ppc64le
    System (``accel=tcg``) gets an uploaded combined kernel tar (ELF ``boot/vmlinuz`` +
    ``lib/modules/<ver>/``, validated as a ppc64le ELF at ``complete_build``, ADR-0343) plus an
    ``initrd``; ``runs.install`` extracts the ELF via ``extract_kernel_bundle`` and redefines the
    direct-kernel ``<os>``; ``runs.boot`` power-cycles into it under the TCG-scaled deadline
    (ADR-0341) and reaches readiness — proving the boot path (ADR-0344) is arch-opaque for the ELF
    payload, not bzImage-literal.

    The readiness verdict is **discriminating** (not confounded with #1144's baseline boot of the
    same bytes): the running domain's ``<kernel>``/``<initrd>`` must resolve to the *per-Run* staged
    path, and a unique ``kdive_proof_token`` passed at install must reach ``<cmdline>``. Reaching
    ``runs.boot`` readiness means ``kdive-ready`` fired on ``hvc0`` (real-root, post-pivot,
    ADR-0342/0055) — the positive initrd-addressing signal (no pseries ``<initrd>`` quirk).

    Skips cleanly without ``qemu-system-ppc64`` / the published rootfs / the uploaded bundle. The
    guest-kernel-writer's module injection is a separate path (host-side ``depmod`` as of #1148,
    ADR-0346); this plain boot injects no modules, so it does not exercise it (ADR-0344).
    Self-cleans.
    """
    issuer, base_url, image, kernel_tar, initrd = _ppc64le_bundle_preflight()
    operator_token = _token(issuer, role="operator")
    proof_token = f"kdive_proof_token={uuid4().hex[:12]}"

    async def _run() -> None:
        op = LiveStackClient.over_http(base_url, operator_token)
        allocation_id = ""
        async with op:
            try:
                async with phase("ppc64le-bundle:allocate"):
                    env = ok(
                        await scalar(
                            op,
                            "allocations.request",
                            project=_PROJECT,
                            **{
                                "vcpus": 2,
                                "memory_gb": 2,
                                "disk_gb": LOCAL_ALLOCATION_DISK_GB,
                                "resource": {"mode": "kind"},
                            },
                        ),
                        "ppc64le-bundle:allocate",
                    )
                    allocation_id = env.object_id
                async with phase("ppc64le-bundle:provision"):
                    # No crashkernel → CaptureMethod.CONSOLE → a PLAIN boot (no module injection),
                    # so this exercises extract_kernel_bundle + <os> render + SLOF boot only.
                    profile = _reachability_provision_profile(image, arch="ppc64le")
                    env = ok(
                        await scalar(
                            op, "systems.provision", allocation_id=allocation_id, profile=profile
                        ),
                        "ppc64le-bundle:provision",
                    )
                    system_id = data_str(env, "system_id")
                    await await_system_state(
                        op,
                        "ppc64le-bundle:provision",
                        system_id,
                        "ready",
                        deadline_s=_PPC64LE_PHASE_DEADLINE_S,
                    )
                async with phase("ppc64le-bundle:create-run"):
                    env = ok(
                        await scalar(
                            op,
                            "investigations.open",
                            **{"project": _PROJECT, "title": "ppc64le-bundle-1146"},
                        ),
                        "ppc64le-bundle:create-run",
                    )
                    env = ok(
                        await scalar(
                            op,
                            "runs.create",
                            **{
                                "investigation_id": env.object_id,
                                "system_id": system_id,
                                "build_profile": build_profile("ppc64le"),
                            },
                        ),
                        "ppc64le-bundle:create-run",
                    )
                    run_id = env.object_id
                async with phase("ppc64le-bundle:upload"):
                    decls = [
                        {
                            "name": "kernel",
                            "sha256": sha256_b64(kernel_tar),
                            "size_bytes": kernel_tar.stat().st_size,
                        },
                        {
                            "name": "initrd",
                            "sha256": sha256_b64(initrd),
                            "size_bytes": initrd.stat().st_size,
                        },
                    ]
                    up = ok(
                        await scalar(
                            op, "artifacts.create_run_upload", run_id=run_id, artifacts=decls
                        ),
                        "ppc64le-bundle:upload",
                    )
                    by_name = {item.data.get("name"): item for item in up.items}
                    await put_presigned(by_name["kernel"], kernel_tar)
                    await put_presigned(by_name["initrd"], initrd)
                    ok(
                        await scalar(op, "runs.complete_build", run_id=run_id),
                        "ppc64le-bundle:upload",
                    )
                async with phase("ppc64le-bundle:install"):
                    env = ok(
                        await scalar(op, "runs.install", run_id=run_id, cmdline=proof_token),
                        "ppc64le-bundle:install",
                    )
                    await drain_job(
                        op,
                        "ppc64le-bundle:install",
                        env.object_id,
                        deadline_s=_PPC64LE_PHASE_DEADLINE_S,
                    )
                async with phase("ppc64le-bundle:boot"):
                    env = ok(await scalar(op, "runs.boot", run_id=run_id), "ppc64le-bundle:boot")
                    # Reaching readiness == kdive-ready on hvc0 (real-root, post-pivot): the
                    # uploaded ELF booted on pseries/TCG + the initramfs pivoted (no initrd quirk).
                    await drain_job(
                        op,
                        "ppc64le-bundle:boot",
                        env.object_id,
                        deadline_s=_PPC64LE_PHASE_DEADLINE_S,
                    )
                async with phase("ppc64le-bundle:attribute"):
                    # Discriminating: the running domain boots the *per-Run staged* uploaded bundle
                    # (not the provision-time baseline); the unique install token reached cmdline.
                    xml = subprocess.run(
                        ["virsh", "-c", worker_libvirt_uri(), "dumpxml", f"kdive-{system_id}"],
                        capture_output=True,
                        text=True,
                        check=True,
                    ).stdout
                    assert run_id in xml, "domain <kernel>/<initrd> not at the per-Run staged path"
                    assert proof_token in xml, "install cmdline token did not reach <cmdline>"
                    assert "pseries" in xml, "domain is not a pseries machine"
            finally:
                if allocation_id:
                    await scalar(op, "allocations.release", allocation_id=allocation_id)

    asyncio.run(_run())


def _ppc64le_kdump_provision_profile(image: str) -> dict[str, object]:
    """A ppc64le KDUMP + force_crash provision profile for the #1148 capture proof.

    ``crashkernel`` is set to a **sentinel** ``"256M"`` — different from the ppc64le arch default
    (512M, ADR-0346) — for the sole purpose of selecting ``CaptureMethod.KDUMP`` (the profile token
    is only a method signal; ``capture_method`` keys off its presence, never its value). No
    per-install ``crashkernel`` is passed at ``runs.install``, so the *arch default* 512M is what
    actually reaches the boot cmdline. Observing ``crashkernel=512M`` (not ``256M``) in the running
    domain's ``<cmdline>`` therefore proves the arch default sized the reservation. ``memory_mb`` is
    2048 so the 512M reservation is honored and still leaves a bootable first kernel;
    ``force_crash`` is opted in for the destructive-op gate (ADR-0045).
    """
    return {
        "schema_version": 1,
        "arch": "ppc64le",
        "vcpu": 2,
        "memory_mb": 2048,
        "disk_gb": LOCAL_ALLOCATION_DISK_GB,
        "boot_method": "direct-kernel",
        "kernel_source_ref": os.environ[_KERNEL_TREE_ENV],
        "provider": {
            "local-libvirt": {
                "rootfs": {"kind": "local", "path": image},
                "crashkernel": "256M",
                "destructive_ops": ["force_crash"],
            }
        },
    }


def _ppc64le_fadump_provision_profile(image: str) -> dict[str, object]:
    """A ppc64le FADUMP + force_crash provision profile for the #1151 capture proof (ADR-0349).

    Mirrors the KDUMP profile but sets ``debug.fadump=True``: with the ``crashkernel`` reservation
    present, ``capture_method`` resolves to ``FADUMP`` and the boot cmdline gains ``fadump=on``
    alongside the arch-default ``crashkernel=512M``. Admission accepts it only because the live host
    QEMU (>= 10.2) advertises ``pseries_fadump`` at discovery. The ``256M`` token is the same
    method-signal sentinel the kdump proof uses (the value is never the reservation size).

    ``memory_mb`` is **4096** — the fadump RAM floor (ADR-0363, #1181), not the kdump proof's 2048.
    On POWER, fadump reserves a boot-memory region on top of crashkernel; at 2 GiB the guest never
    reaches run-readiness under native KVM (kdump on the same guest passes at 2 GiB). The paired
    ``allocations.request`` reserves ``memory_gb=4`` so the reconciled size matches this floor.
    """
    return {
        "schema_version": 1,
        "arch": "ppc64le",
        "vcpu": 2,
        "memory_mb": 4096,
        "disk_gb": LOCAL_ALLOCATION_DISK_GB,
        "boot_method": "direct-kernel",
        "kernel_source_ref": os.environ[_KERNEL_TREE_ENV],
        "provider": {
            "local-libvirt": {
                "rootfs": {"kind": "local", "path": image},
                "crashkernel": "256M",
                "debug": {"fadump": True},
                "destructive_ops": ["force_crash"],
            }
        },
    }


@pytest.mark.live_stack
@pytest.mark.live_vm_tcg
def test_ppc64le_fadump_captures_a_vmcore_under_tcg() -> None:
    """Attempt a fadump capture on a ppc64le guest under TCG on the x86_64 host (#1151, ADR-0349).

    The feasibility-gate live proof for #1151 acceptance criterion 5. Mirrors the #1148 KDUMP
    driver but provisions a **FADUMP** System (``debug.fadump=True`` + the reservation), so:

    - admission accepts fadump only because the live host QEMU (10.2.2) advertises
      ``pseries_fadump`` at discovery (the fail-closed gate, ADR-0349);
    - the boot cmdline carries **``fadump=on``** alongside the arch-default ``crashkernel=512M``
      (asserted in the running domain's ``<cmdline>`` — the divergence from the kdump proof);
    - ``control.force_crash`` panics the guest; fadump's memory-preserving reboot (or the kdump
      fallback if fadump cannot register) yields a ``/proc/vmcore`` the shared kdump userspace
      saves; ``vmcore.fetch`` harvests it under the **``vmcore-fadump``** key.

    **Native-POWER driver.** The 2026-07-14 live run (proof-record doc
    ``docs/design/2026-07-14-ppc64le-fadump-proof-record-1151.md``, ADR-0349) established that
    fadump *registers* under QEMU 10.2 TCG (``rtas fadump: Registration is successful!``) but the
    guest's periodic ``rtas_event_scan`` RTAS call then Oopses under emulation, so the guest never
    reaches readiness and the crash→capture cycle cannot complete under TCG. The crash path rides
    the same Oopsing RTAS, so no boot-window tuning recovers it. This test therefore **skips
    unless the resolved accelerator is KVM** (mirroring the ``ppc64le:systems_get`` reuse of
    ``expected_accel`` above, #2398) and serves as the driver for a real POWER host (KVM), where
    it exercises the full capture unchanged. A ppc64le *host* does not imply a KVM-accelerated
    ppc64le *guest* — an emulated ppc64le host with no ``/dev/kvm`` still runs the guest under
    nested TCG, which is exactly the case this gate must reject (#2398). Skips cleanly without
    ``qemu-system-ppc64`` / the rootfs / the bundle. Self-cleans (release) on exit.
    """
    if expected_accel("ppc64le") != "kvm":
        pytest.skip(
            "fadump end-to-end capture requires native POWER under KVM acceleration; this host "
            "resolves to TCG for a ppc64le guest (ppc64le arch alone does not imply KVM — see "
            "#2398), and under TCG the guest's RTAS fadump emulation Oopses after a successful "
            "registration, so readiness never completes "
            "(see docs/design/2026-07-14-ppc64le-fadump-proof-record-1151.md). fadump registration "
            "itself is proven under QEMU 10.2 TCG."
        )
    issuer, base_url, image, kernel_tar, initrd = _ppc64le_bundle_preflight()
    operator_token = _token(issuer, role="operator")
    admin_token = _token(issuer, role="admin")
    proof_token = f"kdive_proof_token={uuid4().hex[:12]}"

    async def _run() -> None:
        op = LiveStackClient.over_http(base_url, operator_token)
        admin = LiveStackClient.over_http(base_url, admin_token)
        allocation_id = ""
        async with op, admin:
            try:
                async with phase("ppc64le-fadump:allocate"):
                    env = ok(
                        await scalar(
                            op,
                            "allocations.request",
                            project=_PROJECT,
                            # memory_gb=4 is the fadump RAM floor (ADR-0363, #1181); the reconciled
                            # profile size must not fall below it, unlike the kdump proof's 2 GiB.
                            **{
                                "vcpus": 2,
                                "memory_gb": 4,
                                "disk_gb": LOCAL_ALLOCATION_DISK_GB,
                                "resource": {"mode": "kind"},
                            },
                        ),
                        "ppc64le-fadump:allocate",
                    )
                    allocation_id = env.object_id
                async with phase("ppc64le-fadump:provision"):
                    profile = _ppc64le_fadump_provision_profile(image)
                    env = ok(
                        await scalar(
                            op, "systems.provision", allocation_id=allocation_id, profile=profile
                        ),
                        "ppc64le-fadump:provision",
                    )
                    system_id = data_str(env, "system_id")
                    await await_system_state(
                        op,
                        "ppc64le-fadump:provision",
                        system_id,
                        "ready",
                        deadline_s=_PPC64LE_PHASE_DEADLINE_S,
                    )
                async with phase("ppc64le-fadump:create-run"):
                    env = ok(
                        await scalar(
                            op,
                            "investigations.open",
                            **{"project": _PROJECT, "title": "ppc64le-fadump-1151"},
                        ),
                        "ppc64le-fadump:create-run",
                    )
                    env = ok(
                        await scalar(
                            op,
                            "runs.create",
                            **{
                                "investigation_id": env.object_id,
                                "system_id": system_id,
                                "build_profile": build_profile("ppc64le"),
                            },
                        ),
                        "ppc64le-fadump:create-run",
                    )
                    run_id = env.object_id
                async with phase("ppc64le-fadump:upload"):
                    decls = [
                        {
                            "name": "kernel",
                            "sha256": sha256_b64(kernel_tar),
                            "size_bytes": kernel_tar.stat().st_size,
                        },
                        {
                            "name": "initrd",
                            "sha256": sha256_b64(initrd),
                            "size_bytes": initrd.stat().st_size,
                        },
                    ]
                    up = ok(
                        await scalar(
                            op, "artifacts.create_run_upload", run_id=run_id, artifacts=decls
                        ),
                        "ppc64le-fadump:upload",
                    )
                    by_name = {item.data.get("name"): item for item in up.items}
                    await put_presigned(by_name["kernel"], kernel_tar)
                    await put_presigned(by_name["initrd"], initrd)
                    ok(
                        await scalar(op, "runs.complete_build", run_id=run_id),
                        "ppc64le-fadump:upload",
                    )
                async with phase("ppc64le-fadump:install"):
                    env = ok(
                        await scalar(op, "runs.install", run_id=run_id, cmdline=proof_token),
                        "ppc64le-fadump:install",
                    )
                    await drain_job(
                        op,
                        "ppc64le-fadump:install",
                        env.object_id,
                        deadline_s=_PPC64LE_PHASE_DEADLINE_S,
                    )
                async with phase("ppc64le-fadump:boot"):
                    env = ok(await scalar(op, "runs.boot", run_id=run_id), "ppc64le-fadump:boot")
                    await drain_job(
                        op,
                        "ppc64le-fadump:boot",
                        env.object_id,
                        deadline_s=_PPC64LE_PHASE_DEADLINE_S,
                    )
                async with phase("ppc64le-fadump:attribute"):
                    xml = subprocess.run(
                        ["virsh", "-c", worker_libvirt_uri(), "dumpxml", f"kdive-{system_id}"],
                        capture_output=True,
                        text=True,
                        check=True,
                    ).stdout
                    assert run_id in xml, "domain <kernel> not at the per-Run staged path"
                    assert proof_token in xml, "install cmdline token did not reach <cmdline>"
                    assert "pseries" in xml, "domain is not a pseries machine"
                    # The FADUMP divergence: fadump=on rides alongside the arch-default reservation.
                    assert "fadump=on" in xml, "fadump=on not in <cmdline> — fadump path not booted"
                    assert "crashkernel=512M" in xml, (
                        "arch-default crashkernel=512M not in <cmdline>"
                    )
                async with phase("ppc64le-fadump:crash"):
                    ok(
                        await scalar(admin, "control.force_crash", system_id=system_id),
                        "ppc64le-fadump:crash",
                    )
                    await await_system_state(
                        admin,
                        "ppc64le-fadump:crash",
                        system_id,
                        "crashed",
                        deadline_s=_PPC64LE_PHASE_DEADLINE_S,
                    )
                async with phase("ppc64le-fadump:capture"):
                    env = ok(
                        await scalar(op, "vmcore.fetch", run_id=run_id), "ppc64le-fadump:capture"
                    )
                    drained = await drain_job(
                        op,
                        "ppc64le-fadump:capture",
                        env.object_id,
                        deadline_s=_PPC64LE_PHASE_DEADLINE_S,
                    )
                    refs = await captured_vmcore_refs(
                        op, "ppc64le-fadump:capture", drained, run_id=run_id
                    )
                    assert refs, "no vmcore reference published — fadump captured no core"
                    # The core is keyed by the resolved method: vmcore-fadump (not vmcore-kdump).
                    assert any("vmcore-fadump" in r for r in refs), (
                        f"no vmcore-fadump artifact — got {refs!r}"
                    )
                    # Only the redacted core is exposed (raw vmcore-<method> must never surface).
                    # Use raw_vmcore_refs to strip presigned-URL query params before checking — a
                    # ``vmcore-fadump-redacted?AWSAccessKeyId=…`` URL contains ``/vmcore-`` but
                    # does not end with ``-redacted`` (the URL query string follows), so the
                    # bare string check would incorrectly fail for large cores that get a
                    # download_uri (#1610, raw_vmcore_refs docstring).
                    assert not raw_vmcore_refs(refs), (
                        f"raw ppc64le vmcore leaked — {raw_vmcore_refs(refs)!r}"
                    )
            finally:
                if allocation_id:
                    await scalar(op, "allocations.release", allocation_id=allocation_id)

    asyncio.run(_run())


@pytest.mark.live_stack
@pytest.mark.live_vm_tcg
def test_ppc64le_kdump_captures_a_vmcore_under_tcg() -> None:
    """Prove kdump capture works on a ppc64le guest under TCG on the x86_64 host (#1148).

    The blocking live proof for #1148 acceptance criterion 5. Extends the #1146 uploaded-bundle
    boot through the **KDUMP** capture path:

    - ``runs.install`` on a KDUMP System fires the guest kernel writer, whose module indexing now
      runs **host-side** (``depmod -b``, ADR-0346) — so the ppc64le module tree indexes correctly
      under the x86_64 libguestfs appliance, retiring #1146's CONSTRAINED depmod verdict.
    - The boot uses the ppc64le **arch-default** ``crashkernel=512M`` (ADR-0346), not the ``256M``
      sentinel profile token and no per-install override — asserted in the running domain's
      ``<cmdline>``, so the default (not the profile/per-install value) provably sized it.
    - ``control.force_crash`` panics the guest; its kdump kernel kexec-boots, runs makedumpfile, and
      writes the vmcore; ``vmcore.fetch`` harvests it and the capture job's ``refs.result``
      publishes the redacted core.

    The pseries VMCOREINFO/fw_cfg verdict is recorded from this run (the domain emits no
    ``<features>`` device — kdump reads VMCOREINFO from ``/proc/vmcore``, ADR-0346 §3) in the
    proof-record doc. Skips cleanly without ``qemu-system-ppc64`` / the rootfs / the bundle.
    Self-cleans (release) on exit.
    """
    issuer, base_url, image, kernel_tar, initrd = _ppc64le_bundle_preflight()
    operator_token = _token(issuer, role="operator")
    admin_token = _token(issuer, role="admin")
    proof_token = f"kdive_proof_token={uuid4().hex[:12]}"

    async def _run() -> None:
        op = LiveStackClient.over_http(base_url, operator_token)
        admin = LiveStackClient.over_http(base_url, admin_token)
        allocation_id = ""
        async with op, admin:
            try:
                async with phase("ppc64le-kdump:allocate"):
                    env = ok(
                        await scalar(
                            op,
                            "allocations.request",
                            project=_PROJECT,
                            **{
                                "vcpus": 2,
                                "memory_gb": 2,
                                "disk_gb": LOCAL_ALLOCATION_DISK_GB,
                                "resource": {"mode": "kind"},
                            },
                        ),
                        "ppc64le-kdump:allocate",
                    )
                    allocation_id = env.object_id
                async with phase("ppc64le-kdump:provision"):
                    profile = _ppc64le_kdump_provision_profile(image)
                    env = ok(
                        await scalar(
                            op, "systems.provision", allocation_id=allocation_id, profile=profile
                        ),
                        "ppc64le-kdump:provision",
                    )
                    system_id = data_str(env, "system_id")
                    await await_system_state(
                        op,
                        "ppc64le-kdump:provision",
                        system_id,
                        "ready",
                        deadline_s=_PPC64LE_PHASE_DEADLINE_S,
                    )
                async with phase("ppc64le-kdump:create-run"):
                    env = ok(
                        await scalar(
                            op,
                            "investigations.open",
                            **{"project": _PROJECT, "title": "ppc64le-kdump-1148"},
                        ),
                        "ppc64le-kdump:create-run",
                    )
                    env = ok(
                        await scalar(
                            op,
                            "runs.create",
                            **{
                                "investigation_id": env.object_id,
                                "system_id": system_id,
                                "build_profile": build_profile("ppc64le"),
                            },
                        ),
                        "ppc64le-kdump:create-run",
                    )
                    run_id = env.object_id
                async with phase("ppc64le-kdump:upload"):
                    decls = [
                        {
                            "name": "kernel",
                            "sha256": sha256_b64(kernel_tar),
                            "size_bytes": kernel_tar.stat().st_size,
                        },
                        {
                            "name": "initrd",
                            "sha256": sha256_b64(initrd),
                            "size_bytes": initrd.stat().st_size,
                        },
                    ]
                    up = ok(
                        await scalar(
                            op, "artifacts.create_run_upload", run_id=run_id, artifacts=decls
                        ),
                        "ppc64le-kdump:upload",
                    )
                    by_name = {item.data.get("name"): item for item in up.items}
                    await put_presigned(by_name["kernel"], kernel_tar)
                    await put_presigned(by_name["initrd"], initrd)
                    ok(
                        await scalar(op, "runs.complete_build", run_id=run_id),
                        "ppc64le-kdump:upload",
                    )
                async with phase("ppc64le-kdump:install"):
                    # KDUMP install → the guest kernel writer indexes the ppc64le module tree
                    # host-side (ADR-0346). No per-install crashkernel → the arch default (512M).
                    env = ok(
                        await scalar(op, "runs.install", run_id=run_id, cmdline=proof_token),
                        "ppc64le-kdump:install",
                    )
                    await drain_job(
                        op,
                        "ppc64le-kdump:install",
                        env.object_id,
                        deadline_s=_PPC64LE_PHASE_DEADLINE_S,
                    )
                async with phase("ppc64le-kdump:boot"):
                    env = ok(await scalar(op, "runs.boot", run_id=run_id), "ppc64le-kdump:boot")
                    await drain_job(
                        op,
                        "ppc64le-kdump:boot",
                        env.object_id,
                        deadline_s=_PPC64LE_PHASE_DEADLINE_S,
                    )
                async with phase("ppc64le-kdump:attribute"):
                    xml = subprocess.run(
                        ["virsh", "-c", worker_libvirt_uri(), "dumpxml", f"kdive-{system_id}"],
                        capture_output=True,
                        text=True,
                        check=True,
                    ).stdout
                    assert run_id in xml, "domain <kernel> not at the per-Run staged path"
                    assert proof_token in xml, "install cmdline token did not reach <cmdline>"
                    assert "pseries" in xml, "domain is not a pseries machine"
                    # The arch default sized the reservation (not the 256M sentinel profile token).
                    assert "crashkernel=512M" in xml, (
                        "arch-default crashkernel=512M not in <cmdline>"
                    )
                    # kdump needs no QEMU vmcoreinfo device on pseries (ADR-0346 §3): none emitted.
                    assert "<vmcoreinfo" not in xml, (
                        "pseries domain unexpectedly emits <vmcoreinfo>"
                    )
                async with phase("ppc64le-kdump:crash"):
                    ok(
                        await scalar(admin, "control.force_crash", system_id=system_id),
                        "ppc64le-kdump:crash",
                    )
                    await await_system_state(
                        admin,
                        "ppc64le-kdump:crash",
                        system_id,
                        "crashed",
                        deadline_s=_PPC64LE_PHASE_DEADLINE_S,
                    )
                async with phase("ppc64le-kdump:capture"):
                    env = ok(
                        await scalar(op, "vmcore.fetch", run_id=run_id), "ppc64le-kdump:capture"
                    )
                    drained = await drain_job(
                        op,
                        "ppc64le-kdump:capture",
                        env.object_id,
                        deadline_s=_PPC64LE_PHASE_DEADLINE_S,
                    )
                    refs = await captured_vmcore_refs(
                        op, "ppc64le-kdump:capture", drained, run_id=run_id
                    )
                    assert refs, "no vmcore reference published — kdump captured no core"
                    # Only the redacted core is exposed (raw vmcore-<method> must never surface).
                    assert not raw_vmcore_refs(refs), (
                        f"raw ppc64le vmcore leaked — {raw_vmcore_refs(refs)!r}"
                    )
            finally:
                if allocation_id:
                    await scalar(op, "allocations.release", allocation_id=allocation_id)

    asyncio.run(_run())


async def _assert_teardown(db_url: str, system_id: str) -> None:
    """#5: after teardown the System is torn_down and no local-libvirt OwnedInfra remains."""
    assert await system_torn_down(db_url, system_id), "system not torn_down (#5)"
    import libvirt  # noqa: PLC0415 — only importable on a libvirt host (the live_stack path)

    from kdive.providers.local_libvirt.discovery import LocalLibvirtDiscovery  # noqa: PLC0415

    # The worker's own endpoint, not a fixed system URI: against the wrong daemon `list_owned()`
    # returns nothing and this assertion passes vacuously, so a leaked domain would go unreported.
    uri = worker_libvirt_uri()
    disc = LocalLibvirtDiscovery(
        host_uri=uri,
        connect=lambda: libvirt.open(uri),  # ty: ignore[invalid-argument-type]
        concurrent_allocation_cap=2,
    )
    owned_ids = {o["system_id"] for o in disc.list_owned()}
    assert system_id not in owned_ids, "released system still owned (#5)"
