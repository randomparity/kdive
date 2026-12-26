"""Tests for the authorize_ssh_key worker handler (ADR-0271, #782; ADR-0289, #963)."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

from kdive.domain.capacity.state import SystemState
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import System
from kdive.domain.operations.jobs import Job, JobKind, JobState
from kdive.jobs import failures
from kdive.jobs.context import invocation_from_job
from kdive.jobs.handlers.connectivity import ssh_authorize
from kdive.jobs.handlers.connectivity.ssh_authorize import (
    _attach_console_tail,
    _raise_on_authorize_failure,
    authorize_ssh_key_handler,
    build_authorize_argv,
)
from kdive.jobs.handlers.connectivity.ssh_reachable import ReachResult
from kdive.jobs.payloads import AuthorizeSshKeyPayload, Authorizing
from kdive.providers.local_libvirt.lifecycle.connect import LocalLibvirtConnect
from kdive.providers.ports.handles import SystemHandle
from kdive.providers.shared.runtime_paths import libvirt_system_handle
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.security.secrets.system_bootstrap_key import ensure_system_bootstrap_key
from tests.support.worker_fence import enqueue_and_claim, run_claimed

_NOW = datetime(2025, 1, 1)
_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5 agent@host"
_CREDENTIAL = SecretStr("unused")


@pytest.fixture
def system_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """Supply the DB metadata boundary only for database-free connector/probe cases."""

    async def get(_conn: object, system_id: UUID) -> System:
        return System(
            id=system_id,
            created_at=_NOW,
            updated_at=_NOW,
            allocation_id=uuid4(),
            state=SystemState.READY,
            provisioning_profile={},
            principal="user",
            project="proj",
        )

    monkeypatch.setattr(ssh_authorize.SYSTEMS, "get", get)
    monkeypatch.setattr(ssh_authorize.queue, "get_by_dedup_key", AsyncMock(return_value=None))
    monkeypatch.setattr(ssh_authorize, "require_free", AsyncMock())
    monkeypatch.setattr(ssh_authorize, "last_change_of_request", AsyncMock(return_value=None))


async def _reachable(_host: str, _port: int) -> ReachResult:
    """A pre-flight probe that reports the guest sshd is reachable (the healthy path)."""
    return ReachResult.ok()


def _probe_returning(result: ReachResult) -> Callable[[str, int], Awaitable[ReachResult]]:
    async def _probe(_host: str, _port: int) -> ReachResult:
        return result

    return _probe


def test_authorize_preflight_uses_its_longer_flow_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, int, float]] = []

    async def _probe(host: str, port: int, *, deadline_s: float) -> ReachResult:
        calls.append((host, port, deadline_s))
        return ReachResult.ok()

    monkeypatch.setattr(ssh_authorize, "_real_probe", _probe)
    assert asyncio.run(ssh_authorize._real_authorize_probe("127.0.0.1", 22022)) == ReachResult.ok()
    assert calls == [("127.0.0.1", 22022, 30.0)]


def _job(public_key: str = _KEY) -> Job:
    return _job_for(uuid4(), public_key=public_key)


def _job_for(system_id: UUID, *, public_key: str = _KEY) -> Job:
    return Job(
        id=uuid4(),
        created_at=_NOW,
        updated_at=_NOW,
        kind=JobKind.AUTHORIZE_SSH_KEY,
        payload={"system_id": str(system_id), "public_key": public_key},
        state=JobState.RUNNING,
        max_attempts=3,
        authorizing={"principal": "user", "agent_session": None, "project": "proj"},
        dedup_key="test",
    )


def _authority_resolver() -> MagicMock:
    """A real local connector whose domain read fails: the authority's domain is invisible."""

    def invisible(_system: SystemHandle) -> tuple[str, int]:
        raise AssertionError("a carried SSH forward must not read the local domain")

    connector = LocalLibvirtConnect(
        resolve_endpoint=lambda _s: ("127.0.0.1", 1234),
        resolve_ssh_endpoint=invisible,
        ssh_connect=lambda _host, _port: True,
    )
    binding = SimpleNamespace(
        kind=ResourceKind.LOCAL_LIBVIRT,
        runtime=SimpleNamespace(connector=connector, system_handle=libvirt_system_handle),
    )
    resolver = MagicMock()
    resolver.binding_for_system = AsyncMock(return_value=binding)
    return resolver


