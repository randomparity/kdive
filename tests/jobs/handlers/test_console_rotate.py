"""Tests for the console_rotate worker job handler (local rotation, #892).

Drives ``console_rotate_handler`` directly with an in-memory object store (the handler's
object-store boundary) and a migrated Postgres connection (the artifacts row boundary), so the
behaviors verified are: redacted gzip parts stored + rows registered, sidecar advanced, idempotent
retry (insert-if-absent), best-effort degrade on a console-read permission wall, and a boot-id
change starting a new part generation.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import threading
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.console.cursor import ZERO, read_cursor
from kdive.artifacts.console.rotation import RotationState, rotate
from kdive.artifacts.storage import (
    ArtifactWriteRequest,
    HeadResult,
    StoredArtifact,
)
from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.handlers.console import console_rotate
from kdive.jobs.payloads import Authorizing, ConsoleRotatePayload
from kdive.providers.local_libvirt.lifecycle import storage
from kdive.providers.shared import runtime_paths
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.effects import ClaimLost
from kdive.store.objectstore import ObjectStore
from tests.clock import STORE_MTIME
from tests.support.worker_fence import enqueue_and_claim, run_claimed

_CONSOLE = b"console-line payload bytes\n" * 6000  # ~158 KiB -> several rotation parts (64 KiB)
_WORKER_DSN: ContextVar[str] = ContextVar("console_rotate_worker_dsn")


@pytest.fixture(autouse=True)
def _bind_worker_dsn(authority_role_dsns: Callable[[str], str]) -> Iterator[None]:
    """Run this module's handler act helpers as the real worker LOGIN."""
    token = _WORKER_DSN.set(authority_role_dsns("kdive_worker"))
    try:
        yield
    finally:
        _WORKER_DSN.reset(token)


class _FakeStore:
    """In-memory object store recording every put so idempotency can be asserted by key."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, Sensitivity, str, str | None]] = {}
        self.put_calls: list[str] = []
        self.deleted: list[str] = []
        self.backend_pid: int | None = None

    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
        key = request.key()
        self.objects[key] = (
            request.data,
            request.sensitivity,
            request.retention_class,
            request.content_encoding,
        )
        self.put_calls.append(key)
        etag = hashlib.sha256(request.data).hexdigest()
        return StoredArtifact(
            key, etag, request.sensitivity, request.retention_class, version_id="test-version"
        )

    def head(self, key: str) -> HeadResult | None:
        if key not in self.objects:
            return None
        data, sensitivity, _retention, enc = self.objects[key]
        return HeadResult(
            size_bytes=len(data),
            # The real store's etag identifies the bytes, and ADR-0519's compensating delete
            # compares it against what the attempt wrote — a constant here would make that
            # fence untestable, so derive it the same way ``put_artifact`` does.
            checksum_sha256=None,
            etag=hashlib.sha256(data).hexdigest(),
            sensitivity=sensitivity,
            content_encoding=enc,
            last_modified=STORE_MTIME,
            version_id="test-version",
        )

    def delete_version(self, key: str, version_id: str) -> None:
        self.deleted.append(key)
        self.objects.pop(key, None)

    def part_puts(self) -> list[str]:
        return [k for k in self.put_calls if "console-part-" in k]


def _boot(log: Path, data: bytes) -> None:
    """Start the guest as the provider does, and let the new boot write ``data``."""
    storage._prepare_console_log(log)
    log.write_bytes(data)


def _write_console(tmp_path: Path, system_id: UUID, data: bytes) -> Path:
    log = tmp_path / f"{system_id}.log"
    _boot(log, data)
    return log


async def _seed_system(pool: AsyncConnectionPool, system_id: UUID, state: str) -> None:
    """Insert an allocation + System row so the handler's live-state guard has a row to read."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO allocations (state, principal, project) "
            "VALUES ('requested', 'tester', 'local') RETURNING id"
        )
        row = await cur.fetchone()
        assert row is not None
        await cur.execute(
            "INSERT INTO systems (id, allocation_id, state, provisioning_profile, "
            "principal, project) VALUES (%s, %s, %s, '{}'::jsonb, 'tester', 'local')",
            (system_id, row[0], state),
        )


