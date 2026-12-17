"""Fixed observation installed in the dedicated live-script guest fixture."""

import hashlib
import json
import os
import re
import select
import stat
import sys
from contextlib import ExitStack
from pathlib import Path

_RELEASE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,63}")
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_MAX_DEBUG_BYTES = 4 * 1024**3
_MAX_KERNEL_NOTES = 1024**2


def pinned_release(pin: Path) -> str:
    with pin.open("rb") as stream:
        value = stream.read(66).decode("ascii")
    release = value.removesuffix("\n")
    if value != release + "\n" or not _RELEASE.fullmatch(release):
        raise ValueError("invalid fixture upload release")
    return release


def _open_directory(stack: ExitStack, parent: int, name: str) -> int:
    fd = os.open(name, _DIRECTORY, dir_fd=parent)
    stack.callback(os.close, fd)
    return fd


def _debug_lib(stack: ExitStack, debug: int, root_uid: int) -> int:
    link = os.stat("lib", dir_fd=debug, follow_symlinks=False)
    if not stat.S_ISLNK(link.st_mode):
        return _open_directory(stack, debug, "lib")

    # Fedora's filesystem package ships this single relative alias. Open the fixed
    # target components by descriptor, so the kernel never follows the link itself.
    def validate_alias() -> None:
        current = os.stat("lib", dir_fd=debug, follow_symlinks=False)
        if not os.path.samestat(link, current) or current.st_ctime_ns != link.st_ctime_ns:
            raise ValueError("fixture debug lib alias changed")

    try:
        if link.st_uid != root_uid or os.readlink("lib", dir_fd=debug) != "usr/lib":
            raise ValueError("unexpected fixture debug lib symlink")
        stack.callback(validate_alias)
        usr = _open_directory(stack, debug, "usr")
        lib = _open_directory(stack, usr, "lib")
        for fd in (debug, usr, lib):
            owner = os.fstat(fd)
            if owner.st_uid != root_uid or owner.st_mode & 0o022:
                raise ValueError("untrusted fixture debug lib directory")
        return lib
    except FileNotFoundError as exc:
        raise ValueError("incomplete Fedora debug lib alias") from exc


def debug_state(root: Path, release: str) -> dict[str, int | str] | None:
    if not _RELEASE.fullmatch(release):
        raise ValueError("invalid fixture upload release")
    with ExitStack() as stack:
        directory = os.open(root, _DIRECTORY)
        stack.callback(os.close, directory)
        try:
            root_uid = os.fstat(directory).st_uid
            for part in ("usr", "lib", "debug"):
                directory = _open_directory(stack, directory, part)
            directory = _debug_lib(stack, directory, root_uid)
            for part in ("modules", release):
                directory = _open_directory(stack, directory, part)
            fd = os.open("vmlinux", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_size > _MAX_DEBUG_BYTES:
                raise ValueError("invalid fixture debug file")
            digest = hashlib.sha256()
            remaining = before.st_size
            while remaining:
                chunk = stream.read(min(remaining, 1024**2))
                if not chunk:
                    raise ValueError("short fixture debug file")
                digest.update(chunk)
                remaining -= len(chunk)
            current = os.stat("vmlinux", dir_fd=directory, follow_symlinks=False)
            if (before.st_dev, before.st_ino, before.st_ctime_ns) != (
                current.st_dev,
                current.st_ino,
                current.st_ctime_ns,
            ):
                raise ValueError("changed fixture debug file")
            return {"size": before.st_size, "sha256": digest.hexdigest()}


def observe() -> dict[str, object]:
    release = pinned_release(Path("/etc/kdive-proof/upload-release"))
    with Path("/sys/kernel/notes").open("rb") as stream:
        notes = stream.read(_MAX_KERNEL_NOTES + 1)
    if not notes or len(notes) > _MAX_KERNEL_NOTES:
        raise ValueError("invalid running kernel notes")
    kernel = os.uname()
    return {
        "release": kernel.release,
        "machine": kernel.machine,
        "kernel_notes_sha256": hashlib.sha256(notes).hexdigest(),
        "upload_release": release,
        "debug_file": debug_state(Path("/"), release),
    }


if __name__ == "__main__":
    if (
        len(sys.argv) != 1
        or os.environ.get("SSH_ORIGINAL_COMMAND") != "kdive-baseline-observe"
        or not select.select([sys.stdin.buffer], [], [], 5)[0]
        or sys.stdin.buffer.read(1)
    ):
        raise SystemExit(2)
    print(json.dumps(observe(), separators=(",", ":")))