def _resolver(
    endpoint: tuple[str, int] | None, *, raises: BaseException | None = None
) -> MagicMock:
    connector = MagicMock()
    connector.recorded_ssh_endpoint = MagicMock(return_value=endpoint, side_effect=raises)
    binding = SimpleNamespace(
        kind=ResourceKind.LOCAL_LIBVIRT,
        runtime=SimpleNamespace(connector=connector, system_handle=libvirt_system_handle),
    )
    resolver = MagicMock()
    resolver.binding_for_system = AsyncMock(return_value=binding)
    return resolver


def test_argv_is_fixed_and_excludes_the_key() -> None:
    argv = build_authorize_argv("127.0.0.1", 22022, "/tmp/kdive-bootkey-use-x/id")
    assert argv[0] == "ssh"
    assert "root@127.0.0.1" in argv
    assert "22022" in argv
    # The key is NEVER in the argv/command string — ssh would space-join post-host args into one
    # remotely-reparsed string. It travels on stdin instead. The post-host script is a single arg.
    assert _KEY not in argv
    assert argv.count(argv[-1]) == 1
    script = argv[-1]
    assert "flock" in script and "grep -qxF" in script
    assert "read -r key" in script
    assert argv[argv.index("-i") + 1] == "/tmp/kdive-bootkey-use-x/id"


def test_argv_is_exactly_the_fixed_ssh_invocation() -> None:
    # Pin the full argv: the hardening options (BatchMode/IdentitiesOnly/StrictHostKeyChecking/
    # UserKnownHostsFile/ConnectTimeout), the -o/-p/-i flags, and their exact casing are all
    # security-load-bearing.
    assert build_authorize_argv("127.0.0.1", 22022, "/kp") == [
        "ssh",
        "-i",
        "/kp",
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "ConnectTimeout=10",
        "-p",
        "22022",
        "root@127.0.0.1",
        ssh_authorize._REMOTE_SCRIPT,
    ]


def test_argv_targets_the_given_host_for_remote_endpoint() -> None:
    # ADR-0291: a remote System's recorded endpoint host is its ACL'd ssh_addr, not loopback.
    argv = build_authorize_argv("10.0.0.9", 47101, "/tmp/k")
    assert "root@10.0.0.9" in argv
    assert "root@127.0.0.1" not in argv
    assert "47101" in argv


@pytest.mark.usefixtures("system_record")
def test_handler_unprovisioned_is_configuration_error() -> None:
    resolver = _resolver(None)
    with pytest.raises(CategorizedError) as excinfo:
        asyncio.run(
            authorize_ssh_key_handler(
                MagicMock(),
                _job(),
                resolver=resolver,
                secret_registry=SecretRegistry(),
                credential=_CREDENTIAL,
                ssh_exec=lambda _argv, _key: None,
            )
        )
    assert excinfo.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert excinfo.value.details["reason"] == "ssh_not_provisioned"
    # Provider-capability wording, not a stale reprovision remedy (ADR-0281): the local forward is
    # always rendered now, so a None endpoint means the provider exposes no SSH forward.
    assert str(excinfo.value) == (
        "This System's provider exposes no SSH forward; a remote-libvirt instance needs "
        "ssh_addr and ssh_range for direct SSH"
    )
    assert "reprovision" not in str(excinfo.value).lower()


