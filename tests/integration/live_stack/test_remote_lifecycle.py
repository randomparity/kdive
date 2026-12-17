"""Unit tests for the remote deep-lifecycle frame, observer and bindings (#2810); no stack."""

from __future__ import annotations

import ast
import asyncio
import shlex
import subprocess
from pathlib import Path
from typing import Any, cast

import libvirt
import pytest
import yaml

from kdive.images.rootfs.catalog import load_rootfs_catalog
from kdive.mcp.dev_harness import LiveStackClient
from kdive.profiles.provisioning import ProvisioningProfile
from scripts.coverage_campaign.contract import Cell, build_contract, image_family
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack import remote_lifecycle
from tests.integration.live_stack.deep_lifecycle import baseline
from tests.integration.live_stack.evidence import EvidenceWriter, RunIdentity
from tests.integration.live_stack.image_smoke import Endpoint
from tests.integration.live_stack.remote_lifecycle import (
    REMOTE_BLOCKED,
    REMOTE_REPRESENTATIVES,
    RemoteHost,
    bindings,
    destination,
    guest_boot_kernel,
    host_probe,
    observe_host,
    remote_cells,
    remote_cleanup,
    remote_kdive_domains,
    remote_profile,
    remote_volume_absent,
    staged_base_volume,
    volume_absent,
)
from tests.integration.live_stack.scenario import CellRun, ScenarioStop

_ROOT = Path(__file__).resolve().parents[3]
_HOST = RemoteHost("operator@provider.example", "default", "rocky:10.2", "x86_64", "kvm")
_IDENTITY = RunIdentity(
    candidate_sha="a" * 40,
    matrix_sha256="b" * 64,
    host_os="fedora:44",
    host_arch="x86_64",
    clean=True,
    deployed_roles={},
)


@pytest.fixture(autouse=True)
def _fresh_provider_probe() -> None:
    remote_lifecycle.provider_arch.cache_clear()


def test_every_remote_cell_family_is_represented_or_blocked() -> None:
    cells = remote_cells()
    x86 = {c.id for c in cells if c.guest_arch == "x86_64"}
    assert {c.id for c in cells if c.owner == 2810} == x86 and len(x86) == 8
    ppc = {(c.family, baseline(c)) for c in cells if c.guest_arch == "ppc64le"}
    assert ppc == {(f, b) for f in ("fedora", "enterprise") for b in ("longterm", "stable")}
    for cell in cells:
        represented = (cell.family, cell.guest_arch) in REMOTE_REPRESENTATIVES
        assert represented != (cell.family in REMOTE_BLOCKED)
    assert not REMOTE_BLOCKED
    assert REMOTE_REPRESENTATIVES[("suse", "x86_64")].version == "15.6"


def test_representatives_are_ansible_catalog_rows_of_their_family_and_arch() -> None:
    group_vars = yaml.safe_load(
        (_ROOT / "deploy/ansible/inventory/group_vars/all.yml").read_text(encoding="utf-8")
    )
    default_arches = group_vars["kdive_image_defaults"]["arches"]
    rows = {row["name"]: row for row in group_vars["kdive_image_catalog"]}
    local = load_rootfs_catalog().values()
    for (family, arch), image in REMOTE_REPRESENTATIVES.items():
        row = rows[image.name]
        assert (row["distro"], str(row["version"])) == (image.distro, image.version)
        assert image.arch == arch
        assert arch in row.get("arches", default_arches), (image.name, arch)
        assert family in {image_family(e) for e in local if e.distro == image.distro}


def test_the_x86_64_representatives_are_unchanged() -> None:
    x86 = {f: i.name for (f, a), i in REMOTE_REPRESENTATIVES.items() if a == "x86_64"}
    assert x86 == {
        "suse": "opensuse-leap-15.6-kdive-remote-base",
        "debian": "ubuntu-2404-kdive-remote-base",
        "fedora": "fedora-kdive-remote-base-43",
        "enterprise": "rocky-10-kdive-remote-base",
    }


