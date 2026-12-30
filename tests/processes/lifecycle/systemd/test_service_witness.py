"""The root witness that records each start and end of the server and reconciler (#3989).

The caller, its socket, the kernel's answer about it and the database are real. What systemd says
about the unit, and the cgroup of the caller, are files and values of the test.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import re
import socket
import subprocess
import sys
import threading
from collections.abc import Awaitable, Callable, Iterator
from hashlib import sha256
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

from kdive.config.core_settings import SERVICE_RUN_SOCKET
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.processes import reconciler, server
from kdive.processes.lifecycle import service_run
from kdive.processes.lifecycle.service_run import request_service_run
from kdive.processes.lifecycle.systemd import service_witness
from kdive.processes.lifecycle.systemd.service_witness import Host, read_dsn, serve
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.conftest import _RoleDsns

UNIT = "kdive-server.service"
BOOT = "33333333-3333-4333-8333-333333333333"
OTHER = 1
END_SCRIPT = Path(__file__).resolve().parents[4] / "deploy/systemd/bin/kdive-service-run-end"


class FakeSystemd:
    """One unit, whose main process is this test process until a test says otherwise."""

    def __init__(self, tmp: Path, owner_url: str, witness_dsn: str) -> None:
        self.tmp, self.owner_url, self.dsn = tmp, owner_url, witness_dsn
        self.state = tmp / "state"
        self.state.mkdir()
        self.cgroup = f"/system.slice/{UNIT}"
        (tmp / "cg" / self.cgroup[1:]).mkdir(parents=True)
        boot = tmp / "proc/sys/kernel/random/boot_id"
        boot.parent.mkdir(parents=True)
        boot.write_text(BOOT + "\n")
        self.starts()

    def starts(self) -> UUID:
        """Let systemd start the unit; return the ID of that start."""
        self.run = uuid4()
        self.shown = {
            "InvocationID": self.run.hex,
            "MainPID": str(os.getpid()),
            "ControlPID": "0",
            "SubState": "running",
            "ControlGroup": self.cgroup,
        }
        self.contains(os.getpid())
        return self.run

    def stops(self) -> None:
        """Let the main process end, and this process be the unit's ``ExecStopPost``."""
        self.shown |= {"MainPID": "0", "ControlPID": str(os.getpid()), "SubState": "stop-post"}

    def contains(self, *pids: int, path: str | None = None) -> None:
        (self.tmp / "cg" / self.cgroup[1:] / "cgroup.procs").write_text(
            "".join(f"{pid}\n" for pid in pids)
        )
        for pid in pids:
            (self.tmp / "proc" / str(pid)).mkdir(exist_ok=True)
            (self.tmp / "proc" / str(pid) / "cgroup").write_text(f"0::{path or self.cgroup}\n")

    def ask(self, request: str) -> dict[str, str]:
        """Send one request from this process over a socket pair."""
        ours, theirs = socket.socketpair()
        with ours, theirs:
            ours.sendall(request.encode() + b"\n")
            self.serve(theirs)
            return json.loads(ours.recv(4096))

    def serve(self, connection: Any) -> None:
        host = Host(lambda _name: self.shown, self.tmp / "proc", self.tmp / "cg")
        serve(connection, host, self.state, lambda: self.dsn)

    def rows(self) -> dict[UUID, tuple[Any, ...]]:
        """Return host, boot, service, credential hash and whether it ended, for each run."""
        with psycopg.connect(self.owner_url) as conn:
            found = conn.execute(
                "SELECT id, host, boot_id, service, credential_hash, ended_at IS NOT NULL "
                "FROM service_runs"
            ).fetchall()
        return {row[0]: tuple(row[1:]) for row in found}

    def ended(self) -> dict[UUID, bool]:
        return {run: row[-1] for run, row in self.rows().items()}


@pytest.fixture
def systemd(tmp_path: Path, migrated_url: str, authority_role_dsns: _RoleDsns) -> FakeSystemd:
    return FakeSystemd(tmp_path, migrated_url, authority_role_dsns("kdive_lifecycle_witness"))


