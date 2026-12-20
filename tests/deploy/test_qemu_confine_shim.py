"""Tests for the confinement shim and the libvirt hook (ADR-0879)."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

ASSETS = Path(__file__).resolve().parents[2] / "deploy/ansible/roles/local_worker_host/files"
UUID = "0b6c1d2e-3f40-4a5b-8c6d-7e8f9a0b1c2d"


def _stage_shim(tmp_path: Path, name: str = "qemu-system-x86_64") -> tuple[Path, Path, Path]:
    real = tmp_path / "real emulator"
    real.mkdir()
    emulator = real / name
    emulator.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$(dirname "$0")/argv"\n')
    emulator.chmod(0o755)
    attr = tmp_path / "exec attr"
    (attr / "apparmor").mkdir(parents=True)
    text = (ASSETS / "kdive-qemu-confine").read_text()
    text = text.replace("real_dir=/usr/bin", f"real_dir={shlex.quote(str(real))}")
    text = text.replace("attr_dir=/proc/self/attr", f"attr_dir={shlex.quote(str(attr))}")
    shim = tmp_path / "kdive-qemu-confine"
    shim.write_text(text)
    shim.chmod(0o755)
    links = tmp_path / "links"
    links.mkdir()
    (links / name).symlink_to(shim)
    return links / name, real / "argv", attr / "apparmor" / "exec"


def _run(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(path), *args], capture_output=True, text=True, check=False)


@pytest.mark.parametrize("name", ["qemu-system-x86_64", "qemu-system-ppc64le"])
def test_shim_requests_the_domain_profile_then_runs_the_named_emulator(
    tmp_path: Path, name: str
) -> None:
    link, argv, exec_attr = _stage_shim(tmp_path, name)
    result = _run(link, "-name", "guest=kdive-a", "-uuid", UUID)
    assert result.returncode == 0, result.stderr
    assert exec_attr.read_text() == f"exec libvirt-{UUID}"
    assert argv.read_text().splitlines() == ["-name", "guest=kdive-a", "-uuid", UUID]


def test_shim_passes_capability_probes_through_unchanged(tmp_path: Path) -> None:
    link, argv, exec_attr = _stage_shim(tmp_path)
    assert _run(link, "-machine", "none").returncode == 0
    assert not exec_attr.exists()
    assert argv.read_text().splitlines() == ["-machine", "none"]


@pytest.mark.parametrize(
    "args",
    [
        ("-uuid", UUID, "-uuid", UUID),
        ("-uuid", UUID.upper()),
        ("-uuid", "x"),
        ("-uuid", f"../{UUID}"),
        ("-uuid", f"{UUID}0"),
        ("-uuid",),
    ],
)
def test_shim_refuses_ambiguous_or_malformed_uuids(tmp_path: Path, args: tuple[str, ...]) -> None:
    link, argv, _ = _stage_shim(tmp_path)
    result = _run(link, *args)
    assert result.returncode == 1
    assert "kdive-qemu-confine:" in result.stderr
    assert not argv.exists()


def test_shim_fails_closed_when_the_profile_request_fails(tmp_path: Path) -> None:
    link, argv, exec_attr = _stage_shim(tmp_path)
    exec_attr.mkdir()  # a write to a directory fails for every user, root included
    result = _run(link, "-uuid", UUID)
    assert result.returncode == 1
    assert f"profile libvirt-{UUID} is not loaded" in result.stderr
    assert not argv.exists()


def test_shim_refuses_an_unexpected_invocation_name(tmp_path: Path) -> None:
    _stage_shim(tmp_path)
    assert _run(tmp_path / "kdive-qemu-confine", "-uuid", UUID).returncode == 1


def _stage_hook(tmp_path: Path, uid: int) -> tuple[Path, Path]:
    record = tmp_path / "sudo calls"
    sudo = tmp_path / "sudo"
    destination = shlex.quote(str(record))
    sudo.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {destination}\ncat >> {destination}\n')
    sudo.chmod(0o755)
    text = (ASSETS / "kdive_guest_apparmor_hook.py").read_text()
    text = text.replace("@OPERATOR_UID@", str(uid)).replace('"/usr/bin/sudo"', repr(str(sudo)))
    hook = tmp_path / "hook.py"
    hook.write_text(text)
    return hook, record


def _hook(hook: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(hook), "dom", *args, "-"],
        input="<domain/>",
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("op", "sub", "expected"), [("prepare", "begin", "prepare"), ("release", "end", "release")]
)
def test_hook_runs_the_helper_for_the_operator(
    tmp_path: Path, op: str, sub: str, expected: str
) -> None:
    hook, record = _stage_hook(tmp_path, os.getuid())
    result = _hook(hook, op, sub)
    assert result.returncode == 0, result.stderr
    assert record.read_text().splitlines() == [
        "-n",
        "/usr/lib/kdive/kdive-guest-apparmor",
        expected,
        "<domain/>",
    ]


@pytest.mark.parametrize(("op", "sub"), [("start", "begin"), ("stopped", "end")])
def test_hook_ignores_other_operations(tmp_path: Path, op: str, sub: str) -> None:
    hook, record = _stage_hook(tmp_path, os.getuid())
    assert _hook(hook, op, sub).returncode == 0
    assert not record.exists()


def test_hook_ignores_other_daemon_users(tmp_path: Path) -> None:
    hook, record = _stage_hook(tmp_path, os.getuid() + 1)
    assert _hook(hook, "prepare", "begin").returncode == 0
    assert not record.exists()
