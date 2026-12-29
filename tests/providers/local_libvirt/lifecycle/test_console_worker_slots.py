"""A worker slot starts a System whose console log another slot created (#4056, ADR-0576)."""

from __future__ import annotations

import os
import pwd
import signal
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


def _install_accounts(monkeypatch: pytest.MonkeyPatch, *accounts: tuple[str, int]) -> None:
    found = [SimpleNamespace(pw_name=name, pw_uid=uid) for name, uid in accounts]
    monkeypatch.setattr(pwd, "getpwall", lambda: found)


def _become_second_slot(monkeypatch: pytest.MonkeyPatch, *, first_slot: int) -> int:
    """Make this process slot 2 of a host that has two slots; slot 1 has the UID ``first_slot``."""
    second = os.geteuid() + 1
    _install_accounts(monkeypatch, ("kdive-worker-1", first_slot), ("kdive-worker-2", second))
    monkeypatch.setattr(os, "geteuid", lambda: second)
    return second


def _assert_refused(log: Path, reason: str) -> None:
    """The start is refused, and neither the log nor the boot marker changes."""
    marker = log.with_suffix(".boot")
    marker.write_text("a" * 32)
    before = log.read_bytes()

    with pytest.raises(CategorizedError) as caught:
        storage_module._prepare_console_log(log)

    assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert str(caught.value.details["reason"]).startswith(reason)
    assert log.read_bytes() == before
    assert marker.read_text() == "a" * 32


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

    _assert_refused(log, "has mode 0660, not 0664")


def test_slot_refuses_a_log_of_a_user_that_is_not_a_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "guest.log"
    log.write_bytes(b"prior boot")
    log.chmod(0o664)
    owner = os.geteuid()
    _become_second_slot(monkeypatch, first_slot=owner + 7)

    _assert_refused(log, f"owned by uid {owner}, not ")


def test_log_that_is_a_fifo_is_refused(tmp_path: Path) -> None:
    log = tmp_path / "guest.log"
    os.mkfifo(log)

    with pytest.raises(CategorizedError) as caught:
        storage_module._open_validated_console_log(log, os.O_RDWR)

    assert caught.value.details["reason"] == "not a regular file"


@pytest.mark.parametrize("name", ["root", "operator"])
@pytest.mark.parametrize("slot_comes_first", [True, False])
def test_uid_that_also_belongs_to_another_account_is_no_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, slot_comes_first: bool
) -> None:
    log = tmp_path / "guest.log"
    log.write_bytes(b"prior boot")
    log.chmod(0o664)
    owner = os.geteuid()
    slot = _become_second_slot(monkeypatch, first_slot=owner)
    shared = [("kdive-worker-1", owner), (name, owner)]
    if not slot_comes_first:
        shared.reverse()
    _install_accounts(monkeypatch, *shared, ("kdive-worker-2", slot))

    _assert_refused(log, f"owned by uid {owner}, not ")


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
    # The reader itself is the operator, not a slot.
    monkeypatch.setattr(os, "geteuid", lambda: owner + 20)
    real_fstat = os.fstat

    def _owned_by_second_slot(fd: int) -> os.stat_result:
        fields = list(real_fstat(fd))
        fields[4] = marker_owner
        return os.stat_result(fields)

    monkeypatch.setattr(runtime_paths.os, "fstat", _owned_by_second_slot)

    boot, _ = read_boot_log(log)

    assert boot == (log.with_suffix(".boot").read_text() if log_owner_is_a_slot else "")


def test_log_that_is_a_symlink_has_no_boot(tmp_path: Path) -> None:
    real = tmp_path / "real.log"
    storage_module._prepare_console_log(real)
    log = tmp_path / "guest.log"
    log.symlink_to(real)
    log.with_suffix(".boot").write_text("a" * 32)

    boot, _ = read_boot_log(log)

    assert boot == ""


def test_slot_accounts_match_those_of_the_worker_lifecycle() -> None:
    assert set(systemd_worker_inventory._SLOT_ACCOUNTS) == runtime_paths.WORKER_SLOT_ACCOUNTS


def _run_in_own_group(args: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    """Run ``args`` in its own process group and end the whole group when the time is up.

    A refused ``unshare --map-auto`` can exit and leave a child that keeps the output pipes
    open. ``subprocess.run`` with a timeout ends the direct child only and would leave that
    child running.
    """
    with subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, process_group=0
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException as error:
            # Also on Ctrl-C: the terminal does not signal another process group.
            os.killpg(process.pid, signal.SIGKILL)
            if not isinstance(error, subprocess.TimeoutExpired):
                raise
            output, errors = process.communicate()
            timed_out = subprocess.TimeoutExpired(args, timeout, output, errors)
            timed_out.add_note(f"output before the group was ended:\n{output}{errors}")
            raise timed_out from error
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def _skip_unless_required(reason: str) -> None:
    """Skip on a host without the namespace; CI sets the variable so that a skip fails there."""
    if os.environ.get("REQUIRE_CONSOLE_USERS") == "1":
        pytest.fail(f"REQUIRE_CONSOLE_USERS=1, but {reason}")
    pytest.skip(reason)


def test_real_users_share_a_console_log(tmp_path: Path) -> None:
    become_another_user = ["setpriv", "--reuid=1", "--regid=1", "--clear-groups", "true"]
    try:
        probe = _run_in_own_group([*_NAMESPACE, *become_another_user], timeout=10)
    except FileNotFoundError:
        _skip_unless_required("unshare is not installed")
    except subprocess.TimeoutExpired as expired:
        _skip_unless_required(f"the user namespace probe did not end: {expired} {expired.stderr}")
    if probe.returncode != 0:
        _skip_unless_required(
            f"this host gives no user namespace with several users: {probe.stderr.strip()}"
        )

    result = _run_in_own_group(
        [*_NAMESPACE, sys.executable, "-m", console_worker_slots_script.__name__, str(tmp_path)],
        timeout=60,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == "all checks passed"
