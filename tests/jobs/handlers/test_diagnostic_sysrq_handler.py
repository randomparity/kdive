"""Tests for the diagnostic_sysrq worker job handler (ADR-0285, #925).

Drives ``diagnostic_sysrq_handler`` directly with an in-memory object store and a migrated
Postgres connection. The fake Control port appends the guest's SysRq dump to the console log
file the handler polls, so capture, redaction, no-output, retry idempotency, and the
state-change guard are all exercised without a live guest.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.storage import (
    ArtifactWriteRequest,
    FetchedArtifact,
    HeadResult,
    StoredArtifact,
)
from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import ALLOCATIONS, SYSTEMS
from kdive.domain.capacity.state import AllocationState, JobState, SystemState
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import Allocation, System
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.handlers.control import diagnostic_sysrq
from kdive.jobs.provider_context import take_provider_kind
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.resource_registration import register_discovered_resource
from kdive.providers.local_libvirt import console as local_console
from kdive.providers.local_libvirt.discovery import LocalLibvirtDiscovery
from kdive.providers.ports.console import ConsoleWindowRead
from kdive.providers.ports.handles import SystemHandle
from kdive.providers.shared.runtime_paths import domain_name_for
from kdive.security.audit import args_digest
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.store.objectstore import ObjectStore
from tests.clock import STORE_MTIME
from tests.mcp.systems_support import provider_resolver
from tests.providers.local_libvirt.fakes import FakeLibvirtConn

_WORKER_DSN: ContextVar[str] = ContextVar("diagnostic_sysrq_worker_dsn")


@pytest.fixture(autouse=True)
def _bind_worker_dsn(authority_role_dsns: Callable[[str], str]) -> Iterator[None]:
    """Run this module's handler act helpers as the real worker LOGIN."""
    token = _WORKER_DSN.set(authority_role_dsns("kdive_worker"))
    try:
        yield
    finally:
        _WORKER_DSN.reset(token)


_DT = datetime(2026, 1, 1, tzinfo=UTC)


class _FakeStore:
    """In-memory object store recording every put so idempotency is assertable by key."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, Sensitivity, str]] = {}
        self.put_calls: list[str] = []

    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
        key = request.key()
        self.objects[key] = (request.data, request.sensitivity, request.retention_class)
        self.put_calls.append(key)
        etag = hashlib.sha256(request.data).hexdigest()
        return StoredArtifact(
            key, etag, request.sensitivity, request.retention_class, version_id="test-version"
        )

    def get_artifact(self, key: str, _etag: str | None) -> FetchedArtifact:
        data, sensitivity, retention = self.objects[key]
        return FetchedArtifact(data, sensitivity, retention)

    def head(self, key: str) -> HeadResult | None:
        """Serve the etag ``put_artifact`` derived, so ADR-0519's delete fence is testable."""
        if key not in self.objects:
            return None
        data, sensitivity, _retention = self.objects[key]
        return HeadResult(
            size_bytes=len(data),
            checksum_sha256=None,
            etag=hashlib.sha256(data).hexdigest(),
            sensitivity=sensitivity,
            last_modified=STORE_MTIME,
            version_id="test-version",
        )


class _FakeControl:
    """Records the injected trigger and appends the guest dump to the console log (or nothing)."""

    def __init__(self, log: Path, dump: bytes) -> None:
        self._log = log
        self._dump = dump
        self.calls: list[tuple[str, str]] = []

    def diagnostic_sysrq(self, domain_name: str, trigger: str) -> None:
        self.calls.append((domain_name, trigger))
        if self._dump:
            with self._log.open("ab") as handle:
                handle.write(self._dump)