async def _claim(pool: AsyncConnectionPool, system_id: UUID) -> Job:
    async with pool.connection() as conn:
        return await enqueue_and_claim(
            conn,
            JobKind.CONSOLE_ROTATE,
            ConsoleRotatePayload(system_id=str(system_id)),
            Authorizing(principal="reconciler", project="local"),
            f"console_rotate:{system_id}:{uuid4()}",
        )


async def _run_handler(pool: AsyncConnectionPool, store: _FakeStore, system_id: UUID) -> str | None:
    """Claim a rotation and run it as the worker does: under its role and in autocommit."""
    job = await _claim(pool, system_id)
    async with await psycopg.AsyncConnection.connect(_WORKER_DSN.get()) as conn:
        store.backend_pid = conn.info.backend_pid
        return await run_claimed(
            console_rotate.console_rotate_handler,
            conn,
            job,
            artifact_store=cast(ObjectStore, store),
        )


async def _cursor(pool: AsyncConnectionPool, system_id: UUID) -> RotationState:
    async with pool.connection() as conn:
        return await read_cursor(conn, system_id)


async def _row_keys(pool: AsyncConnectionPool, system_id: UUID) -> list[str]:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT object_key FROM artifacts WHERE owner_kind = 'systems' AND owner_id = %s "
            "ORDER BY object_key",
            (system_id,),
        )
        return [row[0] for row in await cur.fetchall()]


def _name(key: str) -> str:
    """The name of a part without the id of its attempt."""
    return key.rsplit("/", 1)[1][:-37]


def _expected_parts() -> list[tuple[str, bytes]]:
    """Independent oracle: the pure rotate() parts the handler must store, keyed by name."""
    redact = console_rotate._make_redactor(SecretRegistry())
    result = rotate(ZERO, _CONSOLE, "any", redact)
    return [(console_rotate.part_object_name(p.gen, p.index), p.redacted) for p in result.parts]


