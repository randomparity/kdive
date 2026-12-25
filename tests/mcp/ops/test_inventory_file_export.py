"""Lock and audit of ``ops.export_systems_toml(persist=true)`` to a file (#3982).

The write runs in a thread that can outlive its request and its process can die at any point, so
these tests hold the thread inside the file replacement, or end the process there.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import multiprocessing
import os
import threading
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractContextManager, asynccontextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.domain.errors import CategorizedError
from kdive.inventory import writeback
from kdive.mcp.auth import RequestContext
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.ops.inventory import inventory_export
from kdive.security import audit
from kdive.security.authz.rbac import PlatformRole

_OLD = "old = 1\n"
_NEW = "new = 2\n"
_OTHER = "other = 3\n"
_SCOPE = "all-inventory-writeback"
_WAIT_SECONDS = 20.0
_KILLED = 9


def _scope(outcome: str, text: str) -> str:
    return f"{_SCOPE}:{outcome}:sha256:{hashlib.sha256(text.encode()).hexdigest()}"


def _operator(principal: str = "op-1") -> RequestContext:
    return RequestContext(
        principal=principal,
        agent_session="sess-1",
        projects=(),
        roles={},
        platform_roles=frozenset({PlatformRole.PLATFORM_OPERATOR}),
    )


@asynccontextmanager
async def _pool(url: str) -> AsyncGenerator[AsyncConnectionPool]:
    # One connection: an export that kept its snapshot connection could not audit its write.
    async with AsyncConnectionPool(url, min_size=1, max_size=1, timeout=5, open=False) as pool:
        yield pool


async def _export(
    pool: AsyncConnectionPool, path: Path, text: str | None, *, principal: str = "op-1"
) -> ToolResponse:
    return await inventory_export.export_systems_toml(
        pool,
        _operator(principal),
        persist=True,
        document=text,
        resolve_target=lambda: writeback.MountedFileWriteback(path),
    )


def _audit(url: str) -> list[tuple[str, str]]:
    with psycopg.connect(url, autocommit=True) as conn:
        return conn.execute(
            "SELECT principal, scope FROM platform_audit_log ORDER BY ts, id"
        ).fetchall()


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(_WAIT_SECONDS):
        while not condition():
            await asyncio.sleep(0.02)


class _HeldReplace:
    """Stop the write thread just before it replaces the file, until released."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self._real = os.replace
        monkeypatch.setattr(writeback.os, "replace", self)

    def __call__(self, source: str, target: Path) -> None:
        self.entered.set()
        assert self.release.wait(_WAIT_SECONDS)
        self._real(source, target)


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> _HeldReplace:
    return _HeldReplace(monkeypatch)


@pytest.fixture
def target(tmp_path: Path) -> Path:
    path = tmp_path / "systems.toml"
    path.write_text(_OLD)
    return path


def test_attempt_is_committed_before_the_file_changes(
    migrated_url: str, target: Path, held: _HeldReplace
) -> None:
    async def run() -> ToolResponse:
        async with _pool(migrated_url) as pool:
            request = asyncio.create_task(_export(pool, target, _NEW))
            await _until(held.entered.is_set)
            assert _audit(migrated_url) == [("op-1", _scope("attempted", _NEW))]
            assert target.read_text() == _OLD
            held.release.set()
            return await request

    response = asyncio.run(run())
    assert response.status == "ok"
    assert response.data["persisted"] is True
    assert response.data["target"] == "file"
    assert target.read_text() == _NEW
    assert _audit(migrated_url) == [
        ("op-1", _scope("attempted", _NEW)),
        ("op-1", _scope("applied", _NEW)),
    ]


def test_a_concurrent_export_is_refused(
    migrated_url: str, target: Path, held: _HeldReplace
) -> None:
    async def run() -> tuple[ToolResponse, ToolResponse]:
        async with _pool(migrated_url) as pool:
            first = asyncio.create_task(_export(pool, target, _NEW))
            await _until(held.entered.is_set)
            held.entered.clear()
            second = asyncio.create_task(_export(pool, target, _OTHER, principal="op-2"))
            await _until(lambda: second.done() or held.entered.is_set())
            held.release.set()
            return await first, await second

    first, second = asyncio.run(run())
    assert first.status == "ok"
    assert second.error_category == "conflict"
    assert "nothing was written" in str(second.detail)
    assert target.read_text() == _NEW
    assert _audit(migrated_url) == [
        ("op-1", _scope("attempted", _NEW)),
        ("op-2", _SCOPE),
        ("op-1", _scope("applied", _NEW)),
    ]