@pytest.mark.usefixtures("system_record")
def test_handler_propagates_absent_domain_distinctly() -> None:
    """A missing domain reaches the job verdict as its own reason (#2502, ADR-0658).

    The handler reads the endpoint outside its try/except, so the provider's distinction survives
    to the worker, which prefixes detail keys into `failure_detail_reason` for the client.
    """
    resolver = _resolver(
        None,
        raises=CategorizedError(
            "System 'kdive-x' has no libvirt domain on this connection",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"reason": "system_domain_not_found"},
        ),
    )
    with pytest.raises(CategorizedError) as excinfo:
        asyncio.run(
            authorize_ssh_key_handler(
                MagicMock(),
                _job(),
                resolver=resolver,
                secret_registry=SecretRegistry(),
                credential=_CREDENTIAL,
                ssh_exec=lambda _argv, _key: None,
            )
        )
    assert excinfo.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert excinfo.value.details["reason"] == "system_domain_not_found"
    assert "libvirt domain" in str(excinfo.value)


# --- Fast-fail pre-flight (#1012): an unreachable guest fails in seconds, terminally, not a
# multi-minute `running`. The pre-flight runs before the bootstrap-key load and the append retry,
# so these supply only the System metadata read; key storage is never reached. ---


@pytest.mark.parametrize(
    ("result", "reason", "detail"),
    [
        (ReachResult.tcp_unreachable(), "unreachable", "unreachable"),
        (ReachResult.missing_banner(), "banner_timeout", "no SSH banner"),
    ],
)
@pytest.mark.usefixtures("system_record")
def test_handler_unreachable_preflight_fails_fast_terminal(
    result: ReachResult, reason: str, detail: str
) -> None:
    resolver = _resolver(("127.0.0.1", 22022))
    ssh_calls: list[int] = []
    probe_calls: list[tuple[str, int]] = []

    def _ssh(_argv: list[str], _key: str) -> None:
        ssh_calls.append(1)

    async def _probe(host: str, port: int) -> ReachResult:
        probe_calls.append((host, port))
        return result

    with pytest.raises(CategorizedError) as excinfo:
        asyncio.run(
            authorize_ssh_key_handler(
                MagicMock(),
                _job(),
                resolver=resolver,
                secret_registry=SecretRegistry(),
                credential=_CREDENTIAL,
                ssh_exec=_ssh,
                probe=_probe,
            )
        )
    exc = excinfo.value
    # Named reason from the shared #1008 vocabulary, not a bare 255…
    assert exc.category is ErrorCategory.TRANSPORT_FAILURE
    assert exc.details["reason"] == reason
    assert exc.details["detail"] == detail
    assert (
        str(exc) == "guest SSH endpoint is unreachable; not attempting the authorized-keys append"
    )
    # …the pre-flight probes the exact recorded endpoint (host, port)…
    assert probe_calls == [("127.0.0.1", 22022)]
    # …terminal so the worker dead-letters instead of requeuing the doomed window (the ~230 s
    # overrun was max_attempts requeues, each burning the ~90 s append window)…
    assert exc.terminal is True
    # …and the append SSH is never attempted on an unreachable guest.
    assert ssh_calls == []


@pytest.mark.usefixtures("system_record")
def test_handler_preflight_reason_survives_failure_context() -> None:
    # The acceptance shape: an unreachable pre-flight surfaces `failure_detail_reason` through the
    # same _failure_context path jobs.get/jobs.wait read — a named reason in seconds, not `running`.
    resolver = _resolver(("127.0.0.1", 22022))
    with pytest.raises(CategorizedError) as excinfo:
        asyncio.run(
            authorize_ssh_key_handler(
                MagicMock(),
                _job(),
                resolver=resolver,
                secret_registry=SecretRegistry(),
                credential=_CREDENTIAL,
                ssh_exec=lambda _argv, _key: None,
                probe=_probe_returning(ReachResult.missing_banner()),
            )
        )
    context = failures.failure_context(excinfo.value, SecretRegistry())
    assert context["failure_detail_reason"] == "banner_timeout"