class _RecordingControl:
    """A Control port that only records the injected SysRq (remote injects, no local log file)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def diagnostic_sysrq(self, domain_name: str, trigger: str) -> None:
        self.calls.append((domain_name, trigger))


class _SeqReader:
    """A ConsoleReader returning each window in turn, then repeating the last (ADR-0429)."""

    def __init__(self, windows: list[ConsoleWindowRead]) -> None:
        self._windows = windows
        self._i = 0
        self.calls: list[tuple[UUID, int]] = []

    async def read_window(
        self, conn: object, system_id: UUID, start_index: int = 0
    ) -> ConsoleWindowRead:
        self.calls.append((system_id, start_index))
        window = self._windows[min(self._i, len(self._windows) - 1)]
        self._i += 1
        return window


async def _seed_ready_system(
    pool: AsyncConnectionPool, state: SystemState, *, domain_name: str | None = "kdive-x"
) -> UUID:
    disc = LocalLibvirtDiscovery(
        host_uri="qemu:///system", connect=lambda: FakeLibvirtConn(), concurrent_allocation_cap=2
    )
    async with pool.connection() as conn:
        res = await register_discovered_resource(
            conn, disc.list_resources()[0], pool="local-libvirt", cost_class="local"
        )
        alloc = await ALLOCATIONS.insert(
            conn,
            Allocation(
                id=uuid4(),
                created_at=_DT,
                updated_at=_DT,
                principal="user-1",
                project="proj",
                resource_id=res.id,
                state=AllocationState.GRANTED,
            ),
        )
        system = await SYSTEMS.insert(
            conn,
            System(
                id=uuid4(),
                created_at=_DT,
                updated_at=_DT,
                principal="user-1",
                project="proj",
                allocation_id=alloc.id,
                state=state,
                provisioning_profile={},
                domain_name=domain_name,
            ),
        )
    return system.id


async def _audit_rows(pool: AsyncConnectionPool, system_id: UUID) -> list[tuple]:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT tool, object_kind, transition, args_digest, project FROM audit_log "
            "WHERE object_id = %s",
            (system_id,),
        )
        return list(await cur.fetchall())


def _job(system_id: UUID, command: str) -> Job:
    return Job(
        id=uuid4(),
        created_at=_DT,
        updated_at=_DT,
        kind=JobKind.DIAGNOSTIC_SYSRQ,
        payload={"system_id": str(system_id), "command": command},
        state=JobState.RUNNING,
        max_attempts=3,
        authorizing={"principal": "user-1", "agent_session": None, "project": "proj"},
        dedup_key=f"{system_id}:diagnostic_sysrq:{command}:x",
    )


async def _run(
    pool: AsyncConnectionPool,
    store: _FakeStore,
    control: _FakeControl,
    job: Job,
    *,
    secret_registry: SecretRegistry | None = None,
) -> str | None:
    resolver = provider_resolver(controller=control)
    del pool
    async with (
        AsyncConnectionPool(_WORKER_DSN.get(), min_size=1, max_size=2, open=False) as worker_pool,
        worker_pool.connection() as conn,
    ):
        return await diagnostic_sysrq.diagnostic_sysrq_handler(
            conn,
            job,
            resolver=resolver,
            secret_registry=secret_registry or SecretRegistry(),
            artifact_store=cast(ObjectStore, store),
        )


async def _artifact_rows(pool: AsyncConnectionPool, system_id: UUID) -> list[tuple[str, str, str]]:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT object_key, sensitivity, retention_class FROM artifacts "
            "WHERE owner_kind = 'systems' AND owner_id = %s",
            (system_id,),
        )
        return [(r[0], r[1], r[2]) for r in await cur.fetchall()]


def _pool(url: str) -> AsyncConnectionPool:
    return AsyncConnectionPool(url, min_size=1, max_size=2, open=False)


def test_captures_redacted_artifact_and_returns_its_id(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    log = tmp_path / "console.log"
    log.write_bytes(b"boot log\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)
    control = _FakeControl(log, b"SysRq : Show Blocked State\n task list...\n")

    async def _go() -> dict[str, object]:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool, SystemState.READY)
            job = _job(system_id, "show_blocked_tasks")
            resolver = provider_resolver(controller=control)
            runtime = replace(
                resolver.resolve(ResourceKind.LOCAL_LIBVIRT),
                system_handle=lambda _id, _name: SystemHandle("sysrq-target"),
            )
            resolver = ProviderResolver({ResourceKind.LOCAL_LIBVIRT: runtime})
            async with pool.connection() as conn:
                result_ref = await diagnostic_sysrq.diagnostic_sysrq_handler(
                    conn,
                    job,
                    resolver=resolver,
                    secret_registry=SecretRegistry(),
                    artifact_store=cast(ObjectStore, _FakeStore()),
                )
                provider_kind = take_provider_kind()
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute("SELECT id FROM artifacts WHERE owner_id = %s", (system_id,))
                art_ids = [str(r[0]) for r in await cur.fetchall()]
            return {
                "result_ref": result_ref,
                "rows": await _artifact_rows(pool, system_id),
                "calls": control.calls,
                "provider_kind": provider_kind,
                "audit": await _audit_rows(pool, system_id),
                "art_ids": art_ids,
                "system_id": system_id,
            }

    out = asyncio.run(_go())
    system_id = out["system_id"]

    assert out["calls"] == [("sysrq-target", "w")]  # show_blocked_tasks -> trigger 'w'
    assert out["provider_kind"] == "local-libvirt"
    rows = cast(list[tuple[str, str, str]], out["rows"])
    assert len(rows) == 1
    object_key, sensitivity, retention = rows[0]
    assert "/sysrq-diagnostic-" in object_key  # object name carries the job id
    assert sensitivity == "redacted"
    assert retention == "console"
    # The returned result_ref is exactly the stored artifact's id (not str(None)).
    assert out["result_ref"] is not None
    assert out["art_ids"] == [out["result_ref"]]
    # Exactly one audit row with the exact tool/object/transition/args/project.
    assert out["audit"] == [
        (
            "control.diagnostic_sysrq",
            "systems",
            "sysrq:show_blocked_tasks",
            args_digest({"system_id": str(system_id), "command": "show_blocked_tasks"}),
            "proj",
        )
    ]


def test_handler_uses_derived_domain_when_system_unnamed(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A System with no stored domain_name resolves the domain via domain_name_for(system.id);
    # that derived name (not None) is what the SysRq is injected against.
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    log = tmp_path / "console.log"
    log.write_bytes(b"boot log\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)
    control = _FakeControl(log, b"SysRq : Show Memory\n dump\n")

    async def _go() -> tuple[list[tuple[str, str]], UUID]:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool, SystemState.READY, domain_name=None)
            await _run(pool, _FakeStore(), control, _job(system_id, "show_memory"))
            return control.calls, system_id

    calls, system_id = asyncio.run(_go())
    assert calls == [(domain_name_for(system_id), "m")]


def test_dump_secret_is_redacted_in_the_stored_object(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    log = tmp_path / "console.log"
    log.write_bytes(b"boot\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)
    control = _FakeControl(log, b"dump password=hunter2 more\n")
    store = _FakeStore()

    async def _go() -> None:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool, SystemState.READY)
            await _run(pool, store, control, _job(system_id, "show_memory"))

    asyncio.run(_go())

    stored = b"".join(data for data, _s, _r in store.objects.values())
    assert b"hunter2" not in stored
    assert b"[REDACTED]" in stored


def test_dump_with_invalid_utf8_is_decoded_with_replacement(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A SysRq dump carrying an invalid UTF-8 byte must decode via "replace" (U+FFFD), never
    # "strict" (raises) or a bogus error-handler name (LookupError) — it is raw console output.
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    log = tmp_path / "console.log"
    log.write_bytes(b"boot\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)
    control = _FakeControl(log, b"SysRq dump \xff garbage \xfe end\n")
    store = _FakeStore()

    async def _go() -> str | None:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool, SystemState.READY)
            return await _run(pool, store, control, _job(system_id, "show_memory"))

    result_ref = asyncio.run(_go())
    assert result_ref is not None
    stored = b"".join(data for data, _s, _r in store.objects.values())
    assert "�" in stored.decode("utf-8")


def test_no_console_output_fails_configuration_error(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(diagnostic_sysrq, "MAX_POLLS", 2)
    log = tmp_path / "console.log"
    log.write_bytes(b"boot\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)
    control = _FakeControl(log, b"")  # guest emits nothing

    async def _go() -> None:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool, SystemState.READY)
            await _run(pool, _FakeStore(), control, _job(system_id, "show_memory"))

    with pytest.raises(CategorizedError) as excinfo:
        asyncio.run(_go())
    assert excinfo.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert excinfo.value.details["reason"] == "no_console_output"
    assert str(excinfo.value) == "no console output after SysRq injection"
    # ADR-0318: sysrq is System-addressed (no per-Run config gate), so its kernel-config
    # requirement is surfaced in the runtime no-output remediation instead.
    assert excinfo.value.details["remediation"] == (
        "build the guest kernel with CONFIG_MAGIC_SYSRQ=y (see "
        "resource://kdive/contracts/external-build) and the SysRq input path of "
        "its architecture (a PS/2 keyboard driver, i8042/atkbd, on x86_64; hvc0 "
        "as a kernel console on local-libvirt ppc64le), and enable kernel.sysrq in "
        "the guest for this command"
    )


def test_disabled_sysrq_fails_configuration_error_and_stores_nothing(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    log = tmp_path / "console.log"
    log.write_bytes(b"boot\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)
    # kernel.sysrq restricted: the op is rejected but the console still grows.
    control = _FakeControl(log, b"sysrq: This sysrq operation is disabled.\n")
    store = _FakeStore()

    async def _go() -> list[tuple[str, str, str]]:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool, SystemState.READY)
            with pytest.raises(CategorizedError) as excinfo:
                await _run(pool, store, control, _job(system_id, "show_memory"))
            assert excinfo.value.category is ErrorCategory.CONFIGURATION_ERROR
            assert excinfo.value.details["reason"] == "sysrq_disabled"
            assert str(excinfo.value) == (
                "the guest rejected the SysRq (kernel.sysrq restricts this operation)"
            )
            assert excinfo.value.details["remediation"] == (
                "permit this SysRq in the guest's kernel.sysrq bitmask "
                "(e.g. sysctl kernel.sysrq=1 or set the bit for this command)"
            )
            return await _artifact_rows(pool, system_id)

    rows = asyncio.run(_go())

    assert rows == []  # rejected op stores no boot-console noise
    assert store.put_calls == []


def test_replayed_handler_run_does_not_duplicate_the_row(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    log = tmp_path / "console.log"
    log.write_bytes(b"boot\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)
    control = _FakeControl(log, b"dump\n")

    async def _go() -> tuple[str | None, str | None, list[tuple[str, str, str]]]:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool, SystemState.READY)
            job = _job(system_id, "show_memory")  # same job replayed
            store = _FakeStore()
            first = await _run(pool, store, control, job)
            second = await _run(pool, store, control, job)
            rows = await _artifact_rows(pool, system_id)
            return first, second, rows

    first, second, rows = asyncio.run(_go())

    assert first == second  # stable result_ref across the retry
    assert len(rows) == 1  # insert-if-absent: no duplicate row


def test_system_not_ready_fails_system_changed_state(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    log = tmp_path / "console.log"
    log.write_bytes(b"boot\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)
    control = _FakeControl(log, b"dump\n")

    seen: dict[str, UUID] = {}

    async def _go() -> None:
        async with _pool(migrated_url) as pool:
            await pool.open()
            seen["sid"] = await _seed_ready_system(pool, SystemState.PROVISIONING)
            await _run(pool, _FakeStore(), control, _job(seen["sid"], "show_memory"))

    with pytest.raises(CategorizedError) as excinfo:
        asyncio.run(_go())
    assert excinfo.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert excinfo.value.details["reason"] == "system_changed_state"
    assert str(excinfo.value) == "system left the ready local-libvirt state during SysRq capture"
    assert excinfo.value.details["system_id"] == str(seen["sid"])


def test_handler_reads_console_for_its_own_system(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The console delta must be captured from THIS System's console log; a hardcoded/None id would
    # read the wrong (or no) guest's console. Record the id console_log_path is resolved for.
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    log = tmp_path / "console.log"
    log.write_bytes(b"boot log\n")
    seen: list[UUID] = []

    def _console_path(sid: UUID) -> Path:
        seen.append(sid)
        return log

    monkeypatch.setattr(local_console, "console_log_path", _console_path)
    control = _FakeControl(log, b"SysRq : Show Blocked State\n task list...\n")

    async def _go() -> UUID:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool, SystemState.READY)
            job = _job(system_id, "show_blocked_tasks")
            resolver = provider_resolver(controller=control)
            async with pool.connection() as conn:
                await diagnostic_sysrq.diagnostic_sysrq_handler(
                    conn,
                    job,
                    resolver=resolver,
                    secret_registry=SecretRegistry(),
                    artifact_store=cast(ObjectStore, _FakeStore()),
                )
            return system_id

    system_id = asyncio.run(_go())
    assert seen  # the console path is resolved at least once
    assert set(seen) == {system_id}  # always this System's id, never None


def test_remote_captures_dump_via_console_read_seam(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A remote provider (console.reader_factory set, ADR-0433) reads the dump back through the
    # ADR-0429 strict seam instead of a worker-local file: the seam supplies cumulative bytes that
    # grow past the pre-injection mark and stabilize. Injection still goes through the Control port.
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    control = _RecordingControl()
    boot = b"boot\n"
    grown = boot + b"SysRq : Show Memory\n dump\n"
    reader = _SeqReader([ConsoleWindowRead(boot, 1, True), ConsoleWindowRead(grown, 2, True)])
    store = _FakeStore()

    async def _go() -> tuple[str | None, list[tuple[str, str]], UUID, list[tuple[str, str, str]]]:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool, SystemState.READY)
            resolver = provider_resolver(controller=control, console_reader=reader)
            async with pool.connection() as conn:
                ref = await diagnostic_sysrq.diagnostic_sysrq_handler(
                    conn,
                    _job(system_id, "show_memory"),
                    resolver=resolver,
                    secret_registry=SecretRegistry(),
                    artifact_store=cast(ObjectStore, store),
                )
            return ref, control.calls, system_id, await _artifact_rows(pool, system_id)

    ref, calls, system_id, rows = asyncio.run(_go())

    assert calls == [("kdive-x", "m")]  # injection routed through the Control port
    # The seam is always read for THIS System's console, never None.
    assert reader.calls and all(sid == system_id for sid, _ in reader.calls)
    assert ref is not None
    assert len(rows) == 1
    stored = b"".join(data for data, _s, _r in store.objects.values())
    assert b"Show Memory" in stored  # the dump captured from the seam is what got stored


def test_remote_unpumped_console_raises_configuration_error(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One-shot SysRq treats an un-pumped console as fatal (ADR-0433): a pumped=False window means
    # the console source is unreachable, so it must not masquerade as an empty capture. The read
    # raises before injection, so the Control port is never called.
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    control = _RecordingControl()
    reader = _SeqReader([ConsoleWindowRead(b"", 0, False)])
    store = _FakeStore()

    async def _go() -> None:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool, SystemState.READY)
            resolver = provider_resolver(controller=control, console_reader=reader)
            async with pool.connection() as conn:
                await diagnostic_sysrq.diagnostic_sysrq_handler(
                    conn,
                    _job(system_id, "show_memory"),
                    resolver=resolver,
                    secret_registry=SecretRegistry(),
                    artifact_store=cast(ObjectStore, store),
                )

    with pytest.raises(CategorizedError) as excinfo:
        asyncio.run(_go())
    assert excinfo.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert excinfo.value.details["reason"] == "console_not_pumped"
    assert control.calls == []  # never injected — fail fast before touching the guest
    assert store.put_calls == []  # no empty artifact stored


def test_unsupported_provider_fails_capability_configuration_error(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A provider that does not advertise supports_diagnostic_sysrq is refused at the handler
    # with a capability-shaped configuration_error (ADR-0427), not an identity check.
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    log = tmp_path / "console.log"
    log.write_bytes(b"boot\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)
    control = _FakeControl(log, b"dump\n")

    async def _go() -> None:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool, SystemState.READY)
            resolver = provider_resolver(controller=control, supports_diagnostic_sysrq=False)
            async with pool.connection() as conn:
                await diagnostic_sysrq.diagnostic_sysrq_handler(
                    conn,
                    _job(system_id, "show_memory"),
                    resolver=resolver,
                    secret_registry=SecretRegistry(),
                    artifact_store=cast(ObjectStore, _FakeStore()),
                )

    with pytest.raises(CategorizedError) as excinfo:
        asyncio.run(_go())
    assert excinfo.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert excinfo.value.details["reason"] == "diagnostic_sysrq_unsupported"
    # The fake Control port is never invoked once the capability gate refuses.
    assert control.calls == []


def _advisory_locks_held_by(url: str, backend_pid: int) -> int:
    """Count advisory locks ``backend_pid`` holds, probed from a **second**, sync connection.

    Synchronous because it is called from inside ``put_artifact``, which the handler runs on a
    worker thread via ``asyncio.to_thread``; and from a second backend because probing on the
    connection under test would perturb the transaction being measured.
    """
    with psycopg.connect(url, autocommit=True) as probe, probe.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = %s",
            (backend_pid,),
        )
        row = cur.fetchone()
    assert row is not None
    return int(row[0])


async def _locks_visible_while_one_is_held(url: str) -> int:
    """Control for :func:`_advisory_locks_held_by`: what it reports while a lock IS held.

    Without this, a ``locks_at_put == [0]`` assertion would pass just as happily if the probe
    could never see an advisory lock at all.
    """
    async with (
        await psycopg.AsyncConnection.connect(url) as conn,
        conn.transaction(),
        advisory_xact_lock(conn, LockScope.SYSTEM, uuid4()),
    ):
        return await asyncio.to_thread(_advisory_locks_held_by, url, conn.info.backend_pid)


class _LockProbingStore(_FakeStore):
    """A store that records the handler's own advisory-lock count at the moment of each PUT."""

    def __init__(self, url: str) -> None:
        super().__init__()
        self._url = url
        self.backend_pid: int | None = None
        self.locks_at_put: list[int] = []
        self.deleted: list[str] = []

    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
        assert self.backend_pid is not None, "the test must publish the handler's backend pid"
        self.locks_at_put.append(_advisory_locks_held_by(self._url, self.backend_pid))
        return super().put_artifact(request)

    def delete_version(self, key: str, _version_id: str) -> None:
        self.deleted.append(key)
        self.objects.pop(key, None)


