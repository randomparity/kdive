"""A worker slot starts a System whose console log another slot created (#4056, ADR-0576)."""

from __future__ import annotations

import os
import pwd
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.processes.lifecycle.systemd import systemd_worker_inventory
from kdive.providers.local_libvirt.lifecycle import storage as storage_module
from kdive.providers.shared import runtime_paths
from kdive.providers.shared.runtime_paths import read_boot_log
from tests.providers.local_libvirt.lifecycle import console_worker_slots_script

_NAMESPACE = ["unshare", "--map-auto", "--map-root-user"]


def _become_second_slot(monkeypatch: pytest.MonkeyPatch, *, first_slot: int) -> int:
    """Make this process slot 2 of a host whose slot 1 has the UID ``first_slot``."""
    second = os.geteuid() + 1
    uids = {"kdive-worker-1": first_slot, "kdive-worker-2": second}
    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=uids[name]))
    monkeypatch.setattr(os, "geteuid", lambda: second)
    return second


def test_slot_prepares_the_log_of_another_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "guest.log"
    storage_module._prepare_console_log(log)
    log.write_bytes(b"prior boot")
    inode = log.stat().st_ino
    first_boot, _ = read_boot_log(log)
    _become_second_slot(monkeypatch, first_slot=os.geteuid())

    def _not_the_owner(fd: int, mode: int) -> None:
        if os.fstat(fd).st_ino == inode:
            raise PermissionError("only the owner can change the mode")

    monkeypatch.setattr(os, "fchmod", _not_the_owner)

    storage_module._prepare_console_log(log)

    boot, text = read_boot_log(log)
    assert log.stat().st_ino == inode
    assert text == b""
    assert boot and boot != first_boot


def test_slot_refuses_a_log_of_another_slot_without_the_shared_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "guest.log"
    log.write_bytes(b"prior boot")
    log.chmod(0o660)
    _become_second_slot(monkeypatch, first_slot=os.geteuid())

    with pytest.raises(CategorizedError) as caught:
        storage_module._prepare_console_log(log)

    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert str(caught.value.details["reason"]).startswith("has mode 0660, not 0664")
    assert log.read_bytes() == b"prior boot"


def test_slot_refuses_a_log_of_a_user_that_is_not_a_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "guest.log"
    log.write_bytes(b"prior boot")
    log.chmod(0o664)
    owner = os.geteuid()
    _become_second_slot(monkeypatch, first_slot=owner + 7)

    with pytest.raises(CategorizedError) as caught:
        storage_module._prepare_console_log(log)

    assert str(caught.value.details["reason"]).startswith(f"owned by uid {owner}, not ")
    assert log.read_bytes() == b"prior boot"


@pytest.mark.parametrize("log_owner_is_a_slot", [True, False])
def test_reader_trusts_the_boot_marker_of_another_slot_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, log_owner_is_a_slot: bool
) -> None:
    log = tmp_path / "guest.log"
    storage_module._prepare_console_log(log)
    owner = os.geteuid()
    marker_owner = _become_second_slot(
        monkeypatch, first_slot=owner if log_owner_is_a_slot else owner + 7
    )
    real_fstat = os.fstat

    def _owned_by_second_slot(fd: int) -> os.stat_result:
        fields = list(real_fstat(fd))
        fields[4] = marker_owner
        return os.stat_result(fields)

    monkeypatch.setattr(runtime_paths.os, "fstat", _owned_by_second_slot)

    boot, _ = read_boot_log(log)

    assert boot == (log.with_suffix(".boot").read_text() if log_owner_is_a_slot else "")


def test_slot_accounts_match_those_of_the_worker_lifecycle() -> None:
    assert runtime_paths.WORKER_SLOT_ACCOUNTS == systemd_worker_inventory._SLOT_ACCOUNTS


def test_real_users_share_a_console_log(tmp_path: Path) -> None:
    try:
        probe = subprocess.run([*_NAMESPACE, "true"], capture_output=True, text=True, check=False)
    except FileNotFoundError:
        pytest.skip("unshare is not installed")
    if probe.returncode != 0:
        pytest.skip(f"this host gives no user namespace with several users: {probe.stderr.strip()}")

    result = subprocess.run(
        [*_NAMESPACE, sys.executable, "-m", console_worker_slots_script.__name__, str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == "all checks passed"
