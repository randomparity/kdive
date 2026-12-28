"""Console preparation by real users, for ``test_console_worker_slots.py``.

It runs as root of a user namespace and does each step in a child process that has the user and
groups of a real host: worker slots and an operator that share one group. The console directory is
the working directory, because the children may not pass its parents.
"""

from __future__ import annotations

import os
import pwd
import shutil
import sys
import traceback
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

from kdive.domain.errors import CategorizedError
from kdive.providers.local_libvirt.lifecycle.storage import _prepare_console_log
from kdive.providers.shared.runtime_paths import read_boot_log

_SLOT_1, _SLOT_2, _OPERATOR, _STRANGER = 1, 2, 3, 4
_SHARED_GROUP = 10
_LOG = Path("guest.log")


def _as_user(uid: int, step: Callable[[], object]) -> None:
    child = os.fork()
    if child == 0:
        try:
            os.setgroups([_SHARED_GROUP])
            os.setgid(uid)
            os.setuid(uid)
            step()
        except BaseException:
            traceback.print_exc()
            os._exit(1)
        os._exit(0)
    if os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) != 0:
        raise SystemExit(f"the step of user {uid} failed")


def _append(text: bytes) -> None:
    with _LOG.open("ab") as stream:
        stream.write(text)


def _reads(text: bytes, *, other_than: str = "") -> None:
    boot, found = read_boot_log(_LOG)
    assert found == text, found
    assert boot and boot != other_than, boot


def _refuses(reason: str) -> None:
    before = _LOG.read_bytes(), _LOG.with_suffix(".boot").read_bytes()
    try:
        _prepare_console_log(_LOG)
    except CategorizedError as exc:
        assert reason in str(exc.details["reason"]), exc.details
    else:
        raise AssertionError(f"accepted a log that {reason}")
    assert (_LOG.read_bytes(), _LOG.with_suffix(".boot").read_bytes()) == before


def _another_slot_starts_the_system() -> None:
    _as_user(_SLOT_1, lambda: _prepare_console_log(_LOG))
    _as_user(_OPERATOR, lambda: _append(b"boot 1"))
    inode, (first, _) = _LOG.stat().st_ino, read_boot_log(_LOG)
    _as_user(_SLOT_2, lambda: _prepare_console_log(_LOG))
    assert (_LOG.stat().st_ino, _LOG.stat().st_uid) == (inode, _SLOT_1)
    _as_user(_OPERATOR, lambda: _append(b"boot 2"))
    for reader in (_SLOT_1, _SLOT_2, _OPERATOR):
        _as_user(reader, lambda: _reads(b"boot 2", other_than=first))
    _as_user(_SLOT_1, lambda: _prepare_console_log(_LOG))


def _unsafe_logs_are_refused() -> None:
    _as_user(_OPERATOR, lambda: _refuses("owned by uid 1, not 3"))
    _append(b"evidence")
    for owner in (0, _OPERATOR, _STRANGER):
        os.chown(_LOG, owner, _SHARED_GROUP)
        _as_user(_SLOT_2, lambda owner=owner: _refuses(f"owned by uid {owner}, not 2"))
    os.chown(_LOG, _SLOT_1, _SHARED_GROUP)
    os.chmod(_LOG, 0o666)
    _as_user(_SLOT_2, lambda: _refuses("has mode 0666, not 0664"))
    os.chmod(_LOG, 0o664)
    alias = Path("alias.log")
    os.link(_LOG, alias)
    _as_user(_SLOT_2, lambda: _refuses("carries 2 links"))
    _LOG.unlink()
    _LOG.symlink_to(alias.name)
    _as_user(_SLOT_2, lambda: _refuses("path is a symlink"))


def main(directory: str) -> None:
    root = Path(directory, "console")
    uids = {"kdive-worker-1": _SLOT_1, "kdive-worker-2": _SLOT_2}
    pwd.getpwnam = lambda name: SimpleNamespace(pw_uid=uids[name])  # ty: ignore[invalid-assignment]
    names = {uid: name for name, uid in uids.items()}
    pwd.getpwuid = lambda uid: SimpleNamespace(pw_name=names[uid])  # ty: ignore[invalid-assignment]
    os.umask(0o022)
    root.mkdir()
    try:
        os.chown(root, _OPERATOR, _SHARED_GROUP)
        root.chmod(0o2770)
        os.chdir(root)
        _another_slot_starts_the_system()
        _unsafe_logs_are_refused()
    finally:
        shutil.rmtree(root)
    print("all checks passed")


if __name__ == "__main__":
    main(sys.argv[1])