class _TearingDownStore(_LockProbingStore):
    """Drives the System out of READY from a second backend while the PUT is in flight."""

    def __init__(self, url: str, system_id: UUID) -> None:
        super().__init__(url)
        self._system_id = system_id

    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
        with psycopg.connect(self._url, autocommit=True) as teardown:
            teardown.execute(
                "UPDATE systems SET state = 'torn_down' WHERE id = %s", (self._system_id,)
            )
        return super().put_artifact(request)


async def _run_probing(pool, store, control, job):
    """Drive the handler the way the worker dispatches it, exposing its backend pid to the store.

    ``set_autocommit(True)`` mirrors ``JobWorker._run_handler`` and is load-bearing, not
    incidental: on a pooled non-autocommit connection the handler's ``conn.transaction()`` blocks
    are savepoints inside one implicit transaction that the pool ends, so a
    ``pg_advisory_xact_lock`` would outlive every block regardless of where the PUT sits
    (ADR-0506/ADR-0516). Only under the worker's dispatch does releasing the lock mean anything.
    """
    resolver = provider_resolver(controller=control)
    del pool
    async with (
        AsyncConnectionPool(_WORKER_DSN.get(), min_size=1, max_size=2, open=False) as worker_pool,
        worker_pool.connection() as conn,
    ):
        await conn.set_autocommit(True)
        store.backend_pid = conn.info.backend_pid
        try:
            return await diagnostic_sysrq.diagnostic_sysrq_handler(
                conn,
                job,
                resolver=resolver,
                secret_registry=SecretRegistry(),
                artifact_store=cast(ObjectStore, store),
            )
        finally:
            await conn.set_autocommit(False)


