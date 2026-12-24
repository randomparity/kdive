"""Tests for the root profile helper kdive_guest_apparmor.py (ADR-0879)."""

from __future__ import annotations

import importlib.util
import io
import os
import pwd
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType

import pytest

FILES = Path(__file__).resolve().parents[2] / "deploy/ansible/roles/local_worker_host/files"
HELPER = FILES / "kdive_guest_apparmor.py"
UUID = "0b6c1d2e-3f40-4a5b-8c6d-7e8f9a0b1c2d"
SYSTEM = "11111111-2222-4333-8444-555555555555"
SHIM = "/usr/lib/kdive/qemu-confine"
VAH = "/usr/lib/libvirt/virt-aa-helper"
PROFILE = f"libvirt-{UUID}"


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("kdive_guest_apparmor", HELPER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve string annotations through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ga = _module()


def _xml(
    *,
    uuid: str = UUID,
    emulator: str = f"{SHIM}/qemu-system-x86_64",
    name: str = f"kdive-{SYSTEM}",
    domain_id: str = "7",
) -> bytes:
    return (
        f"<domain type='kvm' id='{domain_id}'><name>{name}</name><uuid>{uuid}</uuid>"
        f"<devices><emulator>{emulator}</emulator></devices></domain>"
    ).encode()


class FakeHelper:
    """Stands in for virt-aa-helper: -c writes the profile file, -D keeps it (as upstream)."""

    def __init__(self, profile_dir: Path, fail_on: str | None = None) -> None:
        self.profile_dir = profile_dir
        self.fail_on = fail_on
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str], stdin: bytes) -> int:
        self.calls.append(list(argv))
        if self.fail_on is not None and self.fail_on in argv:
            return 1
        if argv[1] == "-c":
            (self.profile_dir / argv[3]).write_text("profile\n")
        return 0

    def modes(self) -> list[str]:
        return [call[1] for call in self.calls]


def _paths(tmp_path: Path) -> object:
    for name in ("profiles", "markers", "proc"):
        (tmp_path / name).mkdir(exist_ok=True)
    return ga.Paths(
        profile_dir=tmp_path / "profiles",
        marker_dir=tmp_path / "markers",
        proc_root=tmp_path / "proc",
    )


def _main(op: str, xml: bytes, paths: object, run: FakeHelper) -> int:
    environ = {"SUDO_UID": str(os.getuid())}
    return ga.main([op], io.BytesIO(xml), environ, run=run, paths=paths)


def _confine(tmp_path: Path, pid: str) -> None:
    attr = tmp_path / "proc" / pid / "attr"
    attr.mkdir(parents=True)
    (attr / "current").write_text(f"{PROFILE} (enforce)\n")


def test_the_root_helper_runs_python_in_isolated_mode() -> None:
    """Sudo runs the helper as root: no PYTHON* variable or user site may reach its imports."""
    assert HELPER.read_text(encoding="utf-8").splitlines()[0] == "#!/usr/bin/python3 -I"


