"""Proving that QEMU is done with a debugger that is gone (#3989)."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

import libvirt
import pytest

from kdive.providers.local_libvirt.debug.work_status import LocalLibvirtWorkStatus
from kdive.providers.ports.work_status import (
    ChangeTarget,
    RecordedChange,
    WorkAnswer,
    WorkFound,
    WorkState,
)

_NAME = f"kdive-work-status-test-{os.getpid()}"  # the tests of other processes run too
_PORT = 41234
_FIRST = "pid:[4026531836]"
_RUNNING = '{"return": {"status": "running", "running": true}}'
_DONE = WorkAnswer(WorkState.FINISHED, WorkFound.UNKNOWN)
_HEADER = "  sl  local_address rem_address   st tx_queue rx_queue\n"

# Stands for QEMU: it has the arguments and the listening socket, and serves one debugger at a time
# when it is told to.
_QEMU = """
import socket, sys
listener = socket.socket(fileno=int(sys.argv[1]))
print("ready", flush=True)
for command in sys.stdin:
    if command == "accept\\n":
        served, _ = listener.accept()
    else:
        served.close()
    print("ok", flush=True)
"""


class _Monitor:
    """libvirt's connection and QEMU's monitor in one."""

    def __init__(self, answer: Callable[[], str] = lambda: _RUNNING) -> None:
        self.answer = answer
        self.asked = 0

    def lookupByName(self, name: str) -> str:  # noqa: N802 - libvirt's name
        assert name == _NAME
        return name

    def close(self) -> int:
        return 0

    def query(self, _domain: Any) -> str:
        self.asked += 1
        return self.answer()


def _port(monitor: _Monitor, proc: Path = Path("/proc"), **changes: Any) -> LocalLibvirtWorkStatus:
    options: dict[str, Any] = {
        "connect": lambda: monitor,
        "query_status": monitor.query,
        "proc": proc,
        "pid_namespace": lambda: _FIRST,
        "closes_within_s": 0.05,
        "answers_within_s": 5.0,
    }
    return LocalLibvirtWorkStatus(**(options | changes))


def _ask(port: LocalLibvirtWorkStatus, operation: str = "debug_continue") -> WorkAnswer:
    change = RecordedChange.without_job(uuid4(), operation)
    return port.check_work(change, ChangeTarget(uuid4(), _NAME))


def _assert_unproved(answer: WorkAnswer, why: str) -> None:
    assert answer.state is WorkState.UNKNOWN
    assert why in answer.detail


class _Qemu:
    def __init__(self, family: socket.AddressFamily) -> None:
        self.host = "127.0.0.1" if family == socket.AF_INET else "::1"
        self._listener = socket.create_server((self.host, 0), family=family)
        self.port = self._listener.getsockname()[1]
        self.start()

    def start(self) -> None:
        fd = self._listener.fileno()
        self._process = subprocess.Popen(
            [sys.executable, "-c", _QEMU, str(fd), "-name", f"guest={_NAME},debug-threads=on"]
            + ["-gdb", f"tcp:{self.host}:{self.port}"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            pass_fds=[fd],
        )
        self._read("ready")

    def tell(self, command: str) -> None:
        assert self._process.stdin is not None
        self._process.stdin.write(f"{command}\n")
        self._process.stdin.flush()
        self._read("ok")

    def _read(self, expected: str) -> None:
        assert self._process.stdout is not None
        assert self._process.stdout.readline().strip() == expected

    def debugger(self) -> socket.socket:
        return socket.create_connection((self.host, self.port))

    def destroy(self) -> None:
        self._process.kill()
        self._process.communicate()

    def close(self) -> None:
        self.destroy()
        self._listener.close()


@pytest.fixture(params=[socket.AF_INET, socket.AF_INET6], ids=["ipv4", "ipv6"])
def qemu(request: pytest.FixtureRequest) -> Generator[_Qemu]:
    try:
        process = _Qemu(request.param)
    except OSError as exc:
        if request.param == socket.AF_INET:
            raise
        pytest.skip(f"this host has no IPv6: {exc}")
    try:
        yield process
    finally:
        process.close()


def test_an_idle_qemu_is_asked_twice(qemu: _Qemu) -> None:
    monitor = _Monitor()
    assert _ask(_port(monitor)) == _DONE
    assert monitor.asked == 2


def test_a_call_waits_in_the_socket_until_qemu_has_read_it(qemu: _Qemu) -> None:
    monitor = _Monitor()
    port = _port(monitor)
    with qemu.debugger() as gdb:
        qemu.tell("accept")
        gdb.sendall(b"$c#63")
        _assert_unproved(_ask(port), f"port {qemu.port} is still open")
    # gdb is gone, and its command is still there.
    _assert_unproved(_ask(port), f"port {qemu.port} is still open")
    assert monitor.asked == 0

    qemu.tell("close")
    assert _ask(port) == _DONE


def test_a_debugger_that_waits_behind_another_one_counts(qemu: _Qemu) -> None:
    port = _port(_Monitor())
    with qemu.debugger():
        qemu.tell("accept")
        qemu.debugger().close()  # ours, which QEMU has not even accepted
        qemu.tell("close")
        _assert_unproved(_ask(port), f"port {qemu.port} is still open")
    qemu.tell("accept")
    qemu.tell("close")
    assert _ask(port) == _DONE


def test_a_destroyed_qemu_ends_the_call(qemu: _Qemu) -> None:
    def hang() -> str:
        raise AssertionError("nobody is left to ask")

    port = _port(_Monitor(hang))
    with qemu.debugger():
        qemu.tell("accept")
        _assert_unproved(_ask(port), "still open")
        qemu.destroy()
        assert _ask(port) == _DONE


def test_a_new_qemu_on_the_same_port_is_not_taken_for_the_old_one(qemu: _Qemu) -> None:
    def restart() -> str:
        qemu.destroy()
        qemu.start()
        return _RUNNING

    monitor = _Monitor(restart)
    port = _port(monitor)
    assert _ask(port).state is WorkState.UNKNOWN
    monitor.answer = lambda: _RUNNING
    assert _ask(port) == _DONE


class _Proc:
    """A copy of the parts of /proc that the check reads."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.add(1, ["/sbin/init"])

    def add(
        self,
        pid: int,
        arguments: list[str],
        *,
        started: int = 100,
        comm: str = "init",
        state: str = "S",
    ) -> Path:
        entry = self.root / str(pid)
        (entry / "net").mkdir(parents=True, exist_ok=True)
        (entry / "cmdline").write_bytes(b"".join(a.encode() + b"\0" for a in arguments))
        (entry / "comm").write_text(f"{comm}\n")
        # A name may contain anything, so the fields are counted from its last parenthesis.
        fields = " ".join([state, *["7"] * 18, str(started), "0"])
        (entry / "stat").write_text(f"{pid} (a ) b) {fields}\n")
        for table in ("tcp", "tcp6"):
            (entry / "net" / table).write_text(_HEADER)
        return entry

    def add_qemu(
        self, pid: int = 50, *, name: str = _NAME, port: int = _PORT, started: int = 100
    ) -> Path:
        arguments = ["/usr/bin/qemu-system-x86_64", "-name", f"guest={name},debug-threads=on"]
        arguments += ["-gdb", f"tcp:127.0.0.1:{port}"]
        return self.add(pid, arguments, started=started, comm="qemu-system-x86")


