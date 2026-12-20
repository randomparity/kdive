"""Non-gated unit tests for shared live-stack spine contracts (ADR-0042/0045)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

import tests.integration.live_stack.spine as spine
from kdive.domain.capacity.state import JobState
from kdive.domain.errors import ErrorCategory
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs import worker as job_worker
from kdive.mcp.responses import JsonValue, ToolResponse
from tests.integration.live_stack.spine import (
    SpinePhaseError,
    await_system_state,
    drain_job,
    ok,
    phase,
)
from tests.integration.live_stack.spine_test_support import (
    _BOOT_CONFIG,
    _INITRD_CONFIG,
    _kernel_tree,
    _prebuilt_power_bundle,
)


class _FakeClient:
    def __init__(self, responses: list[ToolResponse]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def call_tool(self, name: str, **args: object) -> ToolResponse:
        self.calls.append((name, args))
        if not self._responses:
            raise AssertionError(f"unexpected {name} call with {args}")
        return self._responses.pop(0)


def _client(responses: list[ToolResponse]) -> _FakeClient:
    return _FakeClient(responses)


def _live_client(client: _FakeClient) -> Any:
    return cast(Any, client)


@pytest.mark.parametrize(
    ("arch", "boot_member", "make_arch"),
    [("x86_64", "arch/x86/boot/bzImage", "x86"), ("ppc64le", "vmlinux", "powerpc")],
)
def test_combined_kernel_tar_ignores_caller_kbuild_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    arch: str,
    boot_member: str,
    make_arch: str,
) -> None:
    kernel_src = tmp_path / "kernel"
    boot = kernel_src / boot_member
    boot.parent.mkdir(parents=True)
    boot.write_bytes(b"built")
    for name, value in {
        "ARCH": "wrong",
        "INSTALL_MOD_STRIP": "wrong",
        "CROSS_COMPILE": "wrong-",
        "KBUILD_OUTPUT": "wrong",
        "INSTALL_MOD_DIR": "wrong",
    }.items():
        monkeypatch.setenv(name, value)
    calls: list[tuple[list[str], dict[str, str] | None]] = []

    def record(command: list[str], *, check: bool, env: dict[str, str] | None = None) -> None:
        assert check
        calls.append((command, env))

    monkeypatch.setattr(spine.subprocess, "run", record)
    spine.combined_kernel_tar(kernel_src, tmp_path, arch=arch)
    make_command, make_env = next((cmd, env) for cmd, env in calls if cmd[0] == "make")
    assert f"ARCH={make_arch}" in make_command
    assert make_env == {
        name: value
        for name, value in os.environ.items()
        if name in {"PATH", "HOME", "LANG", "LANGUAGE"} or name.startswith("LC_")
    }


@pytest.mark.parametrize("missing", ["VIRTIO_PCI", "VIRTIO_BLK", "EXT4_FS"])
def test_spine_config_refuses_missing_built_in(tmp_path: Path, missing: str) -> None:
    config = _BOOT_CONFIG.replace(f"CONFIG_{missing}=y".encode(), f"CONFIG_{missing}=m".encode())
    (tmp_path / ".config").write_bytes(config)

    with pytest.raises(SpinePhaseError, match=f"CONFIG_{missing}=y"):
        spine.check_spine_kernel_config(tmp_path, "ppc64le", "upload-build")


def test_spine_config_refuses_missing_config(tmp_path: Path) -> None:
    with pytest.raises(SpinePhaseError, match=r"\.config"):
        spine.check_spine_kernel_config(tmp_path, "x86_64", "upload-build")


def test_spine_config_scopes_filesystem_to_guest(tmp_path: Path) -> None:
    (tmp_path / ".config").write_bytes(
        b"CONFIG_VIRTIO_PCI=y\nCONFIG_VIRTIO_BLK=y\nCONFIG_XFS_FS=y\n"
    )
    assert spine.check_spine_kernel_config(tmp_path, "x86_64", "upload-build")
    with pytest.raises(SpinePhaseError, match="CONFIG_EXT4_FS=y"):
        spine.check_spine_kernel_config(tmp_path, "x86_64", "upload-build", root_fs="ext4")
    with pytest.raises(SpinePhaseError, match="CONFIG_EXT4_FS=y"):
        spine.check_spine_kernel_config(tmp_path, "ppc64le", "upload-build")


def test_spine_config_names_btrfs_for_btrfs_root(tmp_path: Path) -> None:
    config = tmp_path / ".config"
    config.write_bytes(b"CONFIG_VIRTIO_PCI=y\nCONFIG_VIRTIO_BLK=y\nCONFIG_EXT4_FS=y\n")
    with pytest.raises(SpinePhaseError, match="CONFIG_BTRFS_FS=y"):
        spine.check_spine_kernel_config(tmp_path, "x86_64", "upload-build", root_fs="btrfs")
    config.write_bytes(b"CONFIG_VIRTIO_PCI=y\nCONFIG_VIRTIO_BLK=y\nCONFIG_BTRFS_FS=y\n")
    assert spine.check_spine_kernel_config(tmp_path, "x86_64", "upload-build", root_fs="btrfs")
    with pytest.raises(SpinePhaseError, match="unsupported guest root filesystem"):
        spine.check_spine_kernel_config(tmp_path, "x86_64", "upload-build", root_fs="zfs")


def test_spine_config_network_module_route_is_caller_scoped(tmp_path: Path) -> None:
    config = tmp_path / ".config"
    config.write_bytes(_BOOT_CONFIG)
    assert spine.check_spine_kernel_config(tmp_path, "x86_64", "upload-build")
    with pytest.raises(SpinePhaseError, match="CONFIG_VIRTIO_NET"):
        spine.check_spine_kernel_config(tmp_path, "x86_64", "upload-build", require_network=True)
    config.write_bytes(_BOOT_CONFIG + b"CONFIG_VIRTIO_NET=m\n")
    assert spine.check_spine_kernel_config(tmp_path, "x86_64", "upload-build", require_network=True)


def test_spine_config_live_debug_requires_dwarf_not_btf(tmp_path: Path) -> None:
    config = tmp_path / ".config"
    config.write_bytes(_BOOT_CONFIG + b"CONFIG_DEBUG_INFO_BTF=y\n")
    with pytest.raises(
        SpinePhaseError, match="CONFIG_DEBUG_INFO_DWARF4=y or CONFIG_DEBUG_INFO_DWARF5=y"
    ):
        spine.check_spine_kernel_config(tmp_path, "x86_64", "upload-build", require_live_debug=True)

    config.write_bytes(_BOOT_CONFIG + b"CONFIG_DEBUG_INFO_DWARF5=y\n")
    assert spine.check_spine_kernel_config(
        tmp_path, "x86_64", "upload-build", require_live_debug=True
    )


@pytest.mark.parametrize("arch,required", [("x86_64", "FW_CFG_SYSFS"), ("ppc64le", "CRASH_DUMP")])
def test_spine_config_kdump_respects_arch(tmp_path: Path, arch: str, required: str) -> None:
    (tmp_path / ".config").write_bytes(
        _BOOT_CONFIG
        + b"CONFIG_KEXEC_FILE=y\nCONFIG_CRASH_DUMP=y\nCONFIG_PROC_VMCORE=y\n"
        + b"CONFIG_RELOCATABLE=y\n"
        if arch == "x86_64"
        else _BOOT_CONFIG + b"CONFIG_KEXEC_FILE=y\nCONFIG_PROC_VMCORE=y\nCONFIG_RELOCATABLE=y\n"
    )
    with pytest.raises(SpinePhaseError, match=f"CONFIG_{required}"):
        spine.check_spine_kernel_config(tmp_path, arch, "upload-build", require_kdump=True)


def test_spine_upload_rejects_config_before_staging_or_upload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".config").write_bytes(b"CONFIG_VIRTIO_PCI=m\n")
    monkeypatch.setenv(spine.KERNEL_TREE_ENV, str(tmp_path))
    monkeypatch.setattr(
        spine, "accepted_run_upload_names", lambda _contract: ["kernel", "effective_config"]
    )
    stage = Mock(side_effect=AssertionError("staging reached"))
    monkeypatch.setattr(spine, "combined_kernel_tar", stage)
    client = SimpleNamespace(
        read_text_resource=AsyncMock(return_value="{}"),
        call_tool=AsyncMock(side_effect=AssertionError("upload reached")),
    )

    with pytest.raises(SpinePhaseError, match="CONFIG_VIRTIO_PCI=y"):
        asyncio.run(spine.build_and_upload_kernel(cast(Any, client), run_id="run-1", arch="x86_64"))
    (tmp_path / ".config").write_bytes(_BOOT_CONFIG + b"CONFIG_VIRTIO_NET=y\n")
    with pytest.raises(
        SpinePhaseError, match="CONFIG_DEBUG_INFO_DWARF4=y or CONFIG_DEBUG_INFO_DWARF5=y"
    ):
        asyncio.run(
            spine.build_and_upload_kernel(
                cast(Any, client), run_id="run-1", arch="x86_64", require_live_debug=True
            )
        )
    with pytest.raises(SpinePhaseError, match="CONFIG_KEXEC"):
        asyncio.run(
            spine.build_and_upload_kernel(
                cast(Any, client), run_id="run-1", arch="x86_64", require_kdump=True
            )
        )
    stage.assert_not_called()
    client.call_tool.assert_not_called()


def test_spine_upload_requires_the_caller_to_name_the_arch() -> None:
    # #3904: an x86_64 default uploaded a ppc64le fixture tree as x86_64; no caller may omit it.
    client = SimpleNamespace(read_text_resource=AsyncMock(side_effect=AssertionError("read")))
    with pytest.raises(TypeError, match="'arch'"):
        asyncio.run(
            spine.build_and_upload_kernel(  # ty: ignore[missing-argument] - the arch contract.
                cast(Any, client), run_id="run-1"
            )
        )
    client.read_text_resource.assert_not_called()


def _upload_item(name: str) -> ToolResponse:
    return ToolResponse.success(name, "pending", data={"name": name})


@pytest.mark.parametrize("retain", [False, True])
def test_spine_upload_sends_the_tree_config_as_effective_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, retain: bool
) -> None:
    # #2762: the spine uploads its own .config, so runs.complete_build's config advisories run on
    # the live path instead of failing open on an absent config.
    config = _BOOT_CONFIG + b"CONFIG_VIRTIO_NET=y\n"
    (tmp_path / ".config").write_bytes(config)
    kernel_tar = tmp_path / "kernel.tar"
    kernel_tar.write_bytes(b"tar")
    (tmp_path / "vmlinux").write_bytes(b"debug")
    monkeypatch.setenv(spine.KERNEL_TREE_ENV, str(tmp_path))
    monkeypatch.setattr(
        spine, "accepted_run_upload_names", lambda _c: ["kernel", "effective_config", "vmlinux"]
    )
    monkeypatch.setattr(spine, "combined_kernel_tar", lambda *_a, **_k: kernel_tar)
    monkeypatch.setattr(spine, "elf_build_id", lambda _p: "abcdef")
    calls: list[tuple[str, dict[str, object]]] = []

    async def _scalar(client: object, name: str, **args: object) -> ToolResponse:
        calls.append((name, args))
        if name == "artifacts.create_run_upload":
            items = [_upload_item(name) for name in ("kernel", "effective_config", "vmlinux")]
            return ToolResponse.collection("run-1", "pending", items)
        return ToolResponse.success("run-1", "succeeded")

    put: dict[str, bytes] = {}

    async def _put(item: ToolResponse, path: Path) -> None:
        put[str(item.data["name"])] = path.read_bytes()

    monkeypatch.setattr(spine, "scalar", _scalar)
    monkeypatch.setattr(spine, "put_presigned", _put)
    client = SimpleNamespace(read_text_resource=AsyncMock(return_value="{}"))

    if retain:
        monkeypatch.setenv(spine.KERNEL_TREE_ENV, "/absent")
        asyncio.run(
            spine.build_and_upload_kernel(
                cast(Any, client),
                run_id="run-1",
                arch="x86_64",
                kernel_tree=tmp_path,
                evidence_dir=tmp_path / "evidence",
                with_vmlinux=True,
            )
        )
        evidence = json.loads((tmp_path / "evidence/upload.json").read_text())
        assert evidence["build_id"] == "abcdef"
        assert evidence["result"]["status"] == "succeeded"
        assert {a["name"] for a in evidence["artifacts"]} == {
            "kernel",
            "effective_config",
            "vmlinux",
        }
        assert put["vmlinux"] == b"debug"
    else:
        asyncio.run(spine.build_and_upload_kernel(cast(Any, client), run_id="run-1", arch="x86_64"))

    decls = cast(list[dict[str, object]], calls[0][1]["artifacts"])
    by_name = {d["name"]: d for d in decls}
    assert by_name["effective_config"]["size_bytes"] == len(config)
    assert put["effective_config"] == config
    assert calls[-1][0] == "runs.complete_build"


def test_spine_upload_requires_the_contract_to_accept_effective_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".config").write_bytes(_BOOT_CONFIG)
    monkeypatch.setenv(spine.KERNEL_TREE_ENV, str(tmp_path))
    monkeypatch.setattr(spine, "accepted_run_upload_names", lambda _c: ["kernel"])
    client = SimpleNamespace(read_text_resource=AsyncMock(return_value="{}"))
    with pytest.raises(SpinePhaseError, match="effective_config"):
        asyncio.run(spine.build_and_upload_kernel(cast(Any, client), run_id="run-1", arch="x86_64"))


def test_spine_initrd_runs_dracut_without_host_etc_config_or_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tree = _kernel_tree(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("DRACUT_INSTALL", "wrong")
    monkeypatch.setattr(spine.shutil, "which", lambda name: f"/usr/bin/{name}")
    calls: list[tuple[list[str], dict[str, str] | None]] = []

    def record(command: list[str], *, check: bool, env: dict[str, str] | None = None) -> None:
        assert check
        assert not any((scratch / "dracut.conf.d").iterdir())
        calls.append((command, env))

    monkeypatch.setattr(spine.subprocess, "run", record)

    initrd = spine.spine_initrd(tree, scratch, "upload-build")

    assert initrd == scratch / "initrd"
    assert "DRACUT_INSTALL" not in cast(dict[str, str], calls[0][1])
    assert calls == [
        (
            [
                "dracut",
                "--conf",
                "/dev/null",
                "--confdir",
                str(scratch / "dracut.conf.d"),
                "--no-kernel",
                "--no-hostonly",
                "--no-hostonly-cmdline",
                "--no-early-microcode",
                "--kver",
                "7.1.0-spine",
                "--modules",
                "base rootfs-block udev-rules systemd systemd-initrd dracut-systemd fs-lib",
                "--gzip",
                "--force",
                "--tmpdir",
                str(scratch),
                str(scratch / "initrd"),
            ],
            {
                name: value
                for name, value in os.environ.items()
                if name in {"PATH", "HOME", "LANG", "LANGUAGE"} or name.startswith("LC_")
            },
        )
    ]


def test_spine_initrd_requires_dracut(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(spine.shutil, "which", lambda _name: None)
    monkeypatch.setattr(spine.subprocess, "run", Mock(side_effect=AssertionError("ran")))
    with pytest.raises(SpinePhaseError, match="install the dracut package"):
        spine.spine_initrd(_kernel_tree(tmp_path), tmp_path, "upload-build")


def test_spine_initrd_names_the_phase_when_dracut_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(spine.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        spine.subprocess,
        "run",
        Mock(side_effect=spine.subprocess.CalledProcessError(1, ["dracut"])),
    )
    with pytest.raises(SpinePhaseError, match="phase 'upload-build' failed: dracut exited 1"):
        spine.spine_initrd(_kernel_tree(tmp_path), tmp_path, "upload-build")


def test_spine_initrd_requires_the_kernel_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tree = _kernel_tree(tmp_path)
    (tree / "include/config/kernel.release").unlink()
    monkeypatch.setattr(spine.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(spine.subprocess, "run", Mock(side_effect=AssertionError("ran")))
    with pytest.raises(SpinePhaseError, match=r"include/config/kernel\.release"):
        spine.spine_initrd(tree, tmp_path, "upload-build")


@pytest.mark.parametrize("missing", ["BLK_DEV_INITRD", "RD_GZIP"])
def test_spine_config_initrd_requires_gzip_initramfs_support(tmp_path: Path, missing: str) -> None:
    present = {"BLK_DEV_INITRD", "RD_GZIP"} - {missing}
    (tmp_path / ".config").write_bytes(
        _BOOT_CONFIG + b"".join(f"CONFIG_{symbol}=y\n".encode() for symbol in present)
    )
    assert spine.check_spine_kernel_config(tmp_path, "x86_64", "upload-build")
    with pytest.raises(SpinePhaseError, match=f"CONFIG_{missing}=y"):
        spine.check_spine_kernel_config(tmp_path, "x86_64", "upload-build", require_initrd=True)


def _fake_upload(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    accepted: tuple[str, ...] = ("kernel", "effective_config", "initrd"),
    returned: tuple[str, ...] = ("kernel", "effective_config", "initrd"),
) -> tuple[list[tuple[str, dict[str, object]]], dict[str, bytes], Mock]:
    kernel_tar = tmp_path / "kernel.tar"
    kernel_tar.write_bytes(b"tar")

    def initrd(_tree: Path, dest_dir: Path, _phase: str) -> Path:
        built = dest_dir / "initrd"
        built.write_bytes(b"\x1f\x8binitrd")
        return built

    build_initrd = Mock(side_effect=initrd)
    monkeypatch.setattr(spine, "accepted_run_upload_names", lambda _c: list(accepted))
    monkeypatch.setattr(spine, "combined_kernel_tar", lambda *_a, **_k: kernel_tar)
    monkeypatch.setattr(spine, "spine_initrd", build_initrd)
    monkeypatch.setattr(spine.platform, "machine", lambda: "x86_64")
    calls: list[tuple[str, dict[str, object]]] = []
    put: dict[str, bytes] = {}

    async def _scalar(client: object, name: str, **args: object) -> ToolResponse:
        calls.append((name, args))
        if name == "artifacts.create_run_upload":
            return ToolResponse.collection(
                "run-1", "pending", [_upload_item(item) for item in returned]
            )
        return ToolResponse.success("run-1", "succeeded")

    async def _put(item: ToolResponse, path: Path) -> None:
        put[str(item.data["name"])] = path.read_bytes()

    monkeypatch.setattr(spine, "scalar", _scalar)
    monkeypatch.setattr(spine, "put_presigned", _put)
    return calls, put, build_initrd


def test_spine_upload_with_initrd_declares_and_puts_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tree = _kernel_tree(tmp_path, _INITRD_CONFIG)
    calls, put, build_initrd = _fake_upload(monkeypatch, tmp_path)
    client = SimpleNamespace(read_text_resource=AsyncMock(return_value="{}"))

    asyncio.run(
        spine.build_and_upload_kernel(
            cast(Any, client),
            run_id="run-1",
            arch="x86_64",
            kernel_tree=tree,
            evidence_dir=tmp_path / "evidence",
            with_initrd=True,
        )
    )

    build_initrd.assert_called_once_with(tree, tmp_path / "evidence", "upload-build")
    decls = cast(list[dict[str, object]], calls[0][1]["artifacts"])
    initrd = next(decl for decl in decls if decl["name"] == "initrd")
    assert initrd["size_bytes"] == len(b"\x1f\x8binitrd")
    assert initrd["sha256"] == spine.sha256_b64(tmp_path / "evidence/initrd")
    assert put["initrd"] == b"\x1f\x8binitrd"
    assert calls[-1] == ("runs.complete_build", {"run_id": "run-1"})
    evidence = json.loads((tmp_path / "evidence/upload.json").read_text())
    assert "initrd" in {artifact["name"] for artifact in evidence["artifacts"]}


def test_spine_upload_without_initrd_builds_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tree = _kernel_tree(tmp_path)
    calls, put, build_initrd = _fake_upload(monkeypatch, tmp_path)
    client = SimpleNamespace(read_text_resource=AsyncMock(return_value="{}"))

    asyncio.run(
        spine.build_and_upload_kernel(
            cast(Any, client), run_id="run-1", arch="x86_64", kernel_tree=tree
        )
    )

    build_initrd.assert_not_called()
    decls = cast(list[dict[str, object]], calls[0][1]["artifacts"])
    assert [decl["name"] for decl in decls] == ["kernel", "effective_config"]
    assert "initrd" not in put


@pytest.mark.parametrize(
    ("accepted", "returned", "arch", "config", "message"),
    [
        (
            ("kernel", "effective_config"),
            ("kernel", "effective_config"),
            "x86_64",
            _INITRD_CONFIG,
            "accepts no 'initrd'",
        ),
        (
            ("kernel", "effective_config", "initrd"),
            ("kernel", "effective_config"),
            "x86_64",
            _INITRD_CONFIG,
            "returned no 'initrd' item",
        ),
        (
            ("kernel", "effective_config", "initrd"),
            ("kernel", "effective_config", "initrd"),
            "ppc64le",
            _INITRD_CONFIG,
            "build the ppc64le initrd on a ppc64le host",
        ),
        (
            ("kernel", "effective_config", "initrd"),
            ("kernel", "effective_config", "initrd"),
            "x86_64",
            _BOOT_CONFIG,
            "CONFIG_BLK_DEV_INITRD=y",
        ),
    ],
    ids=["contract", "upload-item", "foreign-arch", "config"],
)
def test_spine_upload_with_initrd_refuses(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    accepted: tuple[str, ...],
    returned: tuple[str, ...],
    arch: str,
    config: bytes,
    message: str,
) -> None:
    tree = _kernel_tree(tmp_path, config)
    calls, _put, _build = _fake_upload(monkeypatch, tmp_path, accepted=accepted, returned=returned)
    client = SimpleNamespace(read_text_resource=AsyncMock(return_value="{}"))

    with pytest.raises(SpinePhaseError, match=message):
        asyncio.run(
            spine.build_and_upload_kernel(
                cast(Any, client), run_id="run-1", arch=arch, kernel_tree=tree, with_initrd=True
            )
        )
    assert "runs.complete_build" not in [name for name, _ in calls]


def test_spine_prebuilt_power_upload_without_native_builders(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tree = _kernel_tree(tmp_path, _INITRD_CONFIG)
    (tree / "vmlinux").write_bytes(b"\x7fELFpower-boot")
    names = ("kernel", "effective_config", "vmlinux", "initrd")
    calls, put, dracut = _fake_upload(monkeypatch, tmp_path, accepted=names, returned=names)
    native_tar = Mock(side_effect=AssertionError("must not build on foreign controller"))
    monkeypatch.setattr(spine, "combined_kernel_tar", native_tar)
    bundle = _prebuilt_power_bundle(monkeypatch, tmp_path)
    client = SimpleNamespace(read_text_resource=AsyncMock(return_value="{}"))
    evidence = tmp_path / "evidence"
    asyncio.run(
        spine.build_and_upload_kernel(
            cast(Any, client),
            run_id="run-1",
            arch="ppc64le",
            kernel_tree=tree,
            with_initrd=True,
            with_vmlinux=True,
            evidence_dir=evidence,
        )
    )
    native_tar.assert_not_called()
    dracut.assert_not_called()
    assert put == {
        "kernel": (bundle / "kernel.tar.gz").read_bytes(),
        "initrd": (bundle / "initrd.img").read_bytes(),
        "vmlinux": b"\x7fELFpower-boot",
        "effective_config": _INITRD_CONFIG,
    }
    assert calls[-1] == ("runs.complete_build", {"run_id": "run-1", "build_id": "ab1234"})
    assert json.loads((evidence / "upload.json").read_text())["build_id"] == "ab1234"


@pytest.mark.parametrize(
    "fault",
    [
        "missing-tar",
        "missing-initrd",
        "empty-initrd",
        "bad-initrd",
        "bad-tar",
        "missing-vmlinux",
        "mismatched-build-id",
        "mismatched-release",
        "missing-boot",
    ],
)
def test_spine_prebuilt_power_refuses_before_upload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fault: str
) -> None:
    tree = _kernel_tree(tmp_path, _INITRD_CONFIG)
    (tree / "vmlinux").write_bytes(b"\x7fELFpower-boot")
    calls, put, dracut = _fake_upload(monkeypatch, tmp_path)
    bundle = _prebuilt_power_bundle(monkeypatch, tmp_path)
    if fault == "missing-tar":
        (bundle / "kernel.tar.gz").unlink()
    elif fault == "missing-initrd":
        (bundle / "initrd.img").unlink()
    elif fault in {"empty-initrd", "bad-initrd"}:
        (bundle / "initrd.img").write_bytes(b"" if fault == "empty-initrd" else b"not-gzip")
    elif fault == "bad-tar":
        (bundle / "kernel.tar.gz").write_bytes(b"not-a-tar")
    elif fault == "missing-vmlinux":
        (tree / "vmlinux").unlink()
    elif fault == "mismatched-build-id":
        (tree / "vmlinux").write_bytes(b"another-kernel")
    elif fault == "mismatched-release":
        (tree / "include/config/kernel.release").write_text("wrong-release")
    elif fault == "missing-boot":
        with tarfile.open(bundle / "kernel.tar.gz", "w:gz"):
            pass
    client = SimpleNamespace(read_text_resource=AsyncMock(return_value="{}"))
    with pytest.raises(SpinePhaseError, match="prebuilt ppc64le bundle"):
        asyncio.run(
            spine.build_and_upload_kernel(
                cast(Any, client),
                run_id="run-1",
                arch="ppc64le",
                kernel_tree=tree,
                with_initrd=True,
            )
        )
    assert calls == []
    assert put == {}
    dracut.assert_not_called()


def _job(status: str, *, category: ErrorCategory | None = None) -> ToolResponse:
    return ToolResponse(
        object_id="job-1",
        status=status,
        error_category=category.value if category else None,
    )


@pytest.mark.parametrize(
    ("arch", "boot_member", "make_arch"),
    [("x86_64", "arch/x86/boot/bzImage", "x86"), ("ppc64le", "vmlinux", "powerpc")],
)
def test_combined_kernel_tar_strips_staged_modules(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    arch: str,
    boot_member: str,
    make_arch: str,
) -> None:
    kernel_src = tmp_path / "kernel-src"
    boot = kernel_src / boot_member
    boot.parent.mkdir(parents=True, exist_ok=True)
    boot.write_bytes(b"built")
    calls: list[list[str]] = []

    def record(cmd: list[str], *, check: bool, env: dict[str, str] | None = None) -> None:
        assert check
        if cmd[0] == "make":
            assert env is not None
        calls.append(cmd)

    monkeypatch.setattr(spine.subprocess, "run", record)
    spine.combined_kernel_tar(kernel_src, tmp_path, arch=arch)
    make_calls = [cmd for cmd in calls if cmd[0] == "make"]
    assert make_calls == [
        [
            "make",
            "-C",
            str(kernel_src),
            "modules_install",
            f"INSTALL_MOD_PATH={tmp_path / 'modstage'}",
            f"ARCH={make_arch}",
            "INSTALL_MOD_STRIP=1",
        ]
    ]


def _system(status: str, *, category: ErrorCategory | None = None) -> ToolResponse:
    return ToolResponse(
        object_id="system-1",
        status=status,
        error_category=category.value if category else None,
    )


def test_full_artifact_text_nests_request_and_pages() -> None:
    client = _client(
        [
            ToolResponse.success(
                "artifact-1",
                "ready",
                data={"content": "first", "content_truncated": True, "next_offset": 5},
            ),
            ToolResponse.success(
                "artifact-1",
                "ready",
                data={"content": "second", "content_truncated": False},
            ),
        ]
    )

    result = asyncio.run(
        spine.full_artifact_text(_live_client(client), "artifact-1", "read-artifact")
    )

    assert result == "firstsecond"
    assert client.calls == [
        (
            "artifacts.get",
            {"request": {"artifact_id": "artifact-1", "byte_offset": 0}},
        ),
        (
            "artifacts.get",
            {"request": {"artifact_id": "artifact-1", "byte_offset": 5}},
        ),
    ]


def _console_part(artifact_id: str, index: int) -> ToolResponse:
    return ToolResponse.success(
        artifact_id,
        "ready",
        refs={"object": f"local/systems/system-1/console-part-1-{index:06d}"},
    )


def _artifact_listing(*parts: ToolResponse) -> ToolResponse:
    return ToolResponse.collection("system-1", "ready", list(parts))


def _artifact_content(artifact_id: str, content: str) -> ToolResponse:
    return ToolResponse.success(
        artifact_id,
        "ready",
        data={"content": content, "content_truncated": False, "size_bytes": len(content.encode())},
    )


def test_poll_skips_new_console_part_without_marker_and_returns_later_match() -> None:
    marker = "proof-marker"
    client = _client(
        [
            _artifact_listing(_console_part("early", 1), _console_part("old", 0)),
            _artifact_content("early", "boot output only"),
            _artifact_listing(
                _console_part("early", 1),
                _console_part("later", 2),
                _console_part("old", 0),
            ),
            _artifact_content("later", f"prefix {marker} suffix"),
        ]
    )

    result = asyncio.run(
        spine.poll_for_new_console_part(
            _live_client(client),
            "system-1",
            {"old"},
            marker,
            deadline_s=1.0,
            interval_s=0.0,
        )
    )

    assert result == ("later", f"prefix {marker} suffix")
    assert client.calls == [
        ("artifacts.list", {"system_id": "system-1"}),
        (
            "artifacts.get",
            {"request": {"artifact_id": "early", "byte_offset": 0}},
        ),
        ("artifacts.list", {"system_id": "system-1"}),
        (
            "artifacts.get",
            {"request": {"artifact_id": "later", "byte_offset": 0}},
        ),
    ]


def test_poll_times_out_after_inspecting_each_immutable_part_once() -> None:
    client = _client(
        [
            _artifact_listing(_console_part("early", 1), _console_part("old", 0)),
            _artifact_content("early", "boot output only"),
        ]
    )

    with pytest.raises(
        SpinePhaseError,
        match=r"no marker-bearing console-part artifacts within 0s .*inspected=1",
    ):
        asyncio.run(
            spine.poll_for_new_console_part(
                _live_client(client),
                "system-1",
                {"old"},
                "proof-marker",
                deadline_s=0.0,
                interval_s=0.0,
            )
        )

    assert [call for call in client.calls if call[0] == "artifacts.get"] == [
        (
            "artifacts.get",
            {"request": {"artifact_id": "early", "byte_offset": 0}},
        )
    ]


def test_record_provision_evidence_target_creates_private_exact_record(tmp_path: Path) -> None:
    target = tmp_path / "provision-target"

    spine.record_provision_evidence_target(
        target,
        "11111111-1111-1111-1111-111111111111",
        "22222222-2222-2222-2222-222222222222",
    )

    assert target.read_text() == (
        "11111111-1111-1111-1111-111111111111\t22222222-2222-2222-2222-222222222222\n"
    )
    assert os.stat(target).st_mode & 0o777 == 0o600


def test_record_provision_evidence_target_normalizes_restrictive_umask(tmp_path: Path) -> None:
    target = tmp_path / "provision-target"
    previous_umask = os.umask(0o777)
    try:
        spine.record_provision_evidence_target(
            target,
            "11111111-1111-1111-1111-111111111111",
            "22222222-2222-2222-2222-222222222222",
        )
    finally:
        os.umask(previous_umask)

    assert os.stat(target).st_mode & 0o777 == 0o600
    assert target.read_text() == (
        "11111111-1111-1111-1111-111111111111\t22222222-2222-2222-2222-222222222222\n"
    )


def test_record_provision_evidence_target_refuses_existing_target(tmp_path: Path) -> None:
    target = tmp_path / "provision-target"
    target.write_text("first")

    with pytest.raises(FileExistsError):
        spine.record_provision_evidence_target(
            target,
            "11111111-1111-1111-1111-111111111111",
            "22222222-2222-2222-2222-222222222222",
        )

    assert target.read_text() == "first"


_PAYLOAD_SENTINEL = "PAYLOAD_SENTINEL"
_AUTHORIZING_SENTINEL = "AUTHORIZING_SENTINEL"


def _claimed_job(kind: JobKind) -> Job:
    enqueued_at = datetime(2026, 8, 26, 12, 0, tzinfo=UTC)
    return Job.model_construct(
        id=UUID("11111111-1111-1111-1111-111111111111"),
        created_at=enqueued_at,
        updated_at=enqueued_at,
        kind=kind,
        dispatch_lane="persisted-provision-lane",
        payload={"system_id": _PAYLOAD_SENTINEL},
        state=JobState.RUNNING,
        attempt=3,
        max_attempts=5,
        worker_id="fixed-worker-1",
        heartbeat_at=enqueued_at - timedelta(seconds=2),
        authorizing={
            "principal": _AUTHORIZING_SENTINEL,
            "agent_session": None,
            "project": _AUTHORIZING_SENTINEL,
        },
        dedup_key="provision",
    )


class _WorkerConnection:
    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *_args: object) -> None:
        return None


class _WorkerPool:
    max_size = 8

    def connection(self) -> _WorkerConnection:
        return _WorkerConnection()


def _contract_worker(
    *, telemetry: object | None = None, pool: object | None = None
) -> job_worker.Worker:
    registry = SimpleNamespace(get=lambda _kind: object())
    return job_worker.Worker(
        cast(Any, pool if pool is not None else _WorkerPool()),
        cast(Any, registry),
        worker_id="fixed-worker-1",
        incarnation_credential=cast(Any, object()),
        secret_registry=cast(Any, object()),
        config=job_worker.WorkerConfig(telemetry=cast(Any, telemetry)),
    )


def test_worker_lanes_publish_exact_startup_record(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="kdive.jobs.worker"):
        _contract_worker()

    messages = [record.getMessage() for record in caplog.records]
    assert "worker fixed-worker-1 accepting dispatch lanes: default,state-fenced" in messages


def test_worker_claim_captures_dequeue_record_before_mutation(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provision = _claimed_job(JobKind.PROVISION)

    class _CommittedConnection(_WorkerConnection):
        async def __aexit__(self, *_args: object) -> None:
            provision.heartbeat_at = datetime(2026, 8, 26, 12, 30, tzinfo=UTC)
            logging.getLogger("kdive.jobs.worker").info("claim transaction committed")

    class _CommittedPool(_WorkerPool):
        def connection(self) -> _WorkerConnection:
            return _CommittedConnection()

    jobs = [provision, _claimed_job(JobKind.INSTALL)]
    claimed_lanes: list[tuple[str, ...]] = []

    async def queue_is_running(_conn: object) -> bool:
        return False

    async def dequeue(_conn: object, _worker_id: str, **kwargs: object) -> Job | None:
        claimed_lanes.append(cast(tuple[str, ...], kwargs["accepted_lanes"]))
        return jobs.pop(0)

    monkeypatch.setattr(job_worker.queue, "is_queue_paused", queue_is_running)
    monkeypatch.setattr(job_worker.queue, "dequeue", dequeue)

    async def skip_dispatch(_job: Job, _handler: object) -> None:
        return None

    worker = _contract_worker(pool=_CommittedPool())
    monkeypatch.setattr(worker, "_dispatch", skip_dispatch)
    caplog.clear()

    async def run_claims() -> None:
        await worker.run_once("claim-loop-lane")
        await worker.run_once("claim-loop-lane")

    with caplog.at_level(logging.INFO, logger="kdive.jobs.worker"):
        asyncio.run(run_claims())

    messages = [
        record.getMessage()
        for record in caplog.records
        if "claimed provision" in record.getMessage()
    ]
    assert claimed_lanes == [("claim-loop-lane",), ("claim-loop-lane",)]
    assert provision.heartbeat_at == datetime(2026, 8, 26, 12, 30, tzinfo=UTC)
    assert messages == [
        "worker fixed-worker-1 claimed provision job "
        "11111111-1111-1111-1111-111111111111 lane=persisted-provision-lane attempt=3 "
        "enqueued_at=2026-08-26T12:00:00+00:00 claim_at=2026-08-26T11:59:58+00:00 "
        "queue_delay_s=0.000000"
    ]
    rendered = "\n".join(record.getMessage() for record in caplog.records)
    assert _PAYLOAD_SENTINEL not in rendered
    assert _AUTHORIZING_SENTINEL not in rendered
    rendered_messages = [record.getMessage() for record in caplog.records]
    assert rendered_messages.index("claim transaction committed") < rendered_messages.index(
        messages[0]
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("created_at", None, id="missing-enqueued-at"),
        pytest.param("heartbeat_at", None, id="missing-claim-at"),
        pytest.param("created_at", datetime(2026, 8, 26, 12), id="naive-enqueued-at"),
        pytest.param("heartbeat_at", datetime(2026, 8, 26, 12), id="naive-claim-at"),
    ],
)
def test_worker_claim_rejects_non_authoritative_timestamps_before_commit(
    field: str,
    value: datetime | None,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provision = _claimed_job(JobKind.PROVISION)
    object.__setattr__(provision, field, value)
    transaction_failed: list[bool] = []

    class _FailClosedConnection(_WorkerConnection):
        async def __aexit__(self, *args: object) -> None:
            transaction_failed.append(args[0] is ValueError)

    class _FailClosedPool(_WorkerPool):
        def connection(self) -> _WorkerConnection:
            return _FailClosedConnection()

    async def queue_is_running(_conn: object) -> bool:
        return False

    async def dequeue(_conn: object, _worker_id: str, **_kwargs: object) -> Job:
        return provision

    monkeypatch.setattr(job_worker.queue, "is_queue_paused", queue_is_running)
    monkeypatch.setattr(job_worker.queue, "dequeue", dequeue)
    worker = _contract_worker(pool=_FailClosedPool())
    caplog.clear()

    with (
        caplog.at_level(logging.INFO, logger="kdive.jobs.worker"),
        pytest.raises(ValueError, match="timezone-aware"),
    ):
        asyncio.run(worker.run_once("claim-loop-lane"))

    assert transaction_failed == [True]
    assert not [record for record in caplog.records if "claimed provision" in record.getMessage()]


def test_worker_claim_is_not_logged_when_queue_depth_rolls_back_transaction(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provision = _claimed_job(JobKind.PROVISION)

    async def queue_is_running(_conn: object) -> bool:
        return False

    async def dequeue(_conn: object, _worker_id: str, **_kwargs: object) -> Job:
        return provision

    async def count_claimable(_conn: object, **_kwargs: object) -> int:
        raise RuntimeError("telemetry depth query failed")

    telemetry = SimpleNamespace(
        enabled=True,
        observe_queue_depth=lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(job_worker.queue, "is_queue_paused", queue_is_running)
    monkeypatch.setattr(job_worker.queue, "dequeue", dequeue)
    monkeypatch.setattr(job_worker.queue, "count_claimable", count_claimable)
    worker = _contract_worker(telemetry=telemetry)
    caplog.clear()

    with (
        caplog.at_level(logging.INFO, logger="kdive.jobs.worker"),
        pytest.raises(RuntimeError, match="telemetry depth query failed"),
    ):
        asyncio.run(worker.run_once("claim-loop-lane"))

    assert not [record for record in caplog.records if "claimed provision" in record.getMessage()]


async def _no_sleep(_seconds: float) -> None:
    return None


def test_phase_names_the_failing_phase() -> None:
    """A raised exception inside a phase becomes a SpinePhaseError naming that phase."""

    async def _run() -> None:
        with pytest.raises(SpinePhaseError) as excinfo:
            async with phase("provision"):
                raise ValueError("libvirt exploded")
        assert excinfo.value.phase == "provision"
        assert isinstance(excinfo.value.__cause__, ValueError)

    asyncio.run(_run())


def test_phase_passes_through_spine_phase_error() -> None:
    """An inner SpinePhaseError is preserved (not re-wrapped under the outer phase name)."""

    async def _run() -> None:
        with pytest.raises(SpinePhaseError) as excinfo:
            async with phase("outer"):
                raise SpinePhaseError("boot", "job failed", error_category="infrastructure_failure")
        assert excinfo.value.phase == "boot"

    asyncio.run(_run())


def test_spine_phase_error_renders_detail_and_data() -> None:
    """The rendered message and attributes carry the envelope's detail and data (#2500)."""
    error = SpinePhaseError(
        "allocate",
        "error envelope",
        error_category="allocation_denied",
        detail="host capacity exhausted (cap 1, in use 1)",
        data={"reason": "at_capacity", "cap": "1", "in_use": "1"},
    )

    assert error.detail == "host capacity exhausted (cap 1, in use 1)"
    assert error.data == {"reason": "at_capacity", "cap": "1", "in_use": "1"}
    message = str(error)
    assert "host capacity exhausted (cap 1, in use 1)" in message
    assert "at_capacity" in message
    assert "cap=1" in message