def test_a_canceled_request_keeps_the_lock_until_its_thread_ends(
    migrated_url: str, target: Path, held: _HeldReplace
) -> None:
    async def run() -> tuple[ToolResponse, ToolResponse]:
        async with _pool(migrated_url) as pool:
            first = asyncio.create_task(_export(pool, target, _NEW))
            await _until(held.entered.is_set)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            held.entered.clear()
            during = asyncio.create_task(_export(pool, target, _OTHER, principal="op-2"))
            await _until(lambda: during.done() or held.entered.is_set())
            assert target.read_text() == _OLD
            held.release.set()
            await _until(lambda: ("op-1", _scope("applied", _NEW)) in _audit(migrated_url))
            assert target.read_text() == _NEW
            refused = await during

            async def retry() -> ToolResponse:
                # The thread releases the lock just after its outcome commits.
                async with asyncio.timeout(_WAIT_SECONDS):
                    while (response := await _export(pool, target, _OTHER)).status != "ok":
                        assert response.error_category == "conflict"
                return response

            return refused, await retry()

    during, after = asyncio.run(run())
    assert during.error_category == "conflict"
    assert after.status == "ok"
    assert target.read_text() == _OTHER


def _export_and_die(url: str, path: Path, *, replace_first: bool) -> None:
    """Run one export in this process and end the process at the file replacement."""
    real = os.replace

    def die(source: str, target: Path) -> None:
        if replace_first:
            real(source, target)
        os._exit(_KILLED)

    vars(writeback.os)["replace"] = die

    async def run() -> None:
        async with _pool(url) as pool:
            await _export(pool, path, _NEW)

    asyncio.run(run())


@pytest.mark.parametrize(("replace_first", "content"), [(False, _OLD), (True, _NEW)])
def test_a_crash_leaves_the_attempt_and_frees_the_lock(
    migrated_url: str, target: Path, replace_first: bool, content: str
) -> None:
    process = multiprocessing.get_context("spawn").Process(
        target=_export_and_die,
        args=(migrated_url, target),
        kwargs={"replace_first": replace_first},
    )
    process.start()
    process.join(60)
    assert process.exitcode == _KILLED

    attempted = _scope("attempted", _NEW)
    assert _audit(migrated_url) == [("op-1", attempted)]
    assert target.read_text() == content
    on_disk = hashlib.sha256(target.read_bytes()).hexdigest()
    assert attempted.endswith(on_disk) is replace_first

    async def run() -> ToolResponse:
        async with _pool(migrated_url) as pool:
            return await _export(pool, target, _OTHER)

    assert asyncio.run(run()).status == "ok"
    assert target.read_text() == _OTHER
    assert _audit(migrated_url)[1:] == [
        ("op-1", _scope("attempted", _OTHER)),
        ("op-1", _scope("applied", _OTHER)),
    ]