# Async-DB tests follow the PROVEN in-repo pattern in
# tests/jobs/handlers/test_boot_evidence_run_id.py: a SYNC `def test_(migrated_url)` with an
# inner `async def _run()` driven by `asyncio.run(_run())`. The handler now loads the per-System
# bootstrap key from Postgres (kdive.security.secrets.system_bootstrap_key), so these tests need
# a REAL conn — a MagicMock conn cannot answer a real `SELECT`. The mock-based tests above stay
# mocked because they never reach the load-key call (they fail before it, or don't assert on it).


async def _seed_system(conn: AsyncConnection) -> UUID:
    """Seed the resources -> allocations -> systems FK chain; return the system_id."""
    resource_id, allocation_id, system_id = uuid4(), uuid4(), uuid4()
    await conn.execute(
        "INSERT INTO resources (id, kind, pool, cost_class, status, host_uri) "
        "VALUES (%s, 'local-libvirt', 'default', 'standard', 'available', 'qemu:///system')",
        (resource_id,),
    )
    await conn.execute(
        "INSERT INTO allocations (id, resource_id, state, principal, project) "
        "VALUES (%s, %s, 'granted', 'p', 'proj')",
        (allocation_id, resource_id),
    )
    await conn.execute(
        "INSERT INTO systems (id, allocation_id, state, provisioning_profile, principal, project) "
        "VALUES (%s, %s, 'ready', '{}'::jsonb, 'p', 'proj')",
        (system_id, allocation_id),
    )
    return system_id


async def _claimed(conn: AsyncConnection, system_id: UUID, *, port: int | None = None) -> Job:
    """The System's key job, held by a worker as the handler requires."""
    return await enqueue_and_claim(
        conn,
        JobKind.AUTHORIZE_SSH_KEY,
        AuthorizeSshKeyPayload(system_id=str(system_id), public_key=_KEY, ssh_forward_port=port),
        Authorizing(principal="user", agent_session=None, project="proj"),
        f"{system_id}:authorize_ssh_key",
    )


@pytest.mark.parametrize("carried", [False, True])
@pytest.mark.parametrize("state", ["paused", "tearing_down", "failed", "torn_down"])
def test_handler_refuses_a_system_that_left_ready(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    state: str,
    carried: bool,
) -> None:
    async def _unexpected_probe(_host: str, _port: int) -> ReachResult:
        raise AssertionError("a System that left ready must not be probed")

    def _unexpected_exec(_argv: list[str], _key: str) -> None:
        raise AssertionError("a System that left ready must not be offered its bootstrap key")

    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            async with pool.connection() as conn:
                system_id = await _seed_system(conn)
                await conn.execute("UPDATE systems SET state=%s WHERE id=%s", (state, system_id))
                job = await _claimed(conn, system_id, port=41234 if carried else None)
            async with (
                AsyncConnectionPool(
                    authority_role_dsns("kdive_worker"), min_size=1, max_size=2, open=False
                ) as worker_pool,
                worker_pool.connection() as conn,
            ):
                with pytest.raises(CategorizedError) as caught:
                    await run_claimed(
                        authorize_ssh_key_handler,
                        conn,
                        job,
                        resolver=_authority_resolver(),
                        secret_registry=SecretRegistry(),
                        ssh_exec=_unexpected_exec,
                        probe=_unexpected_probe,
                    )
                assert caught.value.category is ErrorCategory.CONFIGURATION_ERROR
                assert caught.value.details["reason"] == "system_not_ready"

    asyncio.run(_run())