def test_spine_phase_error_stays_readable_without_detail_or_data() -> None:
    """No detail/data on the envelope reproduces the original bare rendering (#2500)."""
    error = SpinePhaseError("allocate", "error envelope", error_category="allocation_denied")

    assert error.detail is None
    assert error.data == {}
    assert str(error) == "phase 'allocate' failed: error envelope (allocation_denied)"


def test_spine_phase_error_caps_a_large_rendered_data_value() -> None:
    """A nested/oversized ``data`` value renders truncated, not as an unbounded one-liner."""
    unmet: list[JsonValue] = [
        {
            "gate": f"gate-{i}",
            "current": i,
            "required": i + 5,
            "remedy": "accounting.set_quota",
        }
        for i in range(6)
    ]
    error = SpinePhaseError(
        "allocate", "error envelope", error_category="allocation_denied", data={"unmet": unmet}
    )

    message = str(error)
    assert message.endswith("…]")
    assert len(message) < 300


def test_ok_carries_envelope_detail_and_data_into_the_phase_error() -> None:
    """``ok()`` surfaces the failing envelope's detail and data, not just status/category."""
    envelope = ToolResponse(
        object_id="alloc-1",
        status="error",
        error_category="allocation_denied",
        detail="host capacity exhausted (cap 1, in use 1)",
        data={"reason": "at_capacity", "cap": "1", "in_use": "1"},
    )

    with pytest.raises(SpinePhaseError) as excinfo:
        ok(envelope, "allocate")

    assert excinfo.value.error_category == "allocation_denied"
    assert excinfo.value.detail == "host capacity exhausted (cap 1, in use 1)"
    assert excinfo.value.data == {"reason": "at_capacity", "cap": "1", "in_use": "1"}