@pytest.fixture
def proc(tmp_path: Path) -> _Proc:
    return _Proc(tmp_path)


def _connection(state: str, *, local: int = _PORT, remote: int = 5) -> str:
    return f"   0: 0100007F:{local:04X} 0100007F:{remote:04X} {state} 00000000:00000000\n"


@pytest.mark.parametrize("table", ["tcp", "tcp6"])
@pytest.mark.parametrize(
    ("row", "open_"),
    [
        (_connection("01"), True),  # ESTABLISHED
        (_connection("08"), True),  # CLOSE_WAIT
        (_connection("0A"), False),  # LISTEN
        (_connection("06"), False),  # TIME_WAIT
        (_connection("01", local=5, remote=_PORT), False),  # the debugger's end
        (_connection("01", local=_PORT + 1), False),
    ],
)
def test_the_connections_of_qemu_are_counted(
    proc: _Proc, table: str, row: str, open_: bool
) -> None:
    (proc.add_qemu() / "net" / table).write_text(_HEADER + row)
    answer = _ask(_port(_Monitor(), proc.root))
    if open_:
        _assert_unproved(answer, f"port {_PORT} is still open")
    else:
        assert answer == _DONE


def _unreadable(path: Path) -> None:
    """Make every read fail, also for root."""
    path.unlink()
    path.mkdir()


@pytest.mark.parametrize("table", ["tcp", "tcp6"])
def test_a_table_that_cannot_be_read_proves_nothing(proc: _Proc, table: str) -> None:
    _unreadable(proc.add_qemu() / "net" / table)
    _assert_unproved(_ask(_port(_Monitor(), proc.root)), "could not be read")


def test_a_kernel_without_ipv6_has_only_the_other_table(proc: _Proc) -> None:
    tables = proc.add_qemu() / "net"
    (tables / "tcp6").unlink()
    assert _ask(_port(_Monitor(), proc.root)) == _DONE
    (tables / "tcp").unlink()
    _assert_unproved(_ask(_port(_Monitor(), proc.root)), "could not be read")