def test_handler_authorizes_via_per_system_key_and_cleans_up_temp_key(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
) -> None:
    async def _run() -> tuple[list[tuple[list[str], str]], Path | None, bool | None]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            async with pool.connection() as conn:
                system_id = await _seed_system(conn)
                await ensure_system_bootstrap_key(conn, system_id, secret_registry=SecretRegistry())
                job = await _claimed(conn, system_id)
                resolver = _resolver(("127.0.0.1", 22022))

                recorded: list[tuple[list[str], str]] = []
                probe_calls: list[tuple[str, int]] = []
                seen_key_path: Path | None = None
                seen_key_existed: bool | None = None

                async def _probe(host: str, port: int) -> ReachResult:
                    probe_calls.append((host, port))
                    return ReachResult.ok()

                def _capture(argv: list[str], key: str) -> None:
                    nonlocal seen_key_path, seen_key_existed
                    recorded.append((argv, key))
                    seen_key_path = Path(argv[argv.index("-i") + 1])
                    seen_key_existed = seen_key_path.exists()

            async with (
                AsyncConnectionPool(
                    authority_role_dsns("kdive_worker"), min_size=1, max_size=2, open=False
                ) as worker_pool,
                worker_pool.connection() as conn,
            ):
                result = await run_claimed(
                    authorize_ssh_key_handler,
                    conn,
                    job,
                    resolver=resolver,
                    secret_registry=SecretRegistry(),
                    ssh_exec=_capture,
                    probe=_probe,
                )
                assert result is None
                assert probe_calls == [("127.0.0.1", 22022)]
                return recorded, seen_key_path, seen_key_existed

    recorded, key_path, key_existed = asyncio.run(_run())
    assert len(recorded) == 1
    argv, key = recorded[0]
    assert "root@127.0.0.1" in argv and "22022" in argv
    assert _KEY not in argv  # not in the command
    assert key == _KEY  # delivered on stdin
    assert key_existed is True  # temp key was materialized during the call
    assert key_path is not None and not key_path.exists()  # and cleaned up after


@pytest.mark.parametrize("recorded_name", [None, "", "retained-provider-target"])
def test_handler_resolves_endpoint_by_domain_name(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    recorded_name: str | None,
) -> None:
    # A persisted custom name wins over the provider's unnamed-System fallback.
    async def _run() -> tuple[str, UUID]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            async with pool.connection() as conn:
                system_id = await _seed_system(conn)
                await conn.execute(
                    "UPDATE systems SET domain_name = %s WHERE id = %s",
                    (recorded_name, system_id),
                )
                await ensure_system_bootstrap_key(conn, system_id, secret_registry=SecretRegistry())
                job = await _claimed(conn, system_id)
                resolver = _resolver(("127.0.0.1", 22022))
                connector = resolver.binding_for_system.return_value.runtime.connector

            async with (
                AsyncConnectionPool(
                    authority_role_dsns("kdive_worker"), min_size=1, max_size=2, open=False
                ) as worker_pool,
                worker_pool.connection() as conn,
            ):
                await run_claimed(
                    authorize_ssh_key_handler,
                    conn,
                    job,
                    resolver=resolver,
                    secret_registry=SecretRegistry(),
                    ssh_exec=lambda _argv, _key: None,
                    probe=_reachable,
                )
                # The binding is resolved with the handler's own (conn, system_id).
                resolver.binding_for_system.assert_awaited_once_with(
                    conn, system_id, invocation=invocation_from_job(job)
                )
                handle = connector.recorded_ssh_endpoint.call_args.args[0]
                return str(handle), system_id

    domain_name, system_id = asyncio.run(_run())
    assert domain_name == (recorded_name or f"kdive-{system_id}")