def test_drain_job_waits_until_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """The job drain helper keeps polling non-terminal jobs and returns success."""
    monkeypatch.setattr(spine.asyncio, "sleep", _no_sleep)
    client = _client([_job("running"), _job("succeeded")])

    async def _run() -> None:
        result = await drain_job(_live_client(client), "build", "job-1", deadline_s=60.0)

        assert result.status == "succeeded"
        assert [name for name, _args in client.calls] == ["jobs.wait", "jobs.wait"]
        assert client.calls[0][1] == {"job_id": "job-1", "timeout_s": 60.0}

    asyncio.run(_run())


def test_drain_job_classifies_terminal_failure() -> None:
    """Terminal job failure raises a phase-scoped error with the original category."""
    client = _client([_job("failed", category=ErrorCategory.INFRASTRUCTURE_FAILURE)])

    async def _run() -> None:
        with pytest.raises(SpinePhaseError) as excinfo:
            await drain_job(_live_client(client), "capture", "job-1")

        assert excinfo.value.phase == "capture"
        assert excinfo.value.reason == "job failed"
        assert excinfo.value.error_category == "infrastructure_failure"

    asyncio.run(_run())


def test_drain_job_classifies_worker_stall_without_sleeping() -> None:
    """A non-terminal job past its deadline reports a worker-stall timeout."""
    client = _client([_job("running")])

    async def _run() -> None:
        with pytest.raises(SpinePhaseError) as excinfo:
            await drain_job(_live_client(client), "install", "job-1", deadline_s=-1.0)

        assert excinfo.value.phase == "install"
        assert excinfo.value.reason == "drain_timeout"

    asyncio.run(_run())


