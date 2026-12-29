"""Record each start and end of the server and reconciler as a service run (#3989, ADR 0902).

A root unit runs this once for every connection to its socket. ``start`` gives the main process of
a known unit the secret of its run, and ``end`` comes from the unit's ``ExecStopPost``. Neither
names a run: the kernel says who the caller is, and systemd says which start of which unit it is.
``check`` comes from the installer and records nothing.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import secrets
import select
import socket
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import psycopg
from psycopg.conninfo import conninfo_to_dict

SERVICES = {
    "kdive-server.service": "server",
    "kdive-reconciler.service": "reconciler",
    "kdive-live-server.service": "server",
    "kdive-live-reconciler.service": "reconciler",
}

_SO_PEERPIDFD = 77  # Linux 6.5; Python has no name for it
_DSN = Path("etc/kdive/credentials/live-worker-witness.dsn")
_STATE = Path("/var/lib/kdive-service-witness")
_PROPERTIES = ("InvocationID", "MainPID", "ControlPID", "SubState", "ControlGroup")
_REQUEST_SECONDS = 2.0
_CONNECT_SECONDS = 5
# An open transaction of the dead service blocks its end. PostgreSQL drops it soon after.
_END_SECONDS = 10.0


class Refused(Exception):
    """The caller may not have what it asked for; the text is the reply."""


@dataclass(frozen=True, slots=True)
class Unit:
    """One start of a unit, as systemd describes it."""

    name: str
    run: UUID
    main_pid: int
    control_pid: int
    sub_state: str
    cgroup: str


def show_unit(name: str) -> dict[str, str]:
    """Ask systemd for the properties of a unit."""
    shown = subprocess.run(  # noqa: S603
        ["/usr/bin/systemctl", "show", f"--property={','.join(_PROPERTIES)}", name],
        capture_output=True,
        check=True,
        text=True,
        timeout=5,
    )
    return dict(line.split("=", 1) for line in shown.stdout.splitlines() if "=" in line)


@dataclass(frozen=True, slots=True)
class Host:
    """What the witness reads from this host."""

    show: Callable[[str], dict[str, str]] = show_unit
    proc: Path = Path("/proc")
    cgroups: Path = Path("/sys/fs/cgroup")

    def unit_of(self, pid: int) -> Unit:
        """Return the known unit that ``pid`` runs in, or raise :class:`Refused`."""
        lines = (self.proc / str(pid) / "cgroup").read_text(encoding="utf-8").splitlines()
        path = next((line[3:] for line in lines if line.startswith("0::")), "")
        name = path.rpartition("/")[2]
        if name in SERVICES:
            shown = self.show(name)
            # A user can give a unit of the user manager the same name, but not the same cgroup.
            if shown["ControlGroup"] == path:
                return Unit(
                    name,
                    UUID(shown["InvocationID"]),
                    int(shown["MainPID"]),
                    int(shown["ControlPID"]),
                    shown["SubState"],
                    path,
                )
        raise Refused("only the KDIVE server and reconciler system units have service runs")

    def is_alone(self, unit: Unit, pid: int) -> bool:
        """Return whether ``pid`` is the only process in the unit."""
        found: set[int] = set()
        for procs in (self.cgroups / unit.cgroup.lstrip("/")).rglob("cgroup.procs"):
            found.update(map(int, procs.read_text(encoding="utf-8").split()))
        return found == {pid}

    def boot_id(self) -> str:
        path = self.proc / "sys/kernel/random/boot_id"
        return path.read_text(encoding="utf-8").strip()


class OpenRuns:
    """The runs of one unit whose end is not recorded yet, in a file that only root can read.

    A run is added before its start is recorded, so none is forgotten when the power fails.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self.runs = [UUID(run) for run in json.loads(path.read_text())] if path.exists() else []

    def add(self, run: UUID) -> None:
        self._save([*self.runs, run])

    def remove(self, run: UUID) -> None:
        self._save([kept for kept in self.runs if kept != run])

    def _save(self, runs: list[UUID]) -> None:
        new = self._path.with_suffix(".new")
        with new.open("w", encoding="utf-8") as file:
            json.dump([str(run) for run in runs], file)
            file.flush()
            os.fsync(file.fileno())
        new.replace(self._path)
        directory = os.open(self._path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        self.runs = runs


@contextmanager
def open_runs(state: Path, unit: str) -> Generator[OpenRuns]:
    """Lock and read the open runs of ``unit``."""
    with (state / f"{unit}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield OpenRuns(state / f"{unit}.json")


def _end_all(conn: psycopg.Connection, listed: OpenRuns, seconds: float) -> None:
    """Record the end of every listed run, but stop at one that an open transaction blocks."""
    deadline = time.monotonic() + seconds
    while listed.runs:
        run = listed.runs[0]
        try:
            conn.execute("SELECT public.record_service_end(%s)", (run,))
        except psycopg.errors.LockNotAvailable:
            if time.monotonic() >= deadline:
                left = len(listed.runs)
                print(f"service run {run} is blocked; {left} runs stay open", file=sys.stderr)
                return
        else:
            listed.remove(run)


def _start(conn: psycopg.Connection, host: Host, unit: Unit, listed: OpenRuns) -> str:
    # A process that outlived an earlier run can still act for it, so that run is not ended.
    if host.is_alone(unit, unit.main_pid):
        _end_all(conn, listed, 0)
    elif listed.runs:
        print(
            f"{unit.name} still has a process of an earlier start; {len(listed.runs)} earlier "
            "service runs stay open until it is gone and the unit stops or starts again",
            file=sys.stderr,
        )
    credential = secrets.token_urlsafe(32)
    listed.add(unit.run)
    conn.execute(
        "SELECT public.record_service_start(%s, %s, %s, %s, %s)",
        (
            unit.run,
            SERVICES[unit.name],
            socket.gethostname(),
            host.boot_id(),
            sha256(credential.encode()).digest(),
        ),
    )
    return credential


def _connect(dsn: str) -> psycopg.Connection:
    return psycopg.connect(
        dsn, autocommit=True, connect_timeout=_CONNECT_SECONDS, tcp_user_timeout=10_000
    )


def _check(dsn: str) -> None:
    """Raise unless this login can record starts in a migrated database."""
    with _connect(dsn) as conn:
        row = conn.execute(
            "SELECT has_function_privilege("
            "'public.record_service_start(uuid, text, text, text, bytea)', 'EXECUTE')"
        ).fetchone()
    if row != (True,):
        raise Refused("the database login does not have the role kdive_lifecycle_witness")


def answer(request: bytes, pidfd: int, host: Host, state: Path, dsn: str) -> dict[str, str]:
    """Check the caller behind ``pidfd``, record what it asks for and return the reply."""
    if request == b"check\n":
        _check(dsn)
        return {}
    if request not in (b"start\n", b"end\n"):
        raise Refused("the request must be start, end or check")
    pid = _pid_of(pidfd)
    with open_runs(state, host.unit_of(pid).name) as listed:
        # Look again: another start may have been listed while this request waited for the lock.
        unit = _checked_unit(request, pid, pidfd, host)
        if request == b"start\n" and unit.run in listed.runs:
            raise Refused("this start of the unit already has its service run")
        with _connect(dsn) as conn:
            if request == b"end\n":
                _end_all(conn, listed, _END_SECONDS)
                return {}
            return {"credential": _start(conn, host, unit, listed)}


def _checked_unit(request: bytes, pid: int, pidfd: int, host: Host) -> Unit:
    """Return the caller's unit if the caller may make this request now."""
    if not _has_exited(pidfd):
        unit = host.unit_of(pid)
        if request == b"start\n":
            allowed = pid == unit.main_pid
        else:
            stopping = (unit.main_pid, unit.control_pid, unit.sub_state) == (0, pid, "stop-post")
            allowed = stopping and host.is_alone(unit, pid)
        # The PID has not been reused since the first look at it if its process is still there.
        if allowed and not _has_exited(pidfd):
            return unit
    raise Refused("this process may not start or end the unit's service run")


def _pidfd_of_peer(connection: socket.socket) -> int:
    try:
        raw = connection.getsockopt(socket.SOL_SOCKET, _SO_PEERPIDFD, struct.calcsize("i"))
    except OSError as exc:
        if exc.errno == errno.ENOPROTOOPT:
            raise Refused("the service witness needs Linux 6.5 or later") from exc
        raise
    return struct.unpack("i", raw)[0]


def _pid_of(pidfd: int) -> int:
    info = Path(f"/proc/self/fdinfo/{pidfd}").read_text(encoding="utf-8")
    found = re.search(r"^Pid:\s*(\d+)$", info, re.MULTILINE)
    if found is None:
        raise Refused("the caller has already exited")
    return int(found[1])


def _has_exited(pidfd: int) -> bool:
    poll = select.poll()
    poll.register(pidfd, select.POLLIN)
    return bool(poll.poll(0))


def serve(connection: socket.socket, host: Host, state: Path, read_dsn: Callable[[], str]) -> None:
    """Handle one connection. A failure is logged here, and the caller gets a short reason."""
    try:
        pidfd = _pidfd_of_peer(connection)
        try:
            connection.settimeout(_REQUEST_SECONDS)
            # The clients send their few bytes at once, so a caller that sends slowly gets no wait.
            request = connection.recv(16)
            reply = answer(request, pidfd, host, state, read_dsn())
        finally:
            os.close(pidfd)
    except Refused as exc:
        reply = {"error": str(exc)}
    except (psycopg.Error, UnicodeError) as exc:
        # The text of the error can hold a part of the password that was taken for the host name.
        reply = {"error": f"the database did not accept the request ({type(exc).__name__})"}
        print(reply["error"], file=sys.stderr)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        reply = {"error": "the service witness failed; see its journal"}
        print(f"service witness failed: {exc!r}", file=sys.stderr)
    connection.sendall(json.dumps(reply).encode() + b"\n")


def read_dsn(path: Path, *, root: Path = Path("/"), owner: int = 0) -> str:
    """Read a connection string that nobody but ``owner`` can read, replace or redirect."""
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    descriptor = os.open(root, flags | os.O_DIRECTORY)
    try:
        reached = root
        for part in (*path.parts, None):
            found = os.fstat(descriptor)
            unsafe = 0o022 if part is not None else 0o077
            if found.st_uid != owner or stat.S_IMODE(found.st_mode) & unsafe:
                rule = "be writable only for root" if part is not None else "have mode 0600"
                raise PermissionError(f"{reached} must belong to root and {rule}")
            if part is None:
                break
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor, reached = child, reached / part
        if not stat.S_ISREG(found.st_mode) or found.st_nlink != 1:
            raise PermissionError(f"{root / path} is not a plain file")
        content = os.read(descriptor, 4096)
    finally:
        os.close(descriptor)
    # The errors of the decoder and of the database client would show parts of the password.
    try:
        text = content.decode().strip()
        conninfo_to_dict(text)
    except UnicodeDecodeError, psycopg.ProgrammingError:
        text = ""
    if not text:
        raise ValueError(f"{root / path} has no connection string")
    return text


def main() -> int:
    """Serve the connection that systemd passes as standard input."""
    with socket.socket(fileno=0) as connection:
        serve(connection, Host(), _STATE, lambda: read_dsn(_DSN))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