def test_handler_ssh_failure_propagates_transport_failure(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    def _boom(_argv: list[str], _key: str) -> None:
        raise CategorizedError("ssh down", category=ErrorCategory.TRANSPORT_FAILURE)

    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            async with pool.connection() as conn:
                system_id = await _seed_system(conn)
                await ensure_system_bootstrap_key(conn, system_id, secret_registry=SecretRegistry())
                job = await _claimed(conn, system_id)
                resolver = _resolver(("127.0.0.1", 22022))
            async with (
                AsyncConnectionPool(
                    authority_role_dsns("kdive_worker"), min_size=1, max_size=2, open=False
                ) as worker_pool,
                worker_pool.connection() as conn,
            ):
                with pytest.raises(CategorizedError) as excinfo:
                    await run_claimed(
                        authorize_ssh_key_handler,
                        conn,
                        job,
                        resolver=resolver,
                        secret_registry=SecretRegistry(),
                        ssh_exec=_boom,
                        probe=_reachable,
                    )
                assert excinfo.value.category is ErrorCategory.TRANSPORT_FAILURE

    asyncio.run(_run())


# --- Failure diagnosability (#1008): the authorize failure names *why*, not just exit 255. ---


def _failed_proc(returncode: int, stderr: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["ssh"], returncode=returncode, stdout="", stderr=stderr
    )


@pytest.mark.parametrize(
    ("returncode", "stderr", "reason"),
    [
        (255, "kex_exchange_identification: Connection reset by peer", "banner_timeout"),
        (255, "ssh: connect to host 127.0.0.1 port 22: Connection refused", "connection_refused"),
        (255, "root@127.0.0.1: Permission denied (publickey).", "auth_rejected"),
        (255, "Host key verification failed.", "host_key_mismatch"),
        (1, "grep: authorized_keys: No such file or directory", "remote_command_failed"),
    ],
)
def test_authorize_failure_classifies_reason(returncode: int, stderr: str, reason: str) -> None:
    with pytest.raises(CategorizedError) as excinfo:
        _raise_on_authorize_failure(_failed_proc(returncode, stderr))
    assert excinfo.value.category is ErrorCategory.TRANSPORT_FAILURE
    assert str(excinfo.value) == "ssh authorize-key command failed in the guest"
    assert excinfo.value.details["reason"] == reason
    assert excinfo.value.details["exit_status"] == returncode


def test_authorize_success_does_not_raise() -> None:
    _raise_on_authorize_failure(_failed_proc(0, ""))  # returncode 0 → no error


def test_authorize_banner_timeout_reason_survives_failure_context() -> None:
    # The acceptance case: a forced banner-timeout authorize failure surfaces
    # `failure_detail_reason: banner_timeout` (not just 255) through the same _failure_context
    # path that feeds jobs.get/jobs.wait.
    with pytest.raises(CategorizedError) as excinfo:
        _raise_on_authorize_failure(
            _failed_proc(255, "kex_exchange_identification: Connection reset by peer")
        )
    context = failures.failure_context(excinfo.value, SecretRegistry())
    assert context["failure_detail_reason"] == "banner_timeout"
    assert context["failure_detail_exit_status"] == "255"
    assert "Connection reset by peer" in context["failure_detail_stderr_tail"]


# --- Guest console evidence (#1009, ADR-0306): a guest TRANSPORT_FAILURE carries a bounded,
# redacted console tail so "did sshd start?" is answerable from the failed job alone. ---


def _transport_error() -> CategorizedError:
    return CategorizedError("ssh down", category=ErrorCategory.TRANSPORT_FAILURE)


def test_attach_console_tail_enriches_transport_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    tail_calls: list[tuple[UUID, SecretRegistry]] = []

    async def _tail(sid: UUID, reg: SecretRegistry) -> str:
        tail_calls.append((sid, reg))
        return "systemd[1]: Started OpenSSH server daemon.\n"

    monkeypatch.setattr(ssh_authorize, "redacted_console_tail", _tail)
    exc = _transport_error()
    system_id = uuid4()
    registry = SecretRegistry()

    asyncio.run(_attach_console_tail(exc, system_id, registry))

    assert exc.details["console_tail"] == "systemd[1]: Started OpenSSH server daemon.\n"
    # The tail is read for THIS system with the passed-in registry (not None/some other id).
    assert tail_calls == [(system_id, registry)]


def test_attach_console_tail_skips_non_transport_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _must_not_run(_sid: UUID, _reg: SecretRegistry) -> str:
        raise AssertionError("console tail must not be read for a non-transport failure")

    monkeypatch.setattr(ssh_authorize, "redacted_console_tail", _must_not_run)
    exc = CategorizedError("no key", category=ErrorCategory.CONFIGURATION_ERROR)

    asyncio.run(_attach_console_tail(exc, uuid4(), SecretRegistry()))

    assert "console_tail" not in exc.details


def test_attach_console_tail_best_effort_when_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(_sid: UUID, _reg: SecretRegistry) -> None:
        return None

    monkeypatch.setattr(ssh_authorize, "redacted_console_tail", _none)
    exc = _transport_error()

    asyncio.run(_attach_console_tail(exc, uuid4(), SecretRegistry()))

    assert "console_tail" not in exc.details


@pytest.mark.usefixtures("system_record")
def test_unreachable_preflight_failure_context_carries_console_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The acceptance shape: an unreachable authorize surfaces the guest console tail via the same
    # _failure_context path jobs.get/jobs.wait read — beside the #1008 reason — so an agent can
    # answer "did sshd start?" from the failed job alone, without a second session.
    tail_calls: list[tuple[UUID, SecretRegistry]] = []

    async def _tail(sid: UUID, reg: SecretRegistry) -> str:
        tail_calls.append((sid, reg))
        return "kdive-guest login:  (sshd never Started)\n"

    monkeypatch.setattr(ssh_authorize, "redacted_console_tail", _tail)
    resolver = _resolver(("127.0.0.1", 22022))
    system_id = uuid4()
    registry = SecretRegistry()
    with pytest.raises(CategorizedError) as excinfo:
        asyncio.run(
            authorize_ssh_key_handler(
                MagicMock(),
                _job_for(system_id),
                resolver=resolver,
                secret_registry=registry,
                credential=_CREDENTIAL,
                ssh_exec=lambda _argv, _key: None,
                probe=_probe_returning(ReachResult.missing_banner()),
            )
        )
    context = failures.failure_context(excinfo.value, SecretRegistry())
    assert context["failure_detail_reason"] == "banner_timeout"
    assert context["failure_detail_console_tail"] == "kdive-guest login:  (sshd never Started)\n"
    # The handler enriches with THIS system's tail and its own registry (kills sid/registry drops).
    assert tail_calls == [(system_id, registry)]


def test_handler_no_bootstrap_key_is_configuration_error(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    """No key row (System predates ADR-0289 or was never provisioned) fails closed."""

    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            async with pool.connection() as conn:
                system_id = await _seed_system(conn)  # no ensure_system_bootstrap_key call
                job = await _claimed(conn, system_id)
                resolver = _resolver(("127.0.0.1", 22022))
            async with (
                AsyncConnectionPool(
                    authority_role_dsns("kdive_worker"), min_size=1, max_size=2, open=False
                ) as worker_pool,
                worker_pool.connection() as conn,
            ):
                with pytest.raises(CategorizedError) as excinfo:
                    await run_claimed(
                        authorize_ssh_key_handler,
                        conn,
                        job,
                        resolver=resolver,
                        secret_registry=SecretRegistry(),
                        ssh_exec=lambda _argv, _key: None,
                        probe=_reachable,
                    )
                assert excinfo.value.category is ErrorCategory.CONFIGURATION_ERROR

    asyncio.run(_run())


def test_a_missing_system_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ssh_authorize.SYSTEMS, "get", AsyncMock(return_value=None))
    job = _job()
    resolver = _resolver(("127.0.0.1", 22022))
    with pytest.raises(CategorizedError) as caught:
        asyncio.run(
            authorize_ssh_key_handler(
                MagicMock(),
                job,
                resolver=resolver,
                secret_registry=SecretRegistry(),
                credential=_CREDENTIAL,
            )
        )
    assert caught.value.category is ErrorCategory.NOT_FOUND
    assert caught.value.details == {"object_kind": "system", "object_id": job.payload["system_id"]}
    resolver.binding_for_system.assert_not_awaited()