def test_a_reused_pid_is_not_the_same_qemu(proc: _Proc) -> None:
    proc.add_qemu(started=100)

    def restart() -> str:
        proc.add_qemu(started=200)
        return _RUNNING

    _assert_unproved(_ask(_port(_Monitor(restart), proc.root)), "started again")


def test_a_debugger_that_connects_during_the_check_counts(proc: _Proc) -> None:
    table = proc.add_qemu() / "net" / "tcp"

    def connect() -> str:
        table.write_text(_HEADER + _connection("08"))
        return _RUNNING

    _assert_unproved(_ask(_port(_Monitor(connect), proc.root)), "still open")


def test_only_a_host_whose_processes_can_be_seen_proves_that_there_is_no_qemu(proc: _Proc) -> None:
    assert _ask(_port(_Monitor(), proc.root)) == _DONE
    container = _port(_Monitor(), proc.root, pid_namespace=lambda: "pid:[4026532999]")
    _assert_unproved(_ask(container), "container")
    shutil.rmtree(proc.root / "1")  # as with the mount option hidepid=2, which hides others
    _assert_unproved(_ask(_port(_Monitor(), proc.root)), "could not be read")


def test_a_qemu_that_cannot_be_identified_proves_nothing(proc: _Proc) -> None:
    proc.add_qemu(60, name=f"{_NAME}-other", port=5)
    assert _ask(_port(_Monitor(), proc.root)) == _DONE

    proc.add_qemu(50)
    second = proc.add_qemu(51)
    answer = _ask(_port(_Monitor(), proc.root))
    _assert_unproved(answer, "more than one")
    assert "50" in answer.detail and "51" in answer.detail
    (second / "cmdline").write_bytes(b"/bin/true\0")

    for port in ([], ["-gdb", "unix:/x"], ["-gdb", "tcp::" + "9" * 5000]):
        proc.add(50, ["qemu-system-x86_64", "-name", f"guest={_NAME}", *port])
        _assert_unproved(_ask(_port(_Monitor(), proc.root)), "process 50")


@pytest.mark.parametrize(
    ("state", "tasks", "dead"), [("Z", 1, True), ("Z", 2, False), ("D", 1, False)]
)
def test_an_ending_qemu_counts_until_only_its_exit_code_is_left(
    proc: _Proc, state: str, tasks: int, dead: bool
) -> None:
    ending = proc.add(70, [], comm="qemu-system-x86", state=state)
    for task in range(tasks):
        (ending / "task" / str(70 + task)).mkdir(parents=True)
    answer = _ask(_port(_Monitor(), proc.root))
    if dead:
        assert answer == _DONE
    else:
        _assert_unproved(answer, "QEMU process 70 is ending")


@pytest.mark.parametrize("answer", ["{}", "no JSON", libvirt.libvirtError("lost")])
def test_an_answer_that_is_none_proves_nothing(proc: _Proc, answer: str | Exception) -> None:
    proc.add_qemu()

    def reply() -> str:
        if isinstance(answer, Exception):
            raise answer
        return answer

    _assert_unproved(_ask(_port(_Monitor(reply), proc.root)), "could not ask")


def test_a_hanging_monitor_is_asked_by_one_thread_only(proc: _Proc) -> None:
    proc.add_qemu()
    resume = threading.Event()

    def hang() -> str:
        assert resume.wait(30)
        return _RUNNING

    monitor = _Monitor(hang)
    port = _port(monitor, proc.root, answers_within_s=0.05)
    _assert_unproved(_ask(port), "does not answer")
    _assert_unproved(_ask(port), "earlier question")
    assert monitor.asked == 1

    resume.set()
    deadline = time.monotonic() + 10
    while (answer := _ask(port)) != _DONE and time.monotonic() < deadline:
        time.sleep(0.01)
    assert answer == _DONE


def test_other_changes_are_not_known(proc: _Proc) -> None:
    monitor = _Monitor()
    answer = _ask(_port(monitor, proc.root), "power_off")
    assert answer == WorkAnswer(WorkState.UNKNOWN) and not answer.detail
    assert monitor.asked == 0


def test_the_first_pid_namespace_has_the_number_that_the_check_expects() -> None:
    """The kernel fixes it (PROC_PID_INIT_INO). kthreadd exists in that namespace only."""
    with suppress(OSError):
        if Path("/proc/2/comm").read_text() == "kthreadd\n":
            assert os.readlink("/proc/self/ns/pid") == _FIRST