@pytest.fixture(autouse=True)
def dumpable() -> Iterator[None]:
    """Undo what a recorded start does to the memory of this test process."""
    yield
    service_run.ctypes.CDLL(None).prctl(4, 1, 0, 0, 0)


@pytest.fixture
def configured(systemd: FakeSystemd, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Serve one connection on a real socket, whose path the process gets from its unit."""
    path = systemd.tmp / "w.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen()
        listener.settimeout(20)

        def one() -> None:
            connection, _address = listener.accept()
            with connection:
                systemd.serve(connection)

        monkeypatch.setenv(SERVICE_RUN_SOCKET.name, str(path))
        server = threading.Thread(target=one)
        server.start()
        yield
        server.join(20)
    assert not server.is_alive()


@pytest.mark.usefixtures("configured")
def test_a_start_is_recorded_before_the_process_gets_its_secret(systemd: FakeSystemd) -> None:
    registry = SecretRegistry()
    credential = asyncio.run(request_service_run(registry))
    get_dumpable = 3
    assert service_run.ctypes.CDLL(None).prctl(get_dumpable, 0, 0, 0, 0) == 0
    assert credential is not None
    secret = credential.get_secret_value()
    assert systemd.rows() == {
        systemd.run: (
            socket.gethostname(),
            BOOT,
            "server",
            sha256(secret.encode()).digest(),
            False,
        )
    }
    assert secret in registry.snapshot()
    kept = "".join(p.read_text() for p in systemd.state.iterdir())
    assert systemd.run.hex in kept.replace("-", "") and secret not in kept


@pytest.mark.usefixtures("configured")
def test_a_process_whose_start_is_not_recorded_fails(systemd: FakeSystemd) -> None:
    systemd.dsn = "postgresql://nobody@127.0.0.1:1/none"
    with pytest.raises(CategorizedError, match="did not record this start") as raised:
        asyncio.run(request_service_run(SecretRegistry()))
    assert raised.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert "kdive-service-witness" in str(raised.value.details)


def test_a_process_without_a_witness_runs_without_a_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SERVICE_RUN_SOCKET.name, raising=False)
    assert asyncio.run(request_service_run(SecretRegistry())) is None


@pytest.mark.parametrize("process", [server, reconciler], ids=lambda module: module.__name__)
def test_each_service_asks_for_its_run_before_it_does_anything(
    process: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Asked(Exception):
        pass

    async def ask(_registry: SecretRegistry) -> None:
        raise Asked

    monkeypatch.setattr(process, "request_service_run", ask)
    monkeypatch.setattr(process, "install_stop", lambda: None, raising=False)
    monkeypatch.setattr(process, "create_pool", lambda **_: pytest.fail("the pool came first"))
    registry, telemetry = SecretRegistry(), cast(Any, None)
    with pytest.raises(Asked):
        if process is server:
            asyncio.run(server.run_server("", 0, registry, telemetry, trace_enabled=False))
        else:
            asyncio.run(reconciler.run_reconciler(registry, telemetry))


def test_the_server_gives_its_debugger_the_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    class Built(Exception):
        pass

    secret = SecretStr("secret")

    async def ask(_registry: SecretRegistry) -> SecretStr:
        return secret

    async def runtime(*, body: Callable[..., Awaitable[None]], **_: Any) -> None:
        await body(None, None, None)

    def build(_pool: Any, *, service_credential: SecretStr | None = None, **_: Any) -> None:
        assert service_credential is secret
        raise Built

    monkeypatch.setattr(server, "request_service_run", ask)
    monkeypatch.setattr(server, "create_pool", lambda: None)
    monkeypatch.setattr(server, "run_process_runtime", runtime)
    monkeypatch.setattr("kdive.mcp.assembly.app.build_app", build)
    with pytest.raises(Built):
        asyncio.run(
            server.run_server("", 0, SecretRegistry(), cast(Any, None), trace_enabled=False)
        )


def test_the_secret_is_given_only_once_for_each_start(systemd: FakeSystemd) -> None:
    assert "credential" in systemd.ask("start")
    before = systemd.rows()
    assert "already has" in systemd.ask("start")["error"]
    assert systemd.rows() == before


def _a_child(systemd: FakeSystemd) -> None:
    systemd.shown["MainPID"] = str(OTHER)


def _a_user_unit_with_the_same_name(systemd: FakeSystemd) -> None:
    systemd.contains(os.getpid(), path=f"/user.slice/user-1000.slice/user@1000.service/{UNIT}")


def _another_unit(systemd: FakeSystemd) -> None:
    systemd.contains(os.getpid(), path="/system.slice/other.service")


@pytest.mark.parametrize(
    "caller", [_a_child, _a_user_unit_with_the_same_name, _another_unit], ids=lambda c: c.__name__
)
def test_only_the_main_process_of_a_known_system_unit_gets_a_secret(
    systemd: FakeSystemd, caller: Callable[[FakeSystemd], None]
) -> None:
    caller(systemd)
    assert set(systemd.ask("start")) == {"error"}
    assert systemd.rows() == {}


def test_a_caller_that_has_exited_gets_nothing(systemd: FakeSystemd) -> None:
    with subprocess.Popen([sys.executable, "-c", ""]) as child:
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        systemd.contains(child.pid)
        systemd.shown["MainPID"] = str(child.pid)
        host = Host(lambda _name: systemd.shown, systemd.tmp / "proc", systemd.tmp / "cg")
        pidfd = os.pidfd_open(child.pid)
        try:
            with pytest.raises(service_witness.Refused):
                service_witness.answer(b"start\n", pidfd, host, systemd.state, systemd.dsn)
        finally:
            os.close(pidfd)
    assert systemd.rows() == {}


def test_a_caller_that_exits_while_it_is_checked_gets_nothing(systemd: FakeSystemd) -> None:
    """Its PID may belong to another process by then, so what was looked up proves nothing."""
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as child:
        stdin = child.stdin
        assert stdin is not None
        systemd.contains(child.pid)
        systemd.shown["MainPID"] = str(child.pid)

        looks = 0

        def show(_name: str) -> dict[str, str]:
            nonlocal looks
            looks += 1
            if looks == 2:  # the first look names the unit, the second one checks the caller
                stdin.close()
                os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
            return systemd.shown

        host = Host(show, systemd.tmp / "proc", systemd.tmp / "cg")
        pidfd = os.pidfd_open(child.pid)
        try:
            with pytest.raises(service_witness.Refused):
                service_witness.answer(b"start\n", pidfd, host, systemd.state, systemd.dsn)
        finally:
            os.close(pidfd)
    assert looks == 2
    assert systemd.rows() == {}


def test_the_end_is_recorded_when_nothing_of_the_unit_is_left(systemd: FakeSystemd) -> None:
    systemd.ask("start")
    assert "error" in systemd.ask("end")  # the main process is still there
    systemd.stops()
    systemd.contains(os.getpid(), OTHER)
    assert "error" in systemd.ask("end")
    assert systemd.ended() == {systemd.run: False}
    systemd.contains(os.getpid())
    assert systemd.ask("end") == {}
    assert systemd.ended() == {systemd.run: True}


def test_an_end_that_waited_does_not_end_the_next_start(
    systemd: FakeSystemd, monkeypatch: pytest.MonkeyPatch
) -> None:
    systemd.ask("start")
    first = systemd.run
    systemd.stops()
    lock = service_witness.open_runs
    begun: list[UUID] = []

    def overtaken(state: Path, unit: str) -> Any:
        monkeypatch.setattr(service_witness, "open_runs", lock)
        begun.append(systemd.starts())
        assert "credential" in systemd.ask("start")
        return lock(state, unit)

    monkeypatch.setattr(service_witness, "open_runs", overtaken)
    assert "error" in systemd.ask("end")
    assert systemd.ended() == {first: True, begun[0]: False}


def test_a_start_makes_up_for_an_end_that_was_missed(systemd: FakeSystemd) -> None:
    systemd.ask("start")
    first, second = systemd.run, systemd.starts()
    assert "credential" in systemd.ask("start")
    assert systemd.ended() == {first: True, second: False}


def test_a_start_is_listed_before_it_is_recorded(systemd: FakeSystemd) -> None:
    boot = systemd.tmp / "proc/sys/kernel/random/boot_id"
    boot.write_text("")
    assert "error" in systemd.ask("start")
    assert systemd.rows() == {}
    listed = systemd.state / f"{UNIT}.json"
    assert json.loads(listed.read_text()) == [str(systemd.run)]
    boot.write_text(BOOT)
    second = systemd.starts()
    systemd.ask("start")
    assert json.loads(listed.read_text()) == [str(second)]


def test_a_run_stays_open_while_one_of_its_processes_is_left(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str]
) -> None:
    systemd.ask("start")
    first, second = systemd.run, systemd.starts()
    systemd.contains(os.getpid(), OTHER)
    assert "credential" in systemd.ask("start")
    assert systemd.ended() == {first: False, second: False}
    assert "still has a process of an earlier start" in capsys.readouterr().err
    third = systemd.starts()
    systemd.ask("start")
    assert systemd.ended() == {first: True, second: True, third: False}


@pytest.mark.parametrize("released", [True, False])
def test_an_open_transaction_delays_the_end_but_not_the_next_start(
    systemd: FakeSystemd, monkeypatch: pytest.MonkeyPatch, released: bool
) -> None:
    systemd.ask("start")
    first = systemd.run
    systemd.stops()
    monkeypatch.setattr(service_witness, "_END_SECONDS", 20.0 if released else 0.3)
    with psycopg.connect(systemd.owner_url, autocommit=True) as conn:
        conn.execute("ALTER FUNCTION record_service_end(uuid) SET lock_timeout = '100ms'")
    with psycopg.connect(systemd.owner_url) as holder:
        holder.execute("SELECT 1 FROM service_runs WHERE id = %s FOR SHARE", (first,))
        if released:
            timer = threading.Timer(0.5, holder.rollback)
            timer.start()
            systemd.ask("end")
            timer.join()
            assert systemd.ended() == {first: True}
            return
        systemd.ask("end")
        second = systemd.starts()
        assert "credential" in systemd.ask("start")
        assert systemd.ended() == {first: False, second: False}
    third = systemd.starts()
    systemd.ask("start")
    assert systemd.ended() == {first: True, second: True, third: False}


@pytest.mark.parametrize(("reply", "status"), [(b"{}\n", 0), (b'{"error": "no"}\n', 1), (b"", 1)])
def test_the_stop_command_of_the_unit_asks_for_the_end(
    tmp_path: Path, reply: bytes, status: int
) -> None:
    path = tmp_path / "w.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen()
        listener.settimeout(20)
        with subprocess.Popen(
            [sys.executable, "-I", str(END_SCRIPT)], env={SERVICE_RUN_SOCKET.name: str(path)}
        ) as command:
            connection, _address = listener.accept()
            with connection:
                assert connection.recv(16) == b"end\n"
                connection.sendall(reply)
            assert command.wait(20) == status


def test_the_installer_uses_the_same_command_to_ask_for_a_check(tmp_path: Path) -> None:
    path = tmp_path / "w.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen()
        listener.settimeout(20)
        with subprocess.Popen(
            [sys.executable, "-I", str(END_SCRIPT), "--check"],
            env={SERVICE_RUN_SOCKET.name: str(path)},
            stderr=subprocess.PIPE,
            text=True,
        ) as command:
            connection, _address = listener.accept()
            with connection:
                assert connection.recv(16) == b"check\n"
                connection.sendall(b'{"error": "no"}\n')
            _out, shown = command.communicate(timeout=20)
    assert command.returncode == 1
    assert shown == "the service witness cannot record the starts of services: no\n"


def test_a_check_records_nothing_and_needs_no_unit(systemd: FakeSystemd) -> None:
    systemd.contains(os.getpid(), path="/system.slice/other.service")
    assert systemd.ask("check") == {}
    assert systemd.rows() == {}


def test_a_check_finds_a_login_that_may_not_record(
    systemd: FakeSystemd, authority_role_dsns: _RoleDsns
) -> None:
    systemd.dsn = authority_role_dsns("kdive_server")
    role = "the database login does not have the role kdive_lifecycle_witness"
    assert systemd.ask("check") == {"error": role}


def test_a_check_finds_a_database_without_the_schema(systemd: FakeSystemd) -> None:
    systemd.dsn = make_conninfo(systemd.dsn, dbname="postgres")
    reply = systemd.ask("check")
    assert reply == {"error": "the database did not accept the request (UndefinedFunction)"}


@pytest.mark.parametrize("service", ["server", "reconciler"])
def test_the_units_of_the_live_stack_are_known(systemd: FakeSystemd, service: str) -> None:
    systemd.cgroup = f"/system.slice/kdive-live-{service}.service"
    (systemd.tmp / "cg" / systemd.cgroup[1:]).mkdir()
    run = systemd.starts()
    reply = systemd.ask("start")
    assert list(reply) == ["credential"], reply
    assert systemd.rows()[run][2] == service


def _private(tmp_path: Path) -> Path:
    (tmp_path / "a/b").mkdir(parents=True, mode=0o755)
    file = tmp_path / "a/b/dsn"
    file.write_text("host=db password=secret\n")
    file.chmod(0o600)
    return file


def _read(tmp_path: Path) -> str:
    return read_dsn(Path("a/b/dsn"), root=tmp_path, owner=os.getuid())


def test_the_witness_reads_a_private_file(tmp_path: Path) -> None:
    _private(tmp_path)
    assert _read(tmp_path) == "host=db password=secret"
    with pytest.raises(PermissionError):
        read_dsn(Path("a/b/dsn"), root=tmp_path, owner=os.getuid() + 1)


@pytest.mark.parametrize("fault", ["directory", "readable", "link", "linked-directory", "hardlink"])
def test_the_witness_refuses_a_file_that_others_could_read_or_replace(
    tmp_path: Path, fault: str
) -> None:
    file = _private(tmp_path)
    if fault == "directory":
        (tmp_path / "a").chmod(0o775)
    elif fault == "readable":
        file.chmod(0o640)
    elif fault == "hardlink":
        (tmp_path / "again").hardlink_to(file)
    else:
        target = file if fault == "link" else file.parent
        moved = target.rename(tmp_path / "moved")
        target.symlink_to(moved)
    with pytest.raises(OSError) as raised:
        _read(tmp_path)
    if fault == "directory":
        assert str(raised.value).startswith(f"{tmp_path / 'a'} must belong to root")


@pytest.mark.parametrize(
    "content", [b"", b"postgresql:///db?password=secret%zz", b"password=a secret", b"secret\xff"]
)
def test_a_broken_connection_string_is_not_shown(tmp_path: Path, content: bytes) -> None:
    _private(tmp_path).write_bytes(content)
    with pytest.raises(ValueError, match="has no connection string") as raised:
        _read(tmp_path)
    assert "secret" not in str(raised.value)


@pytest.mark.parametrize("wrong_host", ["secret@db.invalid", "secret..db"])
def test_a_connection_error_shows_only_its_type(
    systemd: FakeSystemd, capsys: pytest.CaptureFixture[str], wrong_host: str
) -> None:
    """In ``u:a@b@host`` the password ends at the first ``@``, and the rest becomes the host."""
    systemd.dsn = "postgresql://" + f"u:a@{wrong_host}/db"
    reply = systemd.ask("start")
    shown = capsys.readouterr().err
    assert re.fullmatch(r"the database did not accept the request \(\w+Error\)", reply["error"])
    assert shown == reply["error"] + "\n"
    assert "secret" not in shown


class _OldKernel(socket.socket):
    def getsockopt(self, *_args: Any) -> Any:
        raise OSError(errno.ENOPROTOOPT, "Protocol not available")


def test_an_old_kernel_is_named_as_the_reason(systemd: FakeSystemd) -> None:
    ours, theirs = socket.socketpair()
    with ours, _OldKernel(fileno=theirs.detach()) as old:
        systemd.serve(old)
        reply = json.loads(ours.recv(4096))
    assert reply == {"error": "the service witness needs Linux 6.5 or later"}
