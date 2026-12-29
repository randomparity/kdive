"""Prove that QEMU is done with a debugger that is gone (#3989, ADR 0902).

A command that gdb sent before it ended stays in the socket. A QEMU that is stopped or busy carries
it out later, and so does one that serves another debugger first. So the end of gdb is not enough:

- its connection is gone from the table of the network namespace that QEMU runs in; and
- QEMU then answered its monitor twice. Its main loop serves both, so a whole turn lies between the
  answers. This covers a connection that was reset, which leaves the table before QEMU has read it.

If the domain has no QEMU process any more, the call has ended too. Anything that cannot be read
means "not proved", never "gone".
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import libvirt
import libvirt_qemu

import kdive.config as config
from kdive.providers.local_libvirt.settings import LIBVIRT_URI
from kdive.providers.ports.work_status import (
    ChangeTarget,
    RecordedChange,
    WorkAnswer,
    WorkFound,
    WorkState,
)

_PROC = Path("/proc")
# The kernel gives the first PID namespace this fixed number. Another one may not show QEMU.
_FIRST_PID_NAMESPACE = "pid:[4026531836]"
_GDB_PORT = re.compile(rb"tcp:.*:(\d{1,5})(?:,.*)?")
_OVER = {"06", "0A"}  # TIME_WAIT, which only the kernel still knows, and LISTEN
_CLOSES_WITHIN_S = 2.0
_ANSWERS_WITHIN_S = 5.0


class _NotProved(Exception):
    """Why QEMU may still act on the call."""


@dataclass(frozen=True, slots=True)
class _Qemu:
    pid: int
    started: bytes  # in clock ticks since the boot, so that a reused PID is not mistaken for it
    port: int


def make_recorded[T](change: RecordedChange, target: ChangeTarget, call: Callable[[], T]) -> T:
    """Make the call. ``check_work`` needs nothing from it, because it asks about QEMU."""
    del change, target
    return call()


def _query_status(domain: Any) -> str:
    return libvirt_qemu.qemuMonitorCommand(domain, '{"execute":"query-status"}', 0)


class LocalLibvirtWorkStatus:
    """The ``WorkStatusPort`` for debugger calls. Nothing is known about other changes."""

    def __init__(
        self,
        *,
        connect: Callable[[], Any],
        query_status: Callable[[Any], str] = _query_status,
        proc: Path = _PROC,
        pid_namespace: Callable[[], str] = lambda: os.readlink("/proc/self/ns/pid"),
        closes_within_s: float = _CLOSES_WITHIN_S,
        answers_within_s: float = _ANSWERS_WITHIN_S,
    ) -> None:
        self._connect = connect
        self._query_status = query_status
        self._proc = proc
        self._pid_namespace = pid_namespace
        self._closes_within_s = closes_within_s
        self._answers_within_s = answers_within_s
        self._asking: set[str] = set()
        self._guard = threading.Lock()

    @classmethod
    def from_env(cls) -> LocalLibvirtWorkStatus:
        return cls(connect=lambda: libvirt.open(config.require(LIBVIRT_URI)))

    def check_work(self, change: RecordedChange, target: ChangeTarget) -> WorkAnswer:
        """Ask only when gdb is known to have ended, and on the host that it ran on."""
        if not change.operation.startswith("debug_"):
            return WorkAnswer(WorkState.UNKNOWN)
        try:
            self._prove(target.domain_name)
        except _NotProved as why:
            return WorkAnswer(WorkState.UNKNOWN, detail=str(why))
        except OSError as exc:
            return WorkAnswer(
                WorkState.UNKNOWN,
                detail=f"the state of QEMU could not be read ({type(exc).__name__})",
            )
        return WorkAnswer(WorkState.FINISHED, WorkFound.UNKNOWN)

    def _prove(self, domain_name: str) -> None:
        qemu = self._find(domain_name)
        if qemu is None:
            return
        self._require_closed(qemu)
        self._require_answers(domain_name, qemu.pid)
        self._require_closed(qemu)
        if self._find(domain_name) != qemu:
            raise _NotProved("QEMU ended or was started again during the check")

    def _find(self, domain_name: str) -> _Qemu | None:
        """Return the QEMU process of the domain, or ``None`` if there is certainly none."""
        if self._pid_namespace() != _FIRST_PID_NAMESPACE:
            raise _NotProved("KDIVE runs in a container and cannot see the processes of the host")
        (self._proc / "1/cmdline").read_bytes()  # fails if /proc hides the processes of others
        found = []
        for entry in self._proc.iterdir():
            if not entry.name.isdecimal():
                continue
            try:
                arguments = (entry / "cmdline").read_bytes().split(b"\0")
                if arguments == [b""] and (entry / "comm").read_bytes().startswith(b"qemu"):
                    _require_dead(entry)
                    continue
                if not _runs(arguments, domain_name):
                    continue
                fields = _stat(entry)
            except FileNotFoundError, ProcessLookupError:
                continue  # it ended meanwhile
            port = _gdb_port(arguments)
            if port is None:
                raise _NotProved(f"process {entry.name} has the name of the domain, but no port")
            found.append(_Qemu(int(entry.name), fields[19], port))
        if len(found) > 1:
            pids = ", ".join(str(qemu.pid) for qemu in found)
            raise _NotProved(f"more than one process has the name of the domain: {pids}")
        return found[0] if found else None

    def _require_closed(self, qemu: _Qemu) -> None:
        deadline = time.monotonic() + self._closes_within_s
        while self._connected(qemu):
            if time.monotonic() > deadline:
                raise _NotProved(
                    f"a debugger connection to port {qemu.port} is still open: QEMU hangs, or "
                    "another debugger is attached"
                )
            time.sleep(0.02)

    def _connected(self, qemu: _Qemu) -> bool:
        tables = self._proc / str(qemu.pid) / "net"
        rows = (tables / "tcp").read_text().splitlines()[1:]
        # A kernel without IPv6 has no such table. A table that exists has to be readable.
        with suppress(FileNotFoundError):
            rows += (tables / "tcp6").read_text().splitlines()[1:]
        for row in rows:
            fields = row.split()
            if int(fields[1].rpartition(":")[2], 16) == qemu.port and fields[3] not in _OVER:
                return True
        return False

    def _require_answers(self, domain_name: str, pid: int) -> None:
        """Ask in a thread, because libvirt has no time limit for this question."""
        with self._guard:
            if domain_name in self._asking:
                raise _NotProved("QEMU has not answered an earlier question yet")
            self._asking.add(domain_name)
        answered: Future[None] = Future()
        threading.Thread(target=self._ask, args=(domain_name, answered), daemon=True).start()
        try:
            answered.result(self._answers_within_s)
        except TimeoutError:
            raise _NotProved(f"QEMU, process {pid}, does not answer its monitor") from None
        except (libvirt.libvirtError, KeyError, ValueError) as exc:
            raise _NotProved(f"libvirt could not ask QEMU, process {pid}, how it is") from exc

    def _ask(self, domain_name: str, answered: Future[None]) -> None:
        try:
            conn = self._connect()
            try:
                domain = conn.lookupByName(domain_name)
                for _ in range(2):
                    json.loads(self._query_status(domain))["return"]["status"]
            finally:
                with suppress(libvirt.libvirtError):
                    conn.close()
        except Exception as exc:  # noqa: BLE001 - the asking thread raises it
            result: Exception | None = exc
        else:
            result = None
        with self._guard:
            self._asking.discard(domain_name)
        if result is None:
            answered.set_result(None)
        else:
            answered.set_exception(result)


def _runs(arguments: list[bytes], domain_name: str) -> bool:
    name = b"guest=" + domain_name.encode()
    return any(
        option == b"-name" and value.split(b",")[0] == name
        for option, value in zip(arguments, arguments[1:], strict=False)
    )


def _stat(entry: Path) -> list[bytes]:
    """Return the fields from the state on. The name before them may contain anything."""
    stat = (entry / "stat").read_bytes()
    return stat[stat.rindex(b")") + 2 :].split()


def _require_dead(entry: Path) -> None:
    """Accept a process of which only its exit code is left. Its arguments are gone earlier."""
    if _stat(entry)[0] != b"Z" or len(list((entry / "task").iterdir())) > 1:
        raise _NotProved(f"QEMU process {entry.name} is ending")


def _gdb_port(arguments: list[bytes]) -> int | None:
    for option, value in zip(arguments, arguments[1:], strict=False):
        if option == b"-gdb" and (match := _GDB_PORT.fullmatch(value)):
            return int(match[1])
    return None