def test_growing_console_seals_redacted_gzip_parts_and_advances_cursor(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_id = uuid4()
    log = _write_console(tmp_path, system_id, _CONSOLE)
    monkeypatch.setattr(console_rotate, "console_log_path", lambda _sid: log)
    expected = _expected_parts()
    assert expected, "fixture console must exceed the 64 KiB rotation threshold"

    async def _run() -> tuple[_FakeStore, list[str], RotationState]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            await _seed_system(pool, system_id, "ready")
            store = _FakeStore()
            await _run_handler(pool, store, system_id)
            await _run_handler(pool, store, system_id)  # nothing new to save
            return store, await _row_keys(pool, system_id), await _cursor(pool, system_id)

    store, row_keys, state = asyncio.run(_run())

    assert set(row_keys) == set(store.objects) and len(row_keys) == len(expected)
    for key, (name, redacted) in zip(sorted(row_keys), expected, strict=True):
        assert key.startswith(f"local/systems/{system_id}/") and _name(key) == name
        data, sensitivity, retention, encoding = store.objects[key]
        assert (sensitivity, retention, encoding) == (Sensitivity.REDACTED, "console", "gzip")
        assert gzip.decompress(data) == redacted
    assert state.plaintext_offset == len(_CONSOLE)
    assert state.boot_id == log.with_suffix(".boot").read_text()
    assert state.next_index == len(expected)


def test_best_effort_when_console_unreadable_registers_no_parts(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_id = uuid4()

    def _raise(_path: Path) -> bytes:
        raise CategorizedError(
            "failed to read console log",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"operation": "read_console_log"},
        )

    monkeypatch.setattr(console_rotate, "console_log_path", lambda _sid: Path("/nonexistent.log"))
    monkeypatch.setattr(runtime_paths, "read_console_log", _raise)

    async def _run() -> tuple[str | None, list[str], list[str]]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            await _seed_system(pool, system_id, "ready")
            store = _FakeStore()
            result = await _run_handler(pool, store, system_id)
            rows = await _row_keys(pool, system_id)
        return result, rows, store.part_puts()

    result, rows, part_puts = asyncio.run(_run())

    assert result is None
    assert rows == []
    assert part_puts == []


def test_the_next_boot_starts_new_part_generation(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_id = uuid4()
    log = _write_console(tmp_path, system_id, _CONSOLE)
    monkeypatch.setattr(console_rotate, "console_log_path", lambda _sid: log)

    async def _run() -> list[str]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            await _seed_system(pool, system_id, "ready")
            store = _FakeStore()
            await _run_handler(pool, store, system_id)
            _boot(log, _CONSOLE)
            await _run_handler(pool, store, system_id)
            return await _row_keys(pool, system_id)

    rows = asyncio.run(_run())

    assert any("console-part-0-" in key for key in rows), "first boot seals generation 0"
    assert any("console-part-1-" in key for key in rows), "the next boot seals generation 1"


def test_rotate_decodes_invalid_utf8_and_locates_log_by_system_id(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two invariants in one round-trip:
    #  1. The console log is resolved from THIS system_id — a None/other id finds an absent log
    #     and the handler seals nothing (so a non-empty part set proves the id reached the path).
    #  2. A raw console carrying an invalid UTF-8 byte decodes via the "replace" handler (U+FFFD),
    #     never "strict" (raises) or a bogus error-handler name (LookupError) — the log is
    #     arbitrary worker-local bytes.
    system_id = uuid4()
    monkeypatch.setattr(console_rotate, "console_log_path", lambda sid: tmp_path / f"{sid}.log")
    bad = b"console-line payload \xff bytes\n" * 6000  # invalid UTF-8, > 64 KiB -> seals parts
    _write_console(tmp_path, system_id, bad)

    async def _run() -> tuple[str | None, _FakeStore]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            await _seed_system(pool, system_id, "ready")
            store = _FakeStore()
            result = await _run_handler(pool, store, system_id)
            return result, store

    result, store = asyncio.run(_run())

    part_keys = store.part_puts()
    assert result == str(system_id)
    assert part_keys, "invalid-utf8 console must still seal parts (log located by system_id)"
    decoded = gzip.decompress(store.objects[part_keys[0]][0]).decode("utf-8")
    assert "�" in decoded, "the invalid byte must decode to the U+FFFD replacement char"


def test_terminal_system_seals_no_parts_after_teardown(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A console_rotate job that runs after teardown must seal nothing (teardown-race guard).

    A job queued while the System was ``ready`` can still run after its teardown. Without the
    live-state guard it would save parts of the log that is still there, and nothing would remove
    them.
    """
    system_id = uuid4()
    log = _write_console(tmp_path, system_id, _CONSOLE)
    monkeypatch.setattr(console_rotate, "console_log_path", lambda _sid: log)

    async def _run() -> tuple[str | None, list[str], list[str]]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            await _seed_system(pool, system_id, "torn_down")
            store = _FakeStore()
            result = await _run_handler(pool, store, system_id)
            rows = await _row_keys(pool, system_id)
        return result, rows, store.part_puts()

    result, rows, part_puts = asyncio.run(_run())

    assert result is None
    assert rows == [], "no console-part rows for a torn-down System"
    assert part_puts == [], "no part objects stored for a torn-down System"


# --- Run correlation (ADR-0279, #935) -------------------------------------------------


async def _seed_booted_run(pool: AsyncConnectionPool, system_id: UUID) -> UUID:
    """Insert an Investigation + a Run bound to ``system_id`` with a succeeded boot step."""
    run_id, investigation_id = uuid4(), uuid4()
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO investigations (id, principal, project, title, state) "
            "VALUES (%s, 'tester', 'local', 't', 'open')",
            (investigation_id,),
        )
        await conn.execute(
            "INSERT INTO runs (id, investigation_id, system_id, target_kind, state, build_profile, "
            "principal, project) "
            "VALUES (%s, %s, %s, 'local-libvirt', 'succeeded', '{}'::jsonb, 'tester', 'local')",
            (run_id, investigation_id, system_id),
        )
        await conn.execute(
            "INSERT INTO run_steps (run_id, step, state) VALUES (%s, 'boot', 'succeeded')",
            (run_id,),
        )
    return run_id


async def _part_run_ids(pool: AsyncConnectionPool, system_id: UUID) -> list[UUID | None]:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT run_id FROM artifacts WHERE owner_kind = 'systems' AND owner_id = %s "
            "AND object_key LIKE '%%console-part-%%' ORDER BY object_key",
            (system_id,),
        )
        return [row[0] for row in await cur.fetchall()]


def test_parts_attributed_to_booted_run(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_id = uuid4()
    log = _write_console(tmp_path, system_id, _CONSOLE)
    monkeypatch.setattr(console_rotate, "console_log_path", lambda _sid: log)

    async def _run() -> tuple[UUID, list[UUID | None], str | None]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            await _seed_system(pool, system_id, "ready")
            run_id = await _seed_booted_run(pool, system_id)
            result = await _run_handler(pool, _FakeStore(), system_id)
            return run_id, await _part_run_ids(pool, system_id), result

    run_id, part_run_ids, result = asyncio.run(_run())
    assert result == str(system_id)
    assert part_run_ids, "fixture console must seal at least one part"
    assert all(rid == run_id for rid in part_run_ids), part_run_ids


def test_a_boot_that_begins_during_a_rotation_does_not_get_the_older_text(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_id = uuid4()
    log = _write_console(tmp_path, system_id, _CONSOLE)
    monkeypatch.setattr(console_rotate, "console_log_path", lambda _sid: log)
    read = console_rotate.read_boot_log

    async def _run() -> tuple[UUID, list[UUID | None]]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            await _seed_system(pool, system_id, "ready")
            run_id = await _seed_booted_run(pool, system_id)
            loop = asyncio.get_running_loop()

            def read_then_boot(path: Path) -> tuple[str, bytes]:
                answer = read(path)
                booted = _seed_booted_run(pool, system_id)
                asyncio.run_coroutine_threadsafe(booted, loop).result(30)
                return answer

            monkeypatch.setattr(console_rotate, "read_boot_log", read_then_boot)
            await _run_handler(pool, _FakeStore(), system_id)
            return run_id, await _part_run_ids(pool, system_id)

    run_id, part_run_ids = asyncio.run(_run())
    assert part_run_ids and set(part_run_ids) == {run_id}


def test_parts_uncorrelated_when_no_boot_step(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_id = uuid4()
    log = _write_console(tmp_path, system_id, _CONSOLE)
    monkeypatch.setattr(console_rotate, "console_log_path", lambda _sid: log)

    async def _run() -> tuple[list[UUID | None], str | None]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            await _seed_system(pool, system_id, "ready")  # no Run / no boot step
            result = await _run_handler(pool, _FakeStore(), system_id)
            return await _part_run_ids(pool, system_id), result

    part_run_ids, result = asyncio.run(_run())
    assert result == str(system_id), "rotation still succeeds with no resolvable Run"
    assert part_run_ids, "parts are still sealed"
    assert all(rid is None for rid in part_run_ids), part_run_ids


def test_resolver_failure_degrades_to_null_and_advances_cursor(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_id = uuid4()
    log = _write_console(tmp_path, system_id, _CONSOLE)
    monkeypatch.setattr(console_rotate, "console_log_path", lambda _sid: log)

    async def _boom(_conn: object, _system_id: object) -> UUID | None:
        raise RuntimeError("resolver exploded")

    monkeypatch.setattr(console_rotate, "latest_booted_run_id", _boom)

    async def _run() -> tuple[list[UUID | None], str | None, int]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            await _seed_system(pool, system_id, "ready")
            await _seed_booted_run(pool, system_id)
            store = _FakeStore()
            result = await _run_handler(pool, store, system_id)
            state = await _cursor(pool, system_id)
            return await _part_run_ids(pool, system_id), result, state.plaintext_offset

    part_run_ids, result, offset = asyncio.run(_run())
    assert result == str(system_id), "a resolver failure must not fail the rotation job"
    assert part_run_ids and all(rid is None for rid in part_run_ids), part_run_ids
    assert offset == len(_CONSOLE), "the cursor still advances so rotation does not stall"


# --- Lock span over the part PUTs (#1725, ADR-0519) ------------------------------------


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

    Without this, an all-zeros assertion would pass just as happily if the probe could never
    see an advisory lock at all.
    """
    async with (
        await psycopg.AsyncConnection.connect(url) as conn,
        conn.transaction(),
        advisory_xact_lock(conn, LockScope.SYSTEM, uuid4()),
    ):
        return await asyncio.to_thread(_advisory_locks_held_by, url, conn.info.backend_pid)


class _LockProbingStore(_FakeStore):
    """A store that records the handler's own advisory-lock count at each part PUT."""

    def __init__(self, url: str) -> None:
        super().__init__()
        self._url = url
        self.locks_at_part_put: list[int] = []

    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
        if "console-part-" in request.key():
            assert self.backend_pid is not None, "the test must publish the handler's backend pid"
            self.locks_at_part_put.append(_advisory_locks_held_by(self._url, self.backend_pid))
        return super().put_artifact(request)


class _TearingDownStore(_LockProbingStore):
    """Sets the System terminal from a second backend as the first part PUT lands."""

    def __init__(self, url: str, system_id: UUID) -> None:
        super().__init__(url)
        self._system_id = system_id
        self.torn_down = False

    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
        if "console-part-" in request.key() and not self.torn_down:
            self.torn_down = True
            with psycopg.connect(self._url, autocommit=True) as teardown:
                teardown.execute(
                    "UPDATE systems SET state = 'torn_down' WHERE id = %s", (self._system_id,)
                )
        return super().put_artifact(request)


def test_part_puts_hold_no_advisory_lock(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every console-part PUT runs with the per-System lock released (#1725).

    A rotation seals an unbounded number of parts, and ``SYSTEM`` is the scope teardown, boot and
    revert also serialize on, so this is the widest of the three lock spans the issue covers. The
    control probe pins that the same query *does* report a lock when one is held.
    """
    system_id = uuid4()
    log = _write_console(tmp_path, system_id, _CONSOLE)
    monkeypatch.setattr(console_rotate, "console_log_path", lambda _sid: log)

    async def _run():
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            await _seed_system(pool, system_id, "ready")
            store = _LockProbingStore(migrated_url)
            result = await _run_handler(pool, store, system_id)
            return (
                result,
                store,
                await _row_keys(pool, system_id),
                await _locks_visible_while_one_is_held(migrated_url),
            )

    result, store, rows, held = asyncio.run(_run())
    assert held >= 1  # the probe can see an advisory lock when one is held
    assert len(store.locks_at_part_put) > 1, "the fixture must seal several parts"
    assert set(store.locks_at_part_put) == {0}  # ...and none was held at any part PUT
    assert result == str(system_id)  # the rotation still completed
    assert len(rows) == len(store.locks_at_part_put)  # every PUT part got its row


def test_teardown_during_part_puts_discards_the_unregistered_objects(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A teardown landing while the part objects are in flight registers none and deletes them.

    The teardown selects the keys to delete *from the artifacts rows*, so parts
    written after that sweep has run would outlive it.
    """
    system_id = uuid4()
    log = _write_console(tmp_path, system_id, _CONSOLE)
    monkeypatch.setattr(console_rotate, "console_log_path", lambda _sid: log)

    async def _run():
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            await _seed_system(pool, system_id, "ready")
            store = _TearingDownStore(migrated_url, system_id)
            result = await _run_handler(pool, store, system_id)
            assert await _cursor(pool, system_id) == ZERO
            return result, store, await _row_keys(pool, system_id)

    result, store, rows = asyncio.run(_run())
    assert result is None
    assert store.torn_down  # the race actually fired
    assert len(store.deleted) > 1  # every part this attempt wrote was deleted
    assert store.deleted == store.part_puts()  # ...and exactly those, in the order written
    assert store.objects == {}
    assert rows == []


def test_discard_failure_does_not_mask_the_teardown_outcome(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store fault on the compensating delete is swallowed: the rotation degrades to ``None``."""
    system_id = uuid4()
    log = _write_console(tmp_path, system_id, _CONSOLE)
    monkeypatch.setattr(console_rotate, "console_log_path", lambda _sid: log)

    class _UndeletableStore(_TearingDownStore):
        def delete_version(self, key: str, version_id: str) -> None:
            self.deleted.append(key)
            raise CategorizedError(
                "delete_object failed", category=ErrorCategory.INFRASTRUCTURE_FAILURE
            )

    async def _run():
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            await _seed_system(pool, system_id, "ready")
            store = _UndeletableStore(migrated_url, system_id)
            result = await _run_handler(pool, store, system_id)
            return result, store, await _row_keys(pool, system_id)

    result, store, rows = asyncio.run(_run())
    assert store.deleted  # the compensating delete was attempted on every part
    assert result is None  # ...and its failure did not become the handler's result
    assert rows == []


# --- One conditional write (#3989) ------------------------------------------------------


class _StallingStore(_FakeStore):
    """Holds the first upload until the test lets it go on."""

    def __init__(self) -> None:
        super().__init__()
        self.reached, self.go_on = threading.Event(), threading.Event()

    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
        if not self.reached.is_set():
            self.reached.set()
            assert self.go_on.wait(30)
        return super().put_artifact(request)


@pytest.mark.parametrize("lost", ["claim", "race"])
def test_a_late_attempt_changes_nothing(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    """While one attempt uploads, the guest is started again and another job rotates that boot.

    The late attempt has the same generation and part numbers. It lost its claim, or it still holds
    it and is only too late.
    """
    system_id = uuid4()
    log = _write_console(tmp_path, system_id, _CONSOLE)
    monkeypatch.setattr(console_rotate, "console_log_path", lambda _sid: log)

    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=3, open=False) as pool:
            await pool.open()
            await _seed_system(pool, system_id, "ready")
            store = _StallingStore()
            late = asyncio.create_task(_run_handler(pool, store, system_id))
            assert await asyncio.to_thread(store.reached.wait, 30)
            if lost == "claim":
                async with pool.connection() as conn:
                    await conn.execute("UPDATE jobs SET claim_number = claim_number + 1")
            else:
                _boot(log, b"text of the next boot\n" * 9000)
                await _run_handler(pool, store, system_id)
            objects = dict(store.objects)
            before = await _cursor(pool, system_id), await _row_keys(pool, system_id)
            store.go_on.set()
            if lost == "claim":
                with pytest.raises(ClaimLost):
                    await late
            else:
                assert await late is None

            assert (await _cursor(pool, system_id), await _row_keys(pool, system_id)) == before
            assert store.objects == objects
            assert set(objects) == set(before[1])

    asyncio.run(_run())


@pytest.mark.parametrize("fails", ["upload", "position"])
def test_a_failed_attempt_leaves_nothing_and_the_next_one_saves_all(
    migrated_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    system_id = uuid4()
    log = _write_console(tmp_path, system_id, _CONSOLE)
    monkeypatch.setattr(console_rotate, "console_log_path", lambda _sid: log)

    class _FailingStore(_FakeStore):
        def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
            if fails == "upload" and self.objects:
                raise RuntimeError("stopped")
            return super().put_artifact(request)

    async def _stop(*_args: object) -> None:
        raise RuntimeError("stopped")

    async def _run() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            await _seed_system(pool, system_id, "ready")
            store = _FailingStore()
            with monkeypatch.context() as patch, pytest.raises(RuntimeError, match="stopped"):
                if fails == "position":
                    patch.setattr(console_rotate, "save_cursor", _stop)
                await _run_handler(pool, store, system_id)
            assert store.deleted and store.objects == {}
            assert await _row_keys(pool, system_id) == []
            assert await _cursor(pool, system_id) == ZERO

            _boot(log, _CONSOLE)  # the next boot must not lose the parts of the failed attempt
            await _run_handler(pool, _FakeStore(), system_id)
            names = [_name(key) for key in await _row_keys(pool, system_id)]
            assert names == [name for name, _data in _expected_parts()]

    asyncio.run(_run())