def test_prepare_creates_the_profile_then_appends_domain_paths(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    run = FakeHelper(tmp_path / "profiles")
    assert _main("prepare", _xml(), paths, run) == 0
    home = Path.home()
    assert run.calls == [
        [VAH, "-c", "-u", PROFILE],
        [VAH, "-r", "-u", PROFILE, "-F", f"{home}/.config/libvirt/qemu/lib/domain-7-*/*"],
        [
            VAH,
            "-r",
            "-u",
            PROFILE,
            "-F",
            f"/run/kdive/live-libvirt/libvirt/qemu/run/kdive-{SYSTEM}.pid",
        ],
        [
            VAH,
            "-r",
            "-u",
            PROFILE,
            "-F",
            "/run/kdive/live-libvirt/libvirt/qemu/run/channel/7-*/*",
        ],
        [VAH, "-r", "-u", PROFILE, "-F", f"/var/lib/kdive/pcap/{SYSTEM}/*.pcap"],
        [VAH, "-r", "-u", PROFILE, "-F", "/var/lib/kdive/host-dump/capture-*/vmcore"],
    ]
    assert (tmp_path / "markers" / UUID).exists()


def test_a_second_start_after_release_reloads_the_kept_profile(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    run = FakeHelper(tmp_path / "profiles")
    assert _main("prepare", _xml(), paths, run) == 0
    assert _main("release", _xml(), paths, run) == 0
    assert _main("prepare", _xml(), paths, run) == 0
    assert run.modes() == ["-c", *["-r"] * 5, "-D", *["-r"] * 6]
    assert (tmp_path / "markers" / UUID).exists()


def test_reenable_after_removal_requires_retiring_the_old_profile(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _paths(tmp_path)
    run = FakeHelper(tmp_path / "profiles")
    assert _main("prepare", _xml(), paths, run) == 0
    assert _main("release", _xml(), paths, run) == 0
    (tmp_path / "markers" / UUID).unlink()
    calls = len(run.calls)
    assert _main("prepare", _xml(), paths, run) == 1
    assert "verify ownership" in capsys.readouterr().err
    assert len(run.calls) == calls
    (tmp_path / "profiles" / PROFILE).rename(tmp_path / "archived")
    assert _main("prepare", _xml(), paths, run) == 0
    assert run.modes()[calls] == "-c"


def test_system_id_paths_are_skipped_for_other_domain_names(tmp_path: Path) -> None:
    run = FakeHelper(tmp_path / "profiles")
    assert _main("prepare", _xml(name="kdive-rootfs-build"), _paths(tmp_path), run) == 0
    assert [call[-1] for call in run.calls[1:]] == [
        f"{Path.home()}/.config/libvirt/qemu/lib/domain-7-*/*",
        "/run/kdive/live-libvirt/libvirt/qemu/run/kdive-rootfs-build.pid",
        "/run/kdive/live-libvirt/libvirt/qemu/run/channel/7-*/*",
        "/var/lib/kdive/host-dump/capture-*/vmcore",
    ]


@pytest.mark.parametrize(
    ("xml", "reason"),
    [
        (b"x" * (1024 * 1024 + 1), "exceeds"),
        (b"<!DOCTYPE d [<!ENTITY e 'x'>]><domain/>", "DOCTYPE"),
        ("<!DOCTYPE d [<!ENTITY e 'x'>]><domain/>".encode("utf-16"), "NUL byte"),
        (
            '<?xml version="1.0" encoding="UTF-16LE"?><domain/>'.encode("utf-16-le"),
            "NUL byte",
        ),
        (b"<domain>\xe9</domain>", "not UTF-8"),
        (b"<domain", "does not parse"),
        (b"<network/>", "not <domain>"),
        (_xml(uuid="0B6C1D2E-3F40-4A5B-8C6D-7E8F9A0B1C2D"), "canonical"),
        (_xml(domain_id="-1"), "not decimal"),
        (_xml(name="a b"), "domain name"),
        (_xml(emulator="/usr/bin/qemu-system-x86_64"), "just prepare-local-libvirt-host"),
        (_xml(emulator=f"{SHIM}/../../../bin/qemu-system-x86_64"), "not one in"),
        (_xml(emulator=f"{SHIM}/sh"), "not one in"),
    ],
)
def test_prepare_refusals_run_no_command(
    tmp_path: Path, xml: bytes, reason: str, capsys: pytest.CaptureFixture[str]
) -> None:
    run = FakeHelper(tmp_path / "profiles")
    assert _main("prepare", xml, _paths(tmp_path), run) == 1
    assert run.calls == []
    assert reason in capsys.readouterr().err


def test_prepare_refuses_a_profile_kdive_did_not_create(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    (tmp_path / "profiles" / PROFILE).write_text("profile\n")
    run = FakeHelper(tmp_path / "profiles")
    assert _main("prepare", _xml(), paths, run) == 1
    assert run.calls == []


def test_prepare_refuses_while_a_process_runs_under_the_profile(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _confine(tmp_path, "4242")
    run = FakeHelper(tmp_path / "profiles")
    assert _main("prepare", _xml(), paths, run) == 1
    assert run.calls == []


def test_prepare_failure_unloads_and_keeps_the_marker_with_its_file(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    run = FakeHelper(tmp_path / "profiles", fail_on="-F")
    assert _main("prepare", _xml(), paths, run) == 1
    assert run.modes() == ["-c", "-r", "-D"]
    assert (tmp_path / "markers" / UUID).exists()


def test_prepare_failure_before_a_profile_file_removes_the_marker(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    run = FakeHelper(tmp_path / "profiles", fail_on="-c")
    assert _main("prepare", _xml(), paths, run) == 1
    assert run.modes() == ["-c", "-D"]
    assert not (tmp_path / "markers" / UUID).exists()


def test_prepare_names_the_manual_unload_when_unloading_also_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _paths(tmp_path)
    run = FakeHelper(tmp_path / "profiles", fail_on="-u")
    assert _main("prepare", _xml(), paths, run) == 1
    assert run.modes() == ["-c", "-D"]
    assert f"run sudo {VAH} -D -u {PROFILE}" in capsys.readouterr().err


def test_release_unloads_a_kdive_profile(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    (tmp_path / "markers" / UUID).write_text("")
    run = FakeHelper(tmp_path / "profiles")
    assert _main("release", _xml(emulator="/usr/bin/qemu-system-x86_64"), paths, run) == 0
    assert run.calls == [[VAH, "-D", "-u", PROFILE]]


def test_release_without_a_marker_does_nothing(tmp_path: Path) -> None:
    run = FakeHelper(tmp_path / "profiles")
    assert _main("release", _xml(), _paths(tmp_path), run) == 0
    assert run.calls == []


def test_release_refuses_while_a_process_runs_under_the_profile(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    (tmp_path / "markers" / UUID).write_text("")
    _confine(tmp_path, "9")
    run = FakeHelper(tmp_path / "profiles")
    assert _main("release", _xml(), paths, run) == 1
    assert run.calls == []


def _unused_uid() -> str:
    used = {entry.pw_uid for entry in pwd.getpwall()}
    return str(next(uid for uid in range(60000, 70000) if uid not in used))


@pytest.mark.parametrize("environ", [{}, {"SUDO_UID": "x"}, {"SUDO_UID": _unused_uid()}])
def test_prepare_requires_the_sudo_caller(tmp_path: Path, environ: dict[str, str]) -> None:
    run = FakeHelper(tmp_path / "profiles")
    result = ga.main(["prepare"], io.BytesIO(_xml()), environ, run=run, paths=_paths(tmp_path))
    assert result == 1
    assert run.calls == []


@pytest.mark.parametrize("argv", [[], ["load"], ["prepare", "extra"]])
def test_usage_errors_exit_2(argv: list[str]) -> None:
    assert ga.main(argv, io.BytesIO(b""), {}) == 2