def test_await_system_state_polls_until_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """System-state polling returns once the target state is visible."""
    monkeypatch.setattr(spine.asyncio, "sleep", _no_sleep)
    client = _client([_system("booting"), _system("ready")])

    async def _run() -> None:
        await await_system_state(_live_client(client), "provision", "system-1", "ready")

        assert [name for name, _args in client.calls] == ["systems.get", "systems.get"]
        assert client.calls[0][1] == {"system_id": "system-1"}

    asyncio.run(_run())


def test_await_system_state_logs_distinct_status_transitions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every DISTINCT observed status is logged once with its elapsed offset (#2056).

    A red proof must carry its own state timeline on stderr — "stuck provisioning" vs
    "cycling states" — without a hand-instrumented re-run; repeated identical statuses
    stay silent so the log reads as transitions, not poll ticks.
    """
    monkeypatch.setattr(spine.asyncio, "sleep", _no_sleep)
    client = _client([_system("provisioning"), _system("provisioning"), _system("ready")])

    async def _run() -> None:
        await await_system_state(_live_client(client), "ppc64le:provision", "system-1", "ready")

        transitions = [
            line
            for line in capsys.readouterr().err.splitlines()
            if line.startswith("ppc64le:provision:")
        ]
        assert transitions == [
            "ppc64le:provision: t+0s provisioning",
            "ppc64le:provision: t+0s ready",
        ]

    asyncio.run(_run())


def test_await_system_state_classifies_error_envelope() -> None:
    """Error envelopes from systems.get keep their category on the phase failure."""
    client = _client([_system("error", category=ErrorCategory.NOT_FOUND)])

    async def _run() -> None:
        with pytest.raises(SpinePhaseError) as excinfo:
            await await_system_state(_live_client(client), "teardown", "system-1", "torn_down")

        assert excinfo.value.phase == "teardown"
        assert excinfo.value.reason == "system error"
        assert excinfo.value.error_category == "not_found"

    asyncio.run(_run())


def test_await_system_state_classifies_timeout_without_sleeping() -> None:
    """A system that never reaches the target reports the missing target state."""
    client = _client([_system("releasing")])

    async def _run() -> None:
        with pytest.raises(SpinePhaseError) as excinfo:
            await await_system_state(
                _live_client(client), "teardown", "system-1", "torn_down", deadline_s=-1.0
            )

        assert excinfo.value.phase == "teardown"
        assert excinfo.value.reason == "system did not reach torn_down"

    asyncio.run(_run())


# --- the worker's libvirt endpoint (#2383) ---------------------------------------------------


def _no_published_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the fallback away from the real host file, so these cases do not depend on the host."""
    monkeypatch.setattr(spine, "_PUBLISHED_LIBVIRT_URI", Path("/nonexistent/kdive-libvirt.env"))


def test_worker_libvirt_uri_defaults_to_system(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KDIVE_LIBVIRT_URI", raising=False)
    _no_published_endpoint(monkeypatch)
    assert spine.worker_libvirt_uri() == "qemu:///system"


def test_worker_libvirt_uri_honors_a_session_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    # The regression: #2383's native-POWER9 worker published this socket, the attribute phases
    # ran `virsh -c qemu:///system`, and all three tests died before reaching the crash step.
    socket_uri = "qemu+unix:///session?socket=/run/kdive/live-libvirt/libvirt/libvirt-sock"
    monkeypatch.setenv("KDIVE_LIBVIRT_URI", socket_uri)
    assert spine.worker_libvirt_uri() == socket_uri


def test_worker_libvirt_uri_treats_empty_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    # Matches `scripts/live-stack/lib.sh`'s `${KDIVE_LIBVIRT_URI:-qemu:///system}`, where an empty
    # value takes the default rather than producing `virsh -c ''`.
    monkeypatch.setenv("KDIVE_LIBVIRT_URI", "   ")
    _no_published_endpoint(monkeypatch)
    assert spine.worker_libvirt_uri() == "qemu:///system"


def _publish(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str, *, mode: int = 0o644
) -> Path:
    """Stand in for the root-published endpoint file, with its ownership guard satisfied."""
    published = tmp_path / "live-worker-libvirt.env"
    published.write_text(text, encoding="utf-8")
    published.chmod(mode)
    monkeypatch.setattr(spine, "_PUBLISHED_LIBVIRT_URI", published)
    # The real file is root-owned; a test file is owned by the test user, so report the guard's
    # expected identity and let the mode and single-assignment checks do the discriminating.
    real_lstat = Path.lstat

    def _lstat(self: Path) -> os.stat_result:
        info = real_lstat(self)
        if self != published:
            return info
        fields = list(info)
        fields[4] = 0  # st_uid
        fields[5] = 0  # st_gid
        return os.stat_result(fields)

    monkeypatch.setattr(Path, "lstat", _lstat)
    return published


_SOCKET_URI = "qemu+unix:///session?socket=/run/kdive/live-libvirt/libvirt/libvirt-sock"


def test_worker_libvirt_uri_reads_the_published_endpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # `lib.sh` exports the variable in the bring-up shell, not in the pytest process that runs
    # hours later, so the published file is what a session-daemon host actually falls back to.
    monkeypatch.delenv("KDIVE_LIBVIRT_URI", raising=False)
    _publish(monkeypatch, tmp_path, f"KDIVE_LIBVIRT_URI={_SOCKET_URI}\n")
    assert spine.worker_libvirt_uri() == _SOCKET_URI


def test_explicit_env_outranks_the_published_endpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("KDIVE_LIBVIRT_URI", "qemu:///session")
    _publish(monkeypatch, tmp_path, f"KDIVE_LIBVIRT_URI={_SOCKET_URI}\n")
    assert spine.worker_libvirt_uri() == "qemu:///session"


def test_a_world_writable_published_endpoint_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The file selects the socket a virsh subprocess connects to, so anything but the installer's
    # own 0644 is not read — the same guard scripts/live-stack/libvirt-uri.sh applies.
    monkeypatch.delenv("KDIVE_LIBVIRT_URI", raising=False)
    _publish(monkeypatch, tmp_path, f"KDIVE_LIBVIRT_URI={_SOCKET_URI}\n", mode=0o666)
    assert spine.worker_libvirt_uri() == "qemu:///system"


def test_a_multi_line_published_endpoint_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # libvirt-uri.sh requires exactly one assignment; a second line means the file is not the
    # contract it claims to be, so the default stands rather than a guessed first match.
    monkeypatch.delenv("KDIVE_LIBVIRT_URI", raising=False)
    _publish(monkeypatch, tmp_path, f"KDIVE_LIBVIRT_URI={_SOCKET_URI}\nEXTRA=1\n")
    assert spine.worker_libvirt_uri() == "qemu:///system"


def test_a_missing_published_endpoint_takes_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KDIVE_LIBVIRT_URI", raising=False)
    _no_published_endpoint(monkeypatch)
    assert spine.worker_libvirt_uri() == "qemu:///system"


def test_spine_upload_can_leave_the_build_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".config").write_bytes(_BOOT_CONFIG + b"CONFIG_VIRTIO_NET=y\n")
    kernel_tar = tmp_path / "kernel.tar"
    kernel_tar.write_bytes(b"tar")
    monkeypatch.setattr(
        spine, "accepted_run_upload_names", lambda _c: ["kernel", "effective_config"]
    )
    monkeypatch.setattr(spine, "combined_kernel_tar", lambda *_a, **_k: kernel_tar)
    calls: list[str] = []

    async def _scalar(client: object, name: str, **args: object) -> ToolResponse:
        calls.append(name)
        items = [_upload_item(n) for n in ("kernel", "effective_config")]
        return ToolResponse.collection("run-1", "pending", items)

    async def _put(item: ToolResponse, path: Path) -> None:
        return None

    monkeypatch.setattr(spine, "scalar", _scalar)
    monkeypatch.setattr(spine, "put_presigned", _put)
    client = SimpleNamespace(read_text_resource=AsyncMock(return_value="{}"))
    asyncio.run(
        spine.build_and_upload_kernel(
            cast(Any, client),
            run_id="run-1",
            arch="x86_64",
            kernel_tree=tmp_path,
            evidence_dir=tmp_path / "evidence",
            complete=False,
        )
    )
    assert calls == ["artifacts.create_run_upload"]
    assert json.loads((tmp_path / "evidence/upload.json").read_text())["result"] is None


@pytest.mark.parametrize(
    "first,second",
    [
        ("Kernel pan", "ic - not syncing\nCPU: 0 PID: 1 6.18.54-kdive #1\n"),
        ("Kernel panic - not syncing\n", "CPU: 0 PID: 1 6.18.54-kdive #1\n"),
        ("Kernel panic - not syncing\nCPU: 0 PID: 1 6.18.54-kdive", " #1\n"),
    ],
)
def test_poll_complete_panic_stream(first: str, second: str) -> None:
    from tests.integration.live_stack.capture_cells import panic_seen

    client = _client(
        [
            _artifact_listing(_console_part("old", 8)),
            _artifact_listing(_console_part("10", 10), _console_part("9", 9)),
            _artifact_content("9", first),
            _artifact_content("10", second),
        ]
    )

    async def observe() -> tuple[str, str]:
        observation = spine.ConsoleObservation()
        initial = await observation.snapshot(_live_client(client), "system-1")
        return await spine.poll_for_new_console_part(
            _live_client(client),
            "system-1",
            initial,
            "Kernel panic - not syncing",
            deadline_s=1,
            interval_s=0,
            observation=observation,
            predicate=lambda text: panic_seen(text, "6.18.54-kdive"),
        )

    identifier, text = asyncio.run(observe())
    assert identifier == "10"
    assert panic_seen(text, "6.18.54-kdive")


def test_poll_can_offer_the_unfinished_line_to_an_opted_in_predicate() -> None:
    client = _client(
        [
            _artifact_listing(_console_part("9", 9), _console_part("10", 10)),
            _artifact_content("9", "boot\nLinux ver"),
            _artifact_content("10", "sion 6.18 ("),
        ]
    )
    observation = spine.ConsoleObservation(baseline={(1, 8): _console_part("old", 8)})
    result = asyncio.run(
        spine.poll_for_new_console_part(
            _live_client(client),
            "system-1",
            {"old"},
            "marker",
            deadline_s=1,
            interval_s=0,
            observation=observation,
            predicate=lambda text: "Linux version 6.18 (" in text,
            include_partial_line=True,
        )
    )
    assert result == ("10", "boot\nLinux version 6.18 (")


def _strict_poll(client: _FakeClient, observation: spine.ConsoleObservation) -> tuple[str, str]:
    from tests.integration.live_stack.capture_cells import panic_seen

    observation.baseline = {(1, 8): _console_part("old", 8)}
    return asyncio.run(
        spine.poll_for_new_console_part(
            _live_client(client),
            "system-1",
            {"old"},
            "Kernel panic - not syncing",
            deadline_s=1,
            interval_s=0,
            observation=observation,
            predicate=lambda text: panic_seen(text, "6.18.54-kdive"),
        )
    )


def test_console_snapshot_and_observation_drain_pages() -> None:
    first = ToolResponse.collection(
        "system-1", "ready", [], data={"truncated": True, "next_cursor": "baseline"}
    )
    newest = ToolResponse.collection(
        "system-1",
        "ready",
        [_console_part("10", 10)],
        data={"truncated": True, "next_cursor": "older"},
    )
    text = "Kernel panic - not syncing\nCPU: 0 PID: 1 6.18.54-kdive #1\n"
    client = _client(
        [
            first,
            _artifact_listing(_console_part("old", 8)),
            newest,
            _artifact_listing(_console_part("9", 9)),
            _artifact_content("9", text[:5]),
            _artifact_content("10", text[5:]),
        ]
    )
    observation = spine.ConsoleObservation()
    assert asyncio.run(observation.snapshot(_live_client(client), "system-1")) == {"old"}
    assert _strict_poll(client, observation) == ("10", text)
    assert [args.get("cursor") for name, args in client.calls if name == "artifacts.list"] == [
        None,
        "baseline",
        None,
        "older",
    ]


def test_crash_kernel_evidence_binds_to_parts_sealed_after_this_crash() -> None:
    # #3254: a crash-kernel banner plus elfcorehdr= that predates this crash — in the pre-crash
    # baseline, or an earlier attempt's part listed below the baseline high-water mark — must
    # never satisfy the observation. Only parts sealed after the crash are read and matched.
    from tests.integration.live_stack.capture_cells import crash_evidence

    release = "6.18.54-g1b357ecb3213"
    stale = (
        f"[    0.000000] Linux version {release} (builder@kernel-fixture) #1\r\n"
        "[    0.000000] Command line: elfcorehdr=0x6f000000 console=ttyS0 reset_devices\r\n"
    )
    assert crash_evidence(stale, release) == "crash_kernel"
    earlier, pre_crash, fresh = (
        _console_part("earlier", 7),
        _console_part("old", 8),
        _console_part("new", 9),
    )
    client = _client(
        [
            _artifact_listing(earlier, pre_crash, fresh),
            _artifact_content("new", "kdive login: \r\n"),
        ]
    )
    observation = spine.ConsoleObservation(baseline={(1, 8): pre_crash})

    with pytest.raises(SpinePhaseError, match="deadline"):
        asyncio.run(
            spine.poll_for_new_console_part(
                _live_client(client),
                "system-1",
                {"old"},
                "Kernel panic - not syncing",
                deadline_s=0.05,
                interval_s=1,
                observation=observation,
                predicate=lambda text: crash_evidence(text, release) is not None,
            )
        )
    read = [args["request"] for name, args in client.calls if name == "artifacts.get"]
    assert [cast(dict[str, object], request)["artifact_id"] for request in read] == ["new"]


@pytest.mark.parametrize(
    "kind,reason",
    [
        ("duplicate", "duplicate_part"),
        ("missing-cursor", "invalid_list_continuation"),
        ("cursor-cycle", "invalid_list_continuation"),
        ("malformed", "invalid_part_key"),
        ("gap", "part_gap"),
        ("generation", "generation_change"),
    ],
)
def test_poll_rejects_incomplete_manifest(kind: str, reason: str) -> None:
    part = _console_part("new", 9)
    pages = [_artifact_listing(part)]
    if kind == "duplicate":
        pages = [_artifact_listing(part, part)]
    elif kind in {"missing-cursor", "cursor-cycle"}:
        page = ToolResponse.collection("system-1", "ready", [], data={"truncated": True})
        if kind == "cursor-cycle":
            page.data["next_cursor"] = "again"
        pages = [page, page]
    elif kind == "malformed":
        part.refs["object"] = "local/systems/system-1/console-part-bad"
    elif kind == "gap":
        pages = [_artifact_listing(_console_part("new", 10))]
    elif kind == "generation":
        part.refs["object"] = "local/systems/system-1/console-part-2-000000"
    client = _client(pages)
    observation = spine.ConsoleObservation()
    with pytest.raises(SpinePhaseError, match=reason):
        _strict_poll(client, observation)
    assert observation.incomplete == reason
    assert not any(name == "artifacts.get" for name, _ in client.calls)


@pytest.mark.parametrize("kind", ["wrong-release", "split-suffix", "stale", "no-marker"])
def test_poll_never_certifies_unqualified_stream(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(spine, "time", SimpleNamespace(monotonic=lambda: clock.now))
    text = "Kernel panic - not syncing\nCPU: 0 PID: 1 6.18.54-kdive"
    index = 7 if kind == "stale" else 9
    responses = [_artifact_listing(_console_part("new", index))]
    if kind != "stale":
        if kind == "split-suffix":
            responses[0] = _artifact_listing(_console_part("new", 9), _console_part("suffix", 10))
            responses += [
                _artifact_content("new", text),
                _artifact_content("suffix", "-wrong #1\n"),
            ]
        else:
            content = "boot only\n" if kind == "no-marker" else text + "-wrong #1\n"
            responses.append(_artifact_content("new", content))
    responses.append(_artifact_listing())
    client = _client(responses)
    original_call = client.call_tool

    async def call(name: str, **args: object) -> ToolResponse:
        response = await original_call(name, **args)
        if not client._responses:
            clock.now = 2.0
        return response

    monkeypatch.setattr(client, "call_tool", call)
    with pytest.raises(SpinePhaseError, match="deadline"):
        _strict_poll(client, spine.ConsoleObservation())
    if kind == "stale":
        assert not any(name == "artifacts.get" for name, _ in client.calls)


@pytest.mark.parametrize(
    "data,reason",
    [
        (
            {"content": "x", "size_bytes": 10, "content_truncated": True},
            "invalid_content_continuation",
        ),
        (
            {"content": "x", "size_bytes": 10, "content_truncated": True, "next_offset": 0},
            "invalid_content_continuation",
        ),
        (
            {"content": "x", "size_bytes": 10, "content_truncated": True, "next_offset": 9},
            "invalid_content_continuation",
        ),
        (
            {"content": "x", "size_bytes": 10, "content_truncated": False},
            "incomplete_terminal_content",
        ),
        ({"content": "\ufffd", "size_bytes": 1}, "unverifiable_content_size"),
        ({"content_unavailable": "store_error"}, "unavailable_content"),
        ({"content_omitted": True}, "unavailable_content"),
    ],
)
def test_console_rejects_incomplete_windows(data: dict[str, JsonValue], reason: str) -> None:
    response = ToolResponse.success("new", "ready", data=data)
    observation = spine.ConsoleObservation(expires_at=spine.time.monotonic() + 1)
    with pytest.raises(SpinePhaseError, match=reason):
        asyncio.run(observation.text(_live_client(_client([response])), _console_part("new", 9)))
    assert observation.incomplete == reason
    assert len(observation.records) == 1


@pytest.mark.parametrize("second_size", [3, 4])
def test_console_content_windows_use_utf8_bytes(second_size: int) -> None:
    first = ToolResponse.success(
        "new",
        "ready",
        data={"content": "é", "size_bytes": 3, "content_truncated": True, "next_offset": 2},
    )
    second = ToolResponse.success(
        "new", "ready", data={"content": "x", "size_bytes": second_size, "content_truncated": False}
    )
    observation = spine.ConsoleObservation(expires_at=spine.time.monotonic() + 1)
    client = _client([first, second])
    if second_size == 3:
        assert asyncio.run(observation.text(_live_client(client), _console_part("new", 9))) == "éx"
    else:
        with pytest.raises(SpinePhaseError, match="unverifiable_content_size"):
            asyncio.run(observation.text(_live_client(client), _console_part("new", 9)))
    assert client.calls[-1][1] == {"request": {"artifact_id": "new", "byte_offset": 2}}


@pytest.mark.parametrize("category", [ErrorCategory.NOT_FOUND, ErrorCategory.CONFIGURATION_ERROR])
def test_console_preserves_second_window_error_metadata(category: ErrorCategory) -> None:
    first = ToolResponse.success(
        "new",
        "ready",
        data={"content": "first", "size_bytes": 10, "content_truncated": True, "next_offset": 5},
    )
    error = ToolResponse.failure("new", category, detail="private detail must not persist")
    error.refs["download_uri"] = "https://example.invalid/private"
    observation = spine.ConsoleObservation(expires_at=spine.time.monotonic() + 1)
    with pytest.raises(SpinePhaseError) as failure:
        asyncio.run(
            observation.text(_live_client(_client([first, error])), _console_part("new", 9))
        )
    assert failure.value.error_category == category.value
    assert observation.records[-1]["error_category"] == category.value
    assert observation.records[-1]["request"] == {"artifact_id": "new", "byte_offset": 5}
    assert observation.incomplete == "acquisition_failure"
    assert "private" not in json.dumps(observation.records)


def test_console_retention_boundaries() -> None:
    observation = spine.ConsoleObservation(expires_at=spine.time.monotonic() + 1)
    response = _artifact_content("new", "x")
    asyncio.run(observation.call(_live_client(_client([response])), "artifacts.get"))
    size = observation.used_bytes
    observation.used_bytes = (16 << 20) - size
    asyncio.run(observation.call(_live_client(_client([response])), "artifacts.get"))
    assert observation.used_bytes == 16 << 20
    with pytest.raises(SpinePhaseError, match="diagnostic_byte_bound"):
        asyncio.run(observation.call(_live_client(_client([response])), "artifacts.get"))
    assert len(observation.records) == 2
    observation.inspected = {str(i) for i in range(128)}
    with pytest.raises(SpinePhaseError, match="part_bound"):
        asyncio.run(observation.text(_live_client(_client([])), _console_part("new", 129)))


def test_poll_generic_preserves_129_parts_and_replacement_content() -> None:
    responses = [_artifact_listing(*[_console_part(str(i), i) for i in range(100)])]
    responses += [_artifact_content(str(i), "boot") for i in range(100)]
    responses += [_artifact_listing(*[_console_part(str(i), i) for i in range(100, 129)])]
    responses += [
        _artifact_content(str(i), "\ufffd marker" if i == 128 else "boot") for i in range(100, 129)
    ]
    result = asyncio.run(
        spine.poll_for_new_console_part(
            _live_client(_client(responses)),
            "system-1",
            set(),
            "marker",
            deadline_s=1,
            interval_s=0,
        )
    )
    assert result == ("128", "\ufffd marker")


def test_console_deadline_covers_pending_call_and_cancellation() -> None:
    async def run(cancel: bool) -> None:
        observation = spine.ConsoleObservation(expires_at=spine.time.monotonic() + 0.01)
        entered = asyncio.Event()

        async def pending(name: str, **args: object) -> ToolResponse:
            entered.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        client = SimpleNamespace(call_tool=pending)
        task = asyncio.create_task(observation.call(cast(Any, client), "artifacts.list"))
        if cancel:
            await entered.wait()
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else SpinePhaseError):
            await asyncio.wait_for(task, timeout=1.0)
        assert observation.incomplete == (None if cancel else "deadline")

    asyncio.run(run(False))
    asyncio.run(run(True))


@pytest.mark.parametrize("expiry_stage", ["response", "predicate"])
def test_console_rejects_qualified_result_after_deadline(
    monkeypatch: pytest.MonkeyPatch, expiry_stage: str
) -> None:
    from tests.integration.live_stack.capture_cells import panic_seen

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(spine, "time", SimpleNamespace(monotonic=lambda: clock.now))
    text = "Kernel panic - not syncing\nCPU: 0 PID: 1 6.18.54-kdive #1\n"
    assert panic_seen(text, "6.18.54-kdive")
    client = _client(
        [
            _artifact_listing(_console_part("new", 9)),
            _artifact_content("new", text),
        ]
    )
    original_call = client.call_tool
    predicate_calls: list[str] = []

    async def call(name: str, **args: object) -> ToolResponse:
        response = await original_call(name, **args)
        if name == "artifacts.get" and expiry_stage == "response":
            clock.now = 2.0
        return response

    def qualified(value: str) -> bool:
        predicate_calls.append(value)
        clock.now = 2.0
        return panic_seen(value, "6.18.54-kdive")

    monkeypatch.setattr(client, "call_tool", call)
    observation = spine.ConsoleObservation(baseline={(1, 8): _console_part("old", 8)})
    with pytest.raises(SpinePhaseError, match="deadline"):
        asyncio.run(
            spine.poll_for_new_console_part(
                _live_client(client),
                "system-1",
                {"old"},
                "Kernel panic - not syncing",
                deadline_s=1,
                interval_s=0,
                predicate=qualified,
                observation=observation,
            )
        )
    assert observation.incomplete == "deadline"
    assert observation.records[-1]["data"] == _artifact_content("new", text).data
    assert predicate_calls == ([] if expiry_stage == "response" else [text])


@pytest.mark.parametrize("provider", ["local", "remote-libvirt"])
def test_console_parts_accept_each_provider_key(provider: str) -> None:
    # A remote System's console parts are keyed under its provider (#3114).
    part = ToolResponse.success(
        "p", "ready", refs={"object": f"{provider}/systems/system-1/console-part-1-000003"}
    )
    observation = spine.ConsoleObservation(expires_at=float("inf"))
    parts = asyncio.run(
        observation.parts(_live_client(_client([_artifact_listing(part)])), "system-1")
    )
    assert list(parts) == [(1, 3)]


@pytest.mark.parametrize(
    "key",
    [
        "fault-inject/systems/system-1/console-part-1-000003",
        "remote-libvirt/systems/system-2/console-part-1-000003",
        "x/remote-libvirt/systems/system-1/console-part-1-000003",
    ],
)
def test_console_parts_refuse_another_provider_or_system(key: str) -> None:
    part = ToolResponse.success("p", "ready", refs={"object": key})
    observation = spine.ConsoleObservation(expires_at=float("inf"))
    with pytest.raises(SpinePhaseError, match="invalid_part_key"):
        asyncio.run(observation.parts(_live_client(_client([_artifact_listing(part)])), "system-1"))