def test_no_harness_reads_the_representatives_but_through_their_arch_checked_helper() -> None:
    # A direct lookup can name the wrong architecture (#3860): every reader goes through
    # remote_representative, which keys the image by the cell's guest architecture.
    owners = {"remote_lifecycle.py", "test_remote_lifecycle.py"}
    readers = sorted(
        str(path.relative_to(_ROOT))
        for path in (_ROOT / "tests/integration").rglob("*.py")
        if path.name not in owners
        and any(
            (isinstance(node, ast.Name) and node.id == "REMOTE_REPRESENTATIVES")
            or (isinstance(node, ast.alias) and node.name == "REMOTE_REPRESENTATIVES")
            or (isinstance(node, ast.Attribute) and node.attr == "REMOTE_REPRESENTATIVES")
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    )
    assert readers == []


def test_destination_rejects_option_and_shell_shapes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(remote_lifecycle.HOST_SSH_ENV, raising=False)
    assert destination() is None
    monkeypatch.setenv(remote_lifecycle.HOST_SSH_ENV, "operator@provider.example")
    assert destination() == "operator@provider.example"
    for hostile in ("-oProxyCommand=x", "a b", "operator@host;id"):
        monkeypatch.setenv(remote_lifecycle.HOST_SSH_ENV, hostile)
        with pytest.raises(ValueError, match="SSH destination"):
            destination()


def _completed(code: int, stdout: str) -> Any:
    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert argv[:5] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
        assert argv[5] == "operator@provider.example"
        return subprocess.CompletedProcess(argv, code, stdout, "")

    return run


def test_host_probe_reads_os_arch_and_virtualization(monkeypatch: pytest.MonkeyPatch) -> None:
    out = 'NAME="Rocky Linux"\nID="rocky"\nVERSION_ID="10.2"\nmachine=x86_64\nvirt=kvm\n'
    monkeypatch.setattr(subprocess, "run", _completed(0, out))
    assert host_probe("operator@provider.example") == {
        "host_os": "rocky:10.2",
        "host_arch": "x86_64",
        "virt": "kvm",
    }
    monkeypatch.setattr(subprocess, "run", _completed(255, ""))
    with pytest.raises(AssertionError, match="probe exited 255"):
        host_probe("operator@provider.example")


class _NoVolume(libvirt.libvirtError):
    def get_error_code(self) -> int:
        return libvirt.VIR_ERR_NO_STORAGE_VOL


class _Denied(libvirt.libvirtError):
    def get_error_code(self) -> int:
        return libvirt.VIR_ERR_ACCESS_DENIED


class _Pool:
    def __init__(self) -> None:
        self.refreshed = 0

    def refresh(self, _flags: int) -> int:
        self.refreshed += 1
        return 0


class _Domain:
    def __init__(self, name: str) -> None:
        self._name = name

    def name(self) -> str:
        return self._name


class _Conn:
    def __init__(self, error: libvirt.libvirtError | None = None, domains: tuple[str, ...] = ()):
        self.pools = [_Pool(), _Pool()]
        self.error = error
        self.domains = domains
        self.closed = False

    def listAllStoragePools(self, _flags: int) -> list[_Pool]:  # noqa: N802 - libvirt name
        return self.pools

    def storageVolLookupByPath(self, path: str) -> object:  # noqa: N802 - libvirt name
        if self.error is not None:
            raise self.error
        return object()

    def listAllDomains(self, _flags: int) -> list[_Domain]:  # noqa: N802 - libvirt name
        return [_Domain(name) for name in self.domains]

    def close(self) -> int:
        self.closed = True
        return 0


def _conn(fake: _Conn) -> libvirt.virConnect:
    return cast(libvirt.virConnect, fake)


def test_volume_absent_refreshes_every_pool_before_lookup() -> None:
    gone = _Conn(_NoVolume("gone"))
    assert volume_absent(_conn(gone), "/pool/overlay.qcow2") is True
    assert [p.refreshed for p in gone.pools] == [1, 1]
    assert volume_absent(_conn(_Conn()), "/pool/overlay.qcow2") is False
    with pytest.raises(libvirt.libvirtError):
        volume_absent(_conn(_Conn(_Denied("denied"))), "/pool/overlay.qcow2")


def test_remote_volume_absent_closes_its_observer(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _Conn(_NoVolume("gone"))
    monkeypatch.setattr(remote_lifecycle, "observer", lambda _dest: _conn(conn))
    assert remote_volume_absent("operator@provider.example", "/pool/overlay.qcow2")
    assert conn.closed


def test_unstaged_base_volume_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_lifecycle, "staged_volume", lambda _name: None)
    with pytest.raises(ScenarioStop) as stop:
        staged_base_volume(REMOTE_REPRESENTATIVES[("fedora", "x86_64")])
    assert stop.value.outcome is Outcome.BLOCKED


def test_remote_kdive_domains_lists_only_kdive_domains() -> None:
    conn = _Conn(domains=("kdive-1", "other", "kdive-build-2"))
    assert remote_kdive_domains(_conn(conn)) == {"kdive-1", "kdive-build-2"}


@pytest.mark.parametrize(
    "family,directory",
    [
        ("fedora", "/boot"),
        ("enterprise", "/boot"),
        ("debian", "/boot/kdive"),
        ("suse", "/boot/kdive"),
    ],
)
def test_guest_boot_kernel_reads_the_release_kernel(
    monkeypatch: pytest.MonkeyPatch, family: str, directory: str
) -> None:
    sent: list[str] = []

    def ssh(endpoint: Endpoint, key: Path, command: str) -> subprocess.CompletedProcess[str]:
        assert endpoint == Endpoint("192.0.2.10", 47201)
        sent.append(command)
        return subprocess.CompletedProcess([], 0, "d" * 64 + "  /boot/vmlinuz\n", "")

    monkeypatch.setattr(remote_lifecycle, "ssh", ssh)
    endpoint = Endpoint("192.0.2.10", 47201)
    assert guest_boot_kernel("s", endpoint, Path("k"), "6.18.54", family=family) == ("d" * 64, None)
    assert sent[-1] == f"sha256sum -- {directory}/vmlinuz-6.18.54"
    guest_boot_kernel("s", endpoint, Path("k"), "6.1'x", family=family)
    assert sent[-1] == "sha256sum -- " + shlex.quote(f"{directory}/vmlinuz-6.1'x")


def test_remote_profile_validates() -> None:
    profile = ProvisioningProfile.parse(remote_profile("x86_64", "fedora-base.qcow2"))
    assert profile.boot_method.value == "disk-image"
    assert profile.provider.remote_libvirt.base_image_volume == "fedora-base.qcow2"


def _run(tmp_path: Path) -> CellRun:
    return CellRun(_kernel_cell("x86_64"), EvidenceWriter(tmp_path))


def test_observe_host_overrides_the_control_plane_identity(tmp_path: Path) -> None:
    run = _run(tmp_path)
    observe_host(run, _HOST)
    context = run.context(_IDENTITY)
    assert (context.host_os, context.host_arch) == ("rocky:10.2", "x86_64")
    assert len(run.artifacts) == 1
    stored = (tmp_path / "artifacts" / run.artifacts[0]).read_text()
    assert '"virtualization":"kvm"' in stored and "provider.example" not in stored
    bound = _bindings(tmp_path).cells[run.cell.id]
    assert (bound.host_os, bound.host_arch) == (context.host_os, context.host_arch)


def test_observe_host_blocks_a_foreign_architecture(tmp_path: Path) -> None:
    host = RemoteHost("operator@provider.example", "default", "fedora:43", "ppc64le", "none")
    with pytest.raises(ScenarioStop) as stop:
        observe_host(_run(tmp_path), host)
    assert stop.value.outcome is Outcome.BLOCKED


def _manifest() -> dict[str, Any]:
    return {
        "arch": "x86_64",
        "source": {"commit": "c" * 40},
        "artifacts": {".config": "d" * 64},
        "toolchain": {"gcc": "gcc 15"},
        "build_id": "e" * 40,
        "release": "6.18.54",
    }


def _bindings(tmp_path: Path, host: RemoteHost = _HOST, controller_arch: str = "x86_64") -> Any:
    def fixture(root: Path, name: str, arch: str) -> tuple[Path, dict[str, Any]]:
        tree = root / name
        (tree / "arch/x86/boot").mkdir(parents=True, exist_ok=True)
        (tree / "arch/x86/boot/bzImage").write_bytes(b"kernel")
        return tree, _manifest()

    return bindings(
        "a" * 40,
        root=tmp_path,
        matrix="b" * 64,
        host=host,
        controller_arch=controller_arch,
        digest=lambda _dest, _pool, _volume: "f" * 64,
        fixture=fixture,
        staged=lambda name: f"{name}.qcow2",
    )


def test_bindings_bind_every_remote_cell_of_the_provider_arch(tmp_path: Path) -> None:
    inputs = _bindings(tmp_path)
    x86 = [c for c in remote_cells() if c.guest_arch == "x86_64"]
    assert set(inputs.cells) == {c.id for c in x86} and len(x86) == 8
    for cell in x86:
        context = inputs.cells[cell.id]
        assert (context.host_os, context.accelerator) == ("rocky:10.2", "kvm")
        image = REMOTE_REPRESENTATIVES[(str(cell.family), "x86_64")]
        assert context.guest_os == f"{image.distro}:{image.version}"
        assert context.guest_arch == "x86_64"
        assert context.image_sha256 == "f" * 64
        assert context.kernel_build_id == "e" * 40, baseline(cell)


@pytest.mark.parametrize(("controller", "kernel"), [("ppc64le", "e" * 40), ("x86_64", None)])
def test_a_ppc64le_provider_binds_its_cells_and_a_cross_arch_controller_no_kernel(
    tmp_path: Path, controller: str, kernel: str | None
) -> None:
    host = RemoteHost("operator@provider.example", "default", "fedora:43", "ppc64le", "kvm")
    inputs = _bindings(tmp_path, host, controller)
    ppc = [c for c in remote_cells() if c.guest_arch == "ppc64le"]
    assert set(inputs.cells) == {c.id for c in ppc} and len(ppc) == 4
    images = {"fedora": "fedora:43", "enterprise": "rocky:10"}
    for cell in ppc:
        context = inputs.cells[cell.id]
        assert (context.host_arch, context.guest_arch) == ("ppc64le", "ppc64le")
        assert context.guest_os == images[str(cell.family)]
        assert context.kernel_build_id == kernel


def _cleanup(
    monkeypatch: pytest.MonkeyPatch, before: set[str], after: tuple[str, ...]
) -> dict[str, object]:
    async def verified(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {"domain": "absent"}

    conn = _Conn(domains=after)
    monkeypatch.setattr(remote_lifecycle, "release_and_verify", verified)
    monkeypatch.setattr(remote_lifecycle, "observer", lambda _dest: _conn(conn))
    client = cast(LiveStackClient, object())
    system = "00000000-0000-0000-0000-000000000001"
    return asyncio.run(remote_cleanup(client, _HOST, "a", system, [], 0, before))


def test_remote_cleanup_requires_the_prior_domain_set(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _cleanup(monkeypatch, {"kdive-x"}, ("kdive-x",)) == {
        "domain": "absent",
        "remote_domains": "unchanged",
    }
    with pytest.raises(AssertionError, match="kdive-y"):
        _cleanup(monkeypatch, {"kdive-x"}, ("kdive-x", "kdive-y"))


def test_volume_sha256_hashes_on_the_provider_host(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        sent.append(argv)
        return subprocess.CompletedProcess(argv, 0, "a" * 64 + "  -\n", "")

    monkeypatch.setattr(subprocess, "run", run)
    remote_lifecycle.volume_sha256.cache_clear()
    digest = remote_lifecycle.volume_sha256("operator@provider.example", "default", "f b.qcow2")
    assert digest == "a" * 64
    command = sent[0][-1]
    assert "set -o pipefail" in command and "--pool default 'f b.qcow2' /dev/stdout" in command
    remote_lifecycle.volume_sha256.cache_clear()
    monkeypatch.setattr(subprocess, "run", _completed(1, ""))
    with pytest.raises(AssertionError, match="volume digest exited 1"):
        remote_lifecycle.volume_sha256("operator@provider.example", "default", "x.qcow2")


@pytest.mark.parametrize("family", ["debian", "fedora"])
def test_missing_installed_kernel_never_probes_another_path(
    monkeypatch: pytest.MonkeyPatch, family: str
) -> None:
    commands: list[str] = []

    def missing(endpoint: Endpoint, key: Path, command: str) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess([], 1, "", "missing")

    monkeypatch.setattr(remote_lifecycle, "ssh", missing)
    with pytest.raises(AssertionError, match="cannot read the installed kernel"):
        guest_boot_kernel("s", Endpoint("192.0.2.10", 47201), Path("k"), "6.18", family=family)
    assert len(commands) == 1


def _quiescence_cell(arch: str) -> Cell:
    return next(
        c
        for c in build_contract().cells
        if c.operation == "remote-quiescence" and c.guest_arch == arch
    )


@pytest.mark.parametrize("arch", ["x86_64", "ppc64le"])
@pytest.mark.parametrize("family", ["fedora", "enterprise"])
def test_remote_representative_is_the_family_image_of_its_arch(family: str, arch: str) -> None:
    image = remote_lifecycle.remote_representative(family, arch)
    assert image == REMOTE_REPRESENTATIVES[(family, arch)] and image.arch == arch


@pytest.mark.parametrize("family", ["debian", "suse"])
def test_remote_representative_of_an_unbuilt_arch_is_blocked(family: str) -> None:
    with pytest.raises(ScenarioStop) as stop:
        remote_lifecycle.remote_representative(family, "ppc64le")
    assert stop.value.outcome is Outcome.BLOCKED
    assert f"no ppc64le remote {family} representative image" in str(stop.value)


def _kernel_cell(arch: str) -> Cell:
    return next(c for c in remote_cells() if c.guest_arch == arch)


@pytest.mark.parametrize(("controller", "guest"), [("x86_64", "ppc64le"), ("ppc64le", "x86_64")])
def test_a_kernel_cell_of_another_arch_than_the_controller_is_blocked(
    monkeypatch: pytest.MonkeyPatch, controller: str, guest: str
) -> None:
    monkeypatch.setattr(remote_lifecycle.platform, "machine", lambda: controller)
    cell = _kernel_cell(guest)
    assert set(cell.inputs) >= remote_lifecycle.KERNEL_INPUTS
    with pytest.raises(ScenarioStop) as stop:
        remote_lifecycle.require_kernel_controller(cell)
    assert stop.value.outcome is Outcome.BLOCKED
    assert f"run it from a {guest} controller, not {controller}" in str(stop.value)


@pytest.mark.parametrize("arch", ["x86_64", "ppc64le"])
def test_a_same_arch_controller_or_a_kernel_free_cell_is_not_blocked(
    monkeypatch: pytest.MonkeyPatch, arch: str
) -> None:
    monkeypatch.setattr(remote_lifecycle.platform, "machine", lambda: arch)
    assert remote_lifecycle.require_kernel_controller(_kernel_cell(arch)) is None
    other = "ppc64le" if arch == "x86_64" else "x86_64"
    kernel_free = _quiescence_cell(other)
    assert not remote_lifecycle.KERNEL_INPUTS & set(kernel_free.inputs)
    assert remote_lifecycle.require_kernel_controller(kernel_free) is None


def _provider(monkeypatch: pytest.MonkeyPatch, dest: object, probe: object) -> None:
    def destination_() -> str | None:
        if isinstance(dest, Exception):
            raise dest
        return cast("str | None", dest)

    def host_probe(_dest: str) -> dict[str, str]:
        if isinstance(probe, Exception):
            raise probe
        return {"host_os": "rocky:10.2", "host_arch": cast("str", probe), "virt": "none"}

    monkeypatch.setattr(remote_lifecycle, "destination", destination_)
    monkeypatch.setattr(remote_lifecycle, "host_probe", host_probe)


def test_the_provider_is_probed_once_per_destination(monkeypatch: pytest.MonkeyPatch) -> None:
    probes: list[str] = []
    answers: list[object] = [OSError("unreachable"), "ppc64le"]

    def host_probe(dest: str) -> dict[str, str]:
        probes.append(dest)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return {"host_os": "fedora:43", "host_arch": cast("str", answer), "virt": "none"}

    monkeypatch.setattr(remote_lifecycle, "destination", lambda: "op@host")
    monkeypatch.setattr(remote_lifecycle, "host_probe", host_probe)
    # A failed probe is not cached: the next cell probes again.
    assert remote_lifecycle.skip_foreign_provider(_quiescence_cell("x86_64")) is None
    for _ in range(3):
        with pytest.raises(pytest.skip.Exception, match="the provider host is ppc64le"):
            remote_lifecycle.skip_foreign_provider(_quiescence_cell("x86_64"))
    assert probes == ["op@host", "op@host"]


def test_a_foreign_provider_skips_the_cell(monkeypatch: pytest.MonkeyPatch) -> None:
    _provider(monkeypatch, "op@host", "x86_64")
    with pytest.raises(pytest.skip.Exception, match="the provider host is x86_64"):
        remote_lifecycle.skip_foreign_provider(_quiescence_cell("ppc64le"))


@pytest.mark.parametrize(
    ("dest", "probe"),
    [
        ("op@host", "x86_64"),
        (None, "ppc64le"),
        (ValueError("bad destination"), "ppc64le"),
        ("op@host", OSError("unreachable")),
        ("op@host", subprocess.SubprocessError("ssh")),
        ("op@host", AssertionError("probe exited 255")),
        ("op@host", ""),
    ],
)
def test_a_matching_or_unknown_provider_runs_the_cell(
    monkeypatch: pytest.MonkeyPatch, dest: object, probe: object
) -> None:
    _provider(monkeypatch, dest, probe)
    assert remote_lifecycle.skip_foreign_provider(_quiescence_cell("x86_64")) is None


def _deep_carrier() -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    source = (_ROOT / "tests/integration/test_remote_deep_lifecycle_live.py").read_text()
    return {
        node.name: node
        for node in ast.parse(source).body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }


def test_the_deep_carrier_skips_a_foreign_provider_and_names_the_arch() -> None:
    test = _deep_carrier()["test_remote_deep_lifecycle"]
    _docstring, guard, run = test.body
    assert ast.unparse(guard) == "skip_foreign_provider(cell)"
    assert ast.unparse(run) == "run_cell(cell, partial(_deep, tmp=tmp_path))"
    (decorator,) = test.decorator_list
    assert isinstance(decorator, ast.Call)
    ids = next(k.value for k in decorator.keywords if k.arg == "ids")
    assert ast.unparse(ids) == "lambda c: f'{c.guest_arch}-{c.family}-{baseline(c)}'"


def test_the_deep_carrier_blocks_a_cross_arch_kernel_before_loading_the_fixture() -> None:
    lines: dict[str, int] = {}
    for node in ast.walk(_deep_carrier()["_deep"]):
        if isinstance(node, ast.Call):
            name = ast.unparse(node.func)
            lines[name] = min(lines.get(name, node.lineno), node.lineno)
    assert lines["require_kernel_controller"] < lines["load_fixture"]