def _refuse_audit(monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    real = audit.record_platform

    async def record(conn: Any, *, event: audit.PlatformAuditEvent, **who: Any) -> Any:
        if f":{outcome}:" in event.scope:
            raise psycopg.OperationalError("audit store is down")
        return await real(conn, event=event, **who)

    monkeypatch.setattr(audit, "record_platform", record)


def _export_once(url: str, path: Path, text: str) -> ToolResponse:
    async def run() -> ToolResponse:
        async with _pool(url) as pool:
            return await _export(pool, path, text)

    return asyncio.run(run())


def test_nothing_is_written_when_the_attempt_cannot_be_recorded(
    migrated_url: str,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _refuse_audit(monkeypatch, "attempted")
    response = _export_once(migrated_url, target, _NEW)
    assert response.error_category == "infrastructure_failure"
    assert "nothing was written" in str(response.detail)
    assert "could not save the attempt" in caplog.text
    assert target.read_text() == _OLD
    assert _audit(migrated_url) == []


def test_an_attempt_saved_after_the_wait_ends_does_not_lead_to_a_write(
    migrated_url: str, target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = audit.record_platform
    late: list[asyncio.Task[None]] = []

    async def commit_late(event: audit.PlatformAuditEvent, who: dict[str, Any]) -> None:
        await asyncio.sleep(1)
        async with await psycopg.AsyncConnection.connect(migrated_url) as conn:
            await real(conn, event=event, **who)

    async def record(_conn: Any, *, event: audit.PlatformAuditEvent, **who: Any) -> None:
        late.append(asyncio.create_task(commit_late(event, who)))
        await asyncio.shield(late[0])

    async def run() -> ToolResponse:
        async with _pool(migrated_url) as pool:
            response = await _export(pool, target, _NEW)
            await late[0]
            return response

    monkeypatch.setattr(audit, "record_platform", record)
    monkeypatch.setattr(inventory_export, "_AUDIT_TIMEOUT_SECONDS", 0.2)
    response = asyncio.run(run())
    assert response.error_category == "infrastructure_failure"
    assert target.read_text() == _OLD
    assert _audit(migrated_url) == [("op-1", _scope("attempted", _NEW))]
    asyncio.run(writeback.MountedFileWriteback(target).write(_OTHER))  # The lock is free.


def test_nothing_is_written_when_the_event_loop_is_closed(migrated_url: str, target: Path) -> None:
    async def prepare() -> Any:
        pool = AsyncConnectionPool(migrated_url, open=False)
        return inventory_export._AuditedFileExport(pool, _operator(), _NEW)

    export = asyncio.run(prepare())
    with pytest.raises(CategorizedError, match="nothing was written"):
        asyncio.run(writeback.MountedFileWriteback(target).write_from(export))
    assert target.read_text() == _OLD


def test_a_delayed_export_writes_the_inventory_as_it_is_under_the_lock(
    migrated_url: str, target: Path
) -> None:
    waiting, proceed = asyncio.Event(), asyncio.Event()

    class Delayed(writeback.MountedFileWriteback):
        async def write_from(self, source: AbstractContextManager[str]) -> None:
            waiting.set()
            await proceed.wait()
            await super().write_from(source)

    async def run() -> ToolResponse:
        async with _pool(migrated_url) as pool:
            slow = asyncio.create_task(
                inventory_export.export_systems_toml(
                    pool, _operator(), persist=True, resolve_target=lambda: Delayed(target)
                )
            )
            await waiting.wait()
            async with pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO cost_class_coefficients (cost_class, coeff) VALUES ('added', 2)"
                )
            assert (await _export(pool, target, None)).status == "ok"
            assert '"added"' in target.read_text()
            proceed.set()
            return await slow

    response = asyncio.run(run())
    assert response.status == "ok"
    assert '"added"' in target.read_text()
    assert response.data["toml"] == target.read_text()


def test_a_replaced_file_with_no_recorded_outcome_is_reported(
    migrated_url: str,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _refuse_audit(monkeypatch, "applied")
    response = _export_once(migrated_url, target, _NEW)
    assert response.status == "ok"
    assert response.data["persisted"] is True
    assert response.data["audit_outcome"] == "not_recorded"
    assert response.suggested_next_actions == []
    assert target.read_text() == _NEW
    assert _audit(migrated_url) == [("op-1", _scope("attempted", _NEW))]
    assert _scope("applied", _NEW) in caplog.text


@pytest.mark.parametrize("recordable", [True, False])
def test_a_failed_replacement_is_recorded_and_keeps_its_error(
    migrated_url: str,
    target: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    recordable: bool,
) -> None:
    def full(_source: str, _target: Path) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(writeback.os, "replace", full)
    if not recordable:
        _refuse_audit(monkeypatch, "failed")
    response = _export_once(migrated_url, target, _NEW)
    assert response.error_category == "configuration_error"
    assert "No space left on device" in str(response.detail)
    assert target.read_text() == _OLD
    expected = [("op-1", _scope("attempted", _NEW))]
    if recordable:
        expected.append(("op-1", _scope("failed", _NEW)))
    assert _audit(migrated_url) == expected
    assert (_scope("failed", _NEW) in caplog.text) is not recordable


@pytest.mark.parametrize("text", ['base_image = "REPLACE_ME_base_image"\n', "x = 1\n" * 100_000])
def test_a_refused_document_makes_no_attempt(migrated_url: str, target: Path, text: str) -> None:
    response = _export_once(migrated_url, target, text)
    assert response.error_category == "configuration_error"
    assert target.read_text() == _OLD
    assert _audit(migrated_url) == [("op-1", _SCOPE)]