def test_put_artifact_holds_no_advisory_lock(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The capture PUT runs with the per-System lock released (#1725).

    ``SYSTEM`` is the contended scope — teardown, boot and console rotation serialize on it — so
    a PUT held under it bounds all of them by object-store latency. The control probe pins that
    the same query *does* report a lock when one is held, so the zero is a released lock rather
    than a blind probe.
    """
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    log = tmp_path / "console.log"
    log.write_bytes(b"boot log\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)
    control = _FakeControl(log, b"SysRq : Show Blocked State\n task list...\n")
    store = _LockProbingStore(migrated_url)

    async def _go():
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool, SystemState.READY)
            ref = await _run_probing(pool, store, control, _job(system_id, "show_blocked_tasks"))
            return (
                ref,
                await _artifact_rows(pool, system_id),
                await _locks_visible_while_one_is_held(migrated_url),
            )

    ref, rows, held = asyncio.run(_go())
    assert held >= 1  # the probe can see an advisory lock when one is held
    assert store.locks_at_put == [0]  # ...and saw none held while the dump was being written
    assert ref is not None  # the capture still completed and registered its row
    assert len(rows) == 1


def test_teardown_during_put_discards_the_unregistered_object(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A System leaving READY while the PUT is in flight registers no row and deletes the object.

    ``_reclaim_sysrq_artifacts`` selects the keys to delete *from the artifacts rows*, so an
    object with no row survives the teardown that was supposed to reclaim it — permanently.
    """
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    log = tmp_path / "console.log"
    log.write_bytes(b"boot log\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)
    control = _FakeControl(log, b"SysRq : Show Blocked State\n task list...\n")
    seen: dict[str, object] = {}

    async def _go():
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool, SystemState.READY)
            store = _TearingDownStore(migrated_url, system_id)
            job = _job(system_id, "show_blocked_tasks")
            seen["store"] = store
            key = f"local/systems/{system_id}/sysrq-diagnostic-{job.id}"
            seen["key"] = key
            with pytest.raises(CategorizedError) as excinfo:
                await _run_probing(pool, store, control, job)
            seen["rows"] = await _artifact_rows(pool, system_id)
            return excinfo.value

    err = asyncio.run(_go())
    store = cast(_TearingDownStore, seen["store"])
    assert err.details["reason"] == "system_changed_state"  # the state guard still fails the job
    assert store.deleted == [seen["key"]]  # exactly the key this attempt wrote
    assert store.objects == {}  # the object did not survive the aborted registration
    assert seen["rows"] == []


def test_discard_failure_does_not_mask_the_changed_state_error(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store fault on the compensating delete is swallowed: the state error is still raised."""
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    log = tmp_path / "console.log"
    log.write_bytes(b"boot log\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)
    control = _FakeControl(log, b"SysRq : Show Blocked State\n task list...\n")

    class _UndeletableStore(_TearingDownStore):
        def delete_version(self, key: str, _version_id: str) -> None:
            self.deleted.append(key)
            raise CategorizedError(
                "delete_object failed", category=ErrorCategory.INFRASTRUCTURE_FAILURE
            )

    seen: dict[str, object] = {}

    async def _go():
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool, SystemState.READY)
            store = _UndeletableStore(migrated_url, system_id)
            seen["store"] = store
            with pytest.raises(CategorizedError) as excinfo:
                await _run_probing(pool, store, control, _job(system_id, "show_blocked_tasks"))
            return excinfo.value

    err = asyncio.run(_go())
    store = cast(_UndeletableStore, seen["store"])
    assert store.deleted  # the compensating delete was attempted
    assert err.details["reason"] == "system_changed_state"  # ...and did not become the outcome


# --- Two concurrent attempts of one job (#1725 H1) -------------------------------------


class _RacingStore(_LockProbingStore):
    """Drives the H1 interleaving: leave READY during the first PUT, park in the first ``head``.

    A lapsed lease lets two attempts of one job run at once (``jobs/worker.py`` names the
    "mid-job reclaim and double-run" it cannot rule out), and ``SystemState.READY`` is not
    monotonic — PAUSED and RESTORING return to it (ADR-0378). So an attempt whose phase 3 was
    refused can be holding a compensating delete for a key a peer attempt then registers. The
    park in ``head`` is where the delete's etag fence is evaluated, so it is the seam that
    decides whether that peer's object survives.
    """

    def __init__(self, url: str, system_id: UUID) -> None:
        super().__init__(url)
        self._system_id = system_id
        self.head_arrived = threading.Event()
        self.release_head = threading.Event()
        self.head_probed: list[str] = []
        self._left_ready = False
        self._parked = False

    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
        if not self._left_ready:
            self._left_ready = True
            with psycopg.connect(self._url, autocommit=True) as pauser:
                pauser.execute(
                    "UPDATE systems SET state = 'paused' WHERE id = %s", (self._system_id,)
                )
        return super().put_artifact(request)

    def head(self, key: str):
        self.head_probed.append(key)
        if not self._parked:
            self._parked = True
            self.head_arrived.set()
            self.release_head.wait(timeout=30)
        return super().head(key)


async def _row_etag(pool: AsyncConnectionPool, object_key: str) -> str:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute("SELECT etag FROM artifacts WHERE object_key = %s", (object_key,))
        row = await cur.fetchone()
    assert row is not None
    return str(row[0])


async def _run_attempt(pool, store, control, job):
    """One worker-shaped attempt, on its own connection (autocommit, as the worker dispatches)."""
    resolver = provider_resolver(controller=control)
    async with pool.connection() as conn:
        await conn.set_autocommit(True)
        store.backend_pid = conn.info.backend_pid
        try:
            return await diagnostic_sysrq.diagnostic_sysrq_handler(
                conn,
                job,
                resolver=resolver,
                secret_registry=SecretRegistry(),
                artifact_store=cast(ObjectStore, store),
            )
        finally:
            await conn.set_autocommit(False)


def test_concurrent_attempt_registering_the_key_survives_the_discard(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused attempt must not delete the object a peer attempt's committed row describes.

    Attempt A is refused (the System left READY mid-PUT) and enters its compensating delete,
    parking at the etag fence. The System returns to READY and attempt B registers ``row_B`` for
    the same key, overwriting the object with B's bytes. A must then leave that object alone:
    deleting it would leave a committed row pointing at nothing, and the reclaim sweeps are
    row-driven, so nothing would ever detect it.
    """
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    log = tmp_path / "console.log"
    log.write_bytes(b"boot log\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)
    control = _FakeControl(log, b"SysRq : Show Blocked State\n task list...\n")
    seen: dict[str, object] = {}

    async def _go():
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4, open=False) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool, SystemState.READY)
            store = _RacingStore(migrated_url, system_id)
            job = _job(system_id, "show_blocked_tasks")
            seen["store"] = store
            key = f"local/systems/{system_id}/sysrq-diagnostic-{job.id}"
            seen["key"] = key
            task_a = asyncio.create_task(_run_attempt(pool, store, control, job))
            await asyncio.to_thread(store.head_arrived.wait, 30)
            # The System comes back; B is now free to register the key A is about to delete.
            async with pool.connection() as conn:
                await conn.execute("UPDATE systems SET state = 'ready' WHERE id = %s", (system_id,))
            seen["ref_b"] = await _run_attempt(pool, store, control, job)
            store.release_head.set()
            with pytest.raises(CategorizedError) as excinfo:
                await task_a
            seen["rows"] = await _artifact_rows(pool, system_id)
            seen["row_etag"] = await _row_etag(pool, key)
            return excinfo.value

    err = asyncio.run(_go())
    store = cast(_RacingStore, seen["store"])
    key = cast(str, seen["key"])
    assert err.details["reason"] == "system_changed_state"  # A still fails, as it must
    assert store.head_probed == [key]  # A's discard reached the etag fence...
    assert store.deleted == []  # ...and declined to delete
    assert key in store.objects  # the peer's object survived
    assert seen["ref_b"] is not None  # B registered its row
    rows = cast(list, seen["rows"])
    assert len(rows) == 1
    # The surviving row and the surviving object describe each other — the whole point.
    assert seen["row_etag"] == hashlib.sha256(store.objects[key][0]).hexdigest()


class _StallingSysrqStore(_FakeStore):
    """Parks the FIRST ``put_artifact`` until released, so a peer attempt can overtake it."""

    def __init__(self) -> None:
        super().__init__()
        self.first_put_arrived = threading.Event()
        self.release_first_put = threading.Event()
        self._stalled = False

    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
        if not self._stalled:
            self._stalled = True
            self.first_put_arrived.set()
            self.release_first_put.wait(timeout=30)
        return super().put_artifact(request)


def test_etag_repair_survives_the_changed_state_raise(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The repair must commit even on the sub-path that then fails the job.

    This is the one site whose phase 3 *raises*, and psycopg discards a transaction on any
    exception leaving its block — so a repair written inside that block would be rolled back and
    the row left describing bytes the object no longer holds, which is precisely the drift the
    repair exists to remove. Attempt A passes phase 1, parks in its PUT while B registers the
    key, and finds the System no longer READY at phase 3: it must repair the row *and* raise.
    """
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.0)
    log = tmp_path / "console.log"
    log.write_bytes(b"boot log\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)
    control = _FakeControl(log, b"SysRq : Show Blocked State\n task list...\n")
    store = _StallingSysrqStore()
    seen: dict[str, object] = {}

    async def _go():
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=4, open=False) as pool:
            await pool.open()
            system_id = await _seed_ready_system(pool, SystemState.READY)
            job = _job(system_id, "show_blocked_tasks")
            key = f"local/systems/{system_id}/sysrq-diagnostic-{job.id}"
            seen["key"] = key
            task_a = asyncio.create_task(_run_attempt(pool, store, control, job))
            await asyncio.to_thread(store.first_put_arrived.wait, 30)
            # B registers the key while A is parked, so A's phase 3 will find a peer's row...
            seen["ref_b"] = await _run_attempt(pool, store, control, job)
            # ...and the System leaves READY, so A's phase 3 takes the raising sub-path.
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE systems SET state = 'paused' WHERE id = %s", (system_id,)
                )
            store.release_first_put.set()
            with pytest.raises(CategorizedError) as excinfo:
                await task_a
            seen["row_etag"] = await _row_etag(pool, key)
            seen["rows"] = await _artifact_rows(pool, system_id)
            return excinfo.value

    err = asyncio.run(_go())
    key = cast(str, seen["key"])
    assert err.details["reason"] == "system_changed_state"  # the job still fails, as it must
    assert seen["ref_b"] is not None
    assert cast(list, seen["rows"]) != []  # B's row survived
    # A's PUT landed after B's, so the object holds A's bytes and the row must say so — the
    # repair was written on a path that goes on to raise, and must not have been rolled back.
    assert seen["row_etag"] == hashlib.sha256(store.objects[key][0]).hexdigest()
