"""Unit tests for the foreign-architecture TCG upload-and-boot carrier (#3845); no stack."""

from __future__ import annotations

import asyncio
import hashlib
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest

from kdive.images.rootfs.catalog import load_rootfs_catalog
from kdive.mcp.dev_harness import LiveStackClient, OidcIssuer
from kdive.mcp.responses import ToolResponse
from scripts.coverage_campaign.contract import Cell
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack import tcg_upload_boot
from tests.integration.live_stack.deep_lifecycle import FIXTURE_ROOT_ENV
from tests.integration.live_stack.evidence import EvidenceWriter
from tests.integration.live_stack.scenario import CellRun, ScenarioStop
from tests.integration.live_stack.tcg_upload_boot import (
    TCG_PHASE_DEADLINE_S,
    bindings,
    cells,
    domain_kernel,
    foreign_fixture,
    guest_image,
)

_DEEP = ("upload", "install", "reconnect", "boot-identity", "modules")


def _cell(host: str) -> Cell:
    (cell,) = cells(host)
    return cell


def test_cells_select_the_host_architecture() -> None:
    assert [c.id for c in cells("ppc64le")] == ["tcg-upload-boot/ppc64le/x86_64"]
    assert [c.id for c in cells("x86_64")] == ["tcg-upload-boot/x86_64/ppc64le"]
    assert cells("aarch64") == []
    assert all(c.accelerator == "tcg" for c in cells("ppc64le") + cells("x86_64"))


def test_guest_image_is_the_guest_fedora_image() -> None:
    assert guest_image(_cell("ppc64le")) == "fedora-kdive-ready-44"
    assert guest_image(_cell("x86_64")) == "fedora-kdive-ready-44-ppc64le"


def test_foreign_fixture_names_the_architecture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[Path, str, str]] = []

    def verify(tree: Path, *, baseline: str, arch: str) -> dict[str, Any]:
        seen.append((tree, baseline, arch))
        return {"arch": arch}

    monkeypatch.setattr(tcg_upload_boot, "verify", verify)
    tree, manifest = foreign_fixture(tmp_path, "longterm", "x86_64")
    assert tree == tmp_path / "longterm-x86_64"
    assert seen == [(tmp_path / "longterm-x86_64", "longterm", "x86_64")]
    assert manifest == {"arch": "x86_64"}


def test_foreign_fixture_turns_a_tool_rejection_into_an_invalid_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def verify(_tree: Path, *, baseline: str, arch: str) -> dict[str, Any]:
        raise subprocess.CalledProcessError(128, ["git", "status"])

    monkeypatch.setattr(tcg_upload_boot, "verify", verify)
    with pytest.raises(ValueError, match="git exited 128 checking longterm-x86_64"):
        foreign_fixture(tmp_path, "longterm", "x86_64")


def _manifest(arch: str) -> dict[str, Any]:
    return {
        "arch": arch,
        "source": {"commit": "c" * 40},
        "artifacts": {".config": "d" * 64},
        "toolchain": {"gcc": "gcc 15"},
        "build_id": "e" * 40,
        "release": "6.18.54",
    }


def test_bindings_bind_the_host_cell(tmp_path: Path) -> None:
    def fixture(root: Path, name: str, arch: str) -> tuple[Path, dict[str, Any]]:
        tree = root / f"{name}-{arch}"
        (tree / "arch/x86/boot").mkdir(parents=True, exist_ok=True)
        (tree / "arch/x86/boot/bzImage").write_bytes(b"kernel")
        return tree, _manifest(arch)

    image = tmp_path / "image.qcow2"
    image.write_bytes(b"image")
    common: dict[str, Any] = {
        "host_os": "ubuntu:26.04",
        "host_arch": "ppc64le",
        "matrix": "b" * 64,
        "staged": lambda _name: image,
        "fixture": fixture,
    }
    inputs = bindings("a" * 40, root=tmp_path, **common)
    entry = load_rootfs_catalog()["fedora-kdive-ready-44"]
    (context,) = inputs.cells.values()
    assert list(inputs.cells) == ["tcg-upload-boot/ppc64le/x86_64"]
    assert (context.host_arch, context.guest_arch, context.accelerator) == (
        "ppc64le",
        "x86_64",
        "tcg",
    )
    assert context.guest_os == f"{entry.distro}:{entry.version}"
    assert context.image_sha256 == hashlib.sha256(b"image").hexdigest()
    assert context.kernel_sha256 == hashlib.sha256(b"kernel").hexdigest()
    assert context.kernel_build_id == "e" * 40
    (unbuilt,) = bindings("a" * 40, root=None, **common).cells.values()
    assert unbuilt.kernel_build_id is None and unbuilt.kernel_sha256 is None


def _run(tmp_path: Path, host: str = "ppc64le") -> CellRun:
    return CellRun(_cell(host), EvidenceWriter(tmp_path / "evidence"))


def _stop(run: CellRun, tmp_path: Path) -> ScenarioStop:
    issuer = cast(OidcIssuer, object())
    with pytest.raises(ScenarioStop) as stop:
        asyncio.run(tcg_upload_boot.scenario(run, "http://stack", issuer, "db", tmp=tmp_path))
    assert stop.value.outcome is Outcome.BLOCKED
    return stop.value


def test_scenario_blocks_without_a_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FIXTURE_ROOT_ENV, raising=False)
    assert FIXTURE_ROOT_ENV in str(_stop(_run(tmp_path), tmp_path))
    monkeypatch.setenv(FIXTURE_ROOT_ENV, str(tmp_path))
    assert "longterm-x86_64" in str(_stop(_run(tmp_path), tmp_path))


@pytest.fixture
def verified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """A fixture root whose trees verify, an emulator on PATH and a strip that succeeds."""
    monkeypatch.setenv(FIXTURE_ROOT_ENV, str(tmp_path))
    monkeypatch.delenv("KDIVE_PPC64LE_BUNDLE", raising=False)
    monkeypatch.setattr(tcg_upload_boot, "verify", lambda _t, *, baseline, arch: _manifest(arch))
    monkeypatch.setattr(tcg_upload_boot, "require_guest_arch", lambda _arch: None)
    return monkeypatch


def test_scenario_blocks_on_a_ppc64le_bundle(tmp_path: Path, verified: pytest.MonkeyPatch) -> None:
    verified.setenv("KDIVE_PPC64LE_BUNDLE", str(tmp_path))
    assert "KDIVE_PPC64LE_BUNDLE" in str(_stop(_run(tmp_path, host="x86_64"), tmp_path))


def test_scenario_blocks_without_the_guest_emulator(
    tmp_path: Path, verified: pytest.MonkeyPatch
) -> None:
    def missing(_arch: str) -> None:
        pytest.skip("qemu-system-x86_64 not on PATH")

    verified.setattr(tcg_upload_boot, "require_guest_arch", missing)
    assert "qemu-system-x86_64" in str(_stop(_run(tmp_path), tmp_path))


def test_scenario_blocks_when_strip_rejects_the_module(
    tmp_path: Path, verified: pytest.MonkeyPatch
) -> None:
    argv: list[list[str]] = []

    def strip(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        argv.append(args)
        return subprocess.CompletedProcess(args, 1, b"", b"Unable to recognise the format")

    verified.setattr(tcg_upload_boot.subprocess, "run", strip)
    assert "binutils-multiarch" in str(_stop(_run(tmp_path), tmp_path))
    module = tmp_path / "longterm-x86_64" / "drivers/block/loop.ko"
    assert argv == [["strip", "--strip-debug", "-o", "/dev/null", str(module)]]


def test_scenario_blocks_without_a_host_strip(tmp_path: Path, verified: pytest.MonkeyPatch) -> None:
    def missing(*_args: object, **_kwargs: object) -> None:
        raise FileNotFoundError("strip")

    verified.setattr(tcg_upload_boot.subprocess, "run", missing)
    assert "FileNotFoundError" in str(_stop(_run(tmp_path), tmp_path))


def _deep_fake(calls: list[dict[str, object]]) -> object:
    async def deep_body(deep: CellRun, *_args: object, **kwargs: object) -> str:
        calls.append(kwargs)
        for name in _DEEP:
            deep.prove(name, {"deep": name})
        deep.observed |= {"kernel_sha256": "f" * 64, "kernel_build_id": "e" * 40}
        return "run"

    return deep_body


def _body(run: CellRun, tmp_path: Path) -> None:
    op = cast(LiveStackClient, object())
    entry = load_rootfs_catalog()["fedora-kdive-ready-44"]
    asyncio.run(
        tcg_upload_boot.tcg_body(
            run,
            op,
            "sys",
            [],
            entry=entry,
            tree=tmp_path,
            manifest=_manifest("x86_64"),
            tmp=tmp_path,
        )
    )


def test_tcg_body_proves_effect_and_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(tcg_upload_boot, "deep_body", _deep_fake(calls))
    monkeypatch.setattr(tcg_upload_boot, "domain_xml", lambda _s: "<domain type='qemu'/>")
    run = _run(tmp_path)
    _body(run, tmp_path)
    assert set(run.assertions) == {"effect", "terminal"}
    assert len(run.artifacts) == len(_DEEP)
    assert run.observed["accelerator"] == "tcg"
    (kwargs,) = calls
    assert kwargs["drain_deadline_s"] == TCG_PHASE_DEADLINE_S
    assert kwargs["installed_kernel"] is domain_kernel


def test_tcg_body_refuses_a_kvm_domain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tcg_upload_boot, "deep_body", _deep_fake([]))
    monkeypatch.setattr(tcg_upload_boot, "domain_xml", lambda _s: "<domain type='kvm'/>")
    run = _run(tmp_path)
    with pytest.raises(AssertionError, match="not TCG"):
        _body(run, tmp_path)
    assert "terminal" not in run.assertions


def test_scenario_runs_the_guest_image_with_the_tcg_provision(
    tmp_path: Path, verified: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}

    async def frame(_run: CellRun, *_args: object, **kwargs: object) -> None:
        seen.update(kwargs)

    ok = subprocess.CompletedProcess(["strip"], 0, b"", b"")
    verified.setattr(tcg_upload_boot.subprocess, "run", lambda *_a, **_k: ok)
    verified.setattr(tcg_upload_boot, "on_catalog_system", frame)
    issuer = cast(OidcIssuer, object())
    run = _run(tmp_path)
    asyncio.run(tcg_upload_boot.scenario(run, "http://stack", issuer, "db", tmp=tmp_path))
    assert seen["image"] == "fedora-kdive-ready-44"
    assert seen["provision"] is tcg_upload_boot.provision_tcg


def test_provision_tcg_waits_within_the_tcg_window(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[tuple[str, float]] = []

    class _Op:
        async def call_tool(self, name: str, **_args: object) -> ToolResponse:
            assert name == "systems.provision", f"unexpected call {name}"
            return ToolResponse.success("job", "queued", data={"system_id": "sys"})

    async def wait(_op: object, _phase: str, system_id: str, target: str, *, deadline_s: float):
        waits.append((f"{system_id}:{target}", deadline_s))

    monkeypatch.setattr(tcg_upload_boot, "await_system_state", wait)
    op = cast(LiveStackClient, _Op())
    assert asyncio.run(tcg_upload_boot.provision_tcg(op, "alloc", {})) == "sys"
    assert waits == [("sys:ready", TCG_PHASE_DEADLINE_S)]
