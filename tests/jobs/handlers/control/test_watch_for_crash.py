"""Tests for the watch_for_crash worker job handler (ADR-0367, #984).

The pure core ``watch_console_for_crash`` is driven with injected seams
(``read_console``/``sleep``/``clock``/``probe_exited``/``redact``/``now``) so every branch —
fired, not-fired, exited-no-signature, truncation, redaction, bounds — is deterministic without a
VM. The handler gate tests drive ``watch_for_crash_handler`` against a migrated Postgres with a
fake console log file and a monkeypatched domain-exit probe.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.db.repositories import ALLOCATIONS, SYSTEMS
from kdive.domain.capacity.state import AllocationState, JobState, SystemState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import Allocation, System
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.handlers.control import watch_for_crash
from kdive.jobs.handlers.control.watch_for_crash import (
    CONTEXT_LINES,
    MATCHED_MAX_BYTES,
    WatchVerdict,
    _cap_bytes,
    _context_window,
    watch_console_for_crash,
    watch_for_crash_handler,
)
from kdive.jobs.provider_context import take_provider_kind
from kdive.providers.core.resource_registration import register_discovered_resource
from kdive.providers.local_libvirt import console as local_console
from kdive.providers.local_libvirt.discovery import LocalLibvirtDiscovery
from kdive.providers.local_libvirt.lifecycle import storage
from kdive.providers.ports.console import ConsoleWindowRead
from kdive.providers.shared import runtime_paths
from kdive.security.audit import args_digest
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.mcp.systems_support import provider_resolver
from tests.providers.local_libvirt.fakes import FakeLibvirtConn

_DT = datetime(2026, 1, 1, tzinfo=UTC)
_NOW = "2026-07-16T00:00:00+00:00"


def _reader(
    states: Sequence[bytes | ConsoleWindowRead],
) -> Callable[[], Awaitable[ConsoleWindowRead]]:
    """A read_console seam returning each state in turn, then repeating the last."""
    idx = {"i": 0}

    async def read() -> ConsoleWindowRead:
        i = min(idx["i"], len(states) - 1)
        idx["i"] += 1
        state = states[i]
        return ConsoleWindowRead(state, 0, True) if isinstance(state, bytes) else state

    return read


def _clock(times: list[float]) -> Callable[[], float]:
    """A monotonic-clock seam returning each value in turn, then repeating the last."""
    idx = {"i": 0}

    def now() -> float:
        i = min(idx["i"], len(times) - 1)
        idx["i"] += 1
        return times[i]

    return now


async def _noop_sleep(_seconds: float) -> None:
    return None


async def _run_core(
    states: Sequence[bytes | ConsoleWindowRead],
    times: list[float],
    *,
    mark: int = 0,
    boot: str | None = None,
    deadline_s: float = 10.0,
    redact: Callable[[str], str] = lambda s: s,
    context_lines: int = CONTEXT_LINES,
    max_bytes: int = MATCHED_MAX_BYTES,
) -> WatchVerdict:
    data = states[0] if isinstance(states[0], bytes) else states[0].data
    return await watch_console_for_crash(
        _reader(states),
        _noop_sleep,
        _clock(times),
        redact,
        lambda: _NOW,
        first=ConsoleWindowRead(data[:mark], 0, True, boot),
        deadline_s=deadline_s,
        poll_interval=0.5,
        context_lines=context_lines,
        max_bytes=max_bytes,
    )


# --- pure helpers ---------------------------------------------------------------------


def test_context_window_returns_matched_line_plus_symmetric_context() -> None:
    text = "L0\nL1\nL2\nL3\nL4\nL5\n"
    # An offset inside L2 must yield L1..L3 (one line of context each side), in order.
    assert _context_window(text, text.index("L2"), 1) == "L1\nL2\nL3"


def test_context_window_clamps_at_the_start_of_the_buffer() -> None:
    text = "L0\nL1\nL2\nL3\n"
    assert _context_window(text, text.index("L0"), 2) == "L0\nL1\nL2"


def test_cap_bytes_keeps_a_value_within_the_limit() -> None:
    assert _cap_bytes("a" * 10, 16) == "a" * 10


def test_cap_bytes_drops_a_codepoint_split_by_the_cap_via_ignore() -> None:
    # A 2-byte char straddling max_bytes must be dropped cleanly ("ignore"), never raise
    # (strict / a bogus error-handler name) — the slice is arbitrary console text.
    value = "a" * 9 + "é"  # 9 ASCII + 2-byte é = 11 bytes; cut at 10 splits the é
    assert _cap_bytes(value, 10) == "a" * 9


# --- pure core ------------------------------------------------------------------------


def test_core_fires_on_first_signature_past_mark() -> None:
    states = [b"[1] booting\n[2] Kernel panic - not syncing: die\n[3] more\n"]
    # A non-zero start clock so elapsed = clock() - start (not clock() + start). The trailing
    # 20.0 lets a match-suppressing mutant reach the deadline and return not_fired (killed) rather
    # than spin forever on an exhausted clock (a timeout, not a clean failure).
    verdict = asyncio.run(_run_core(states, [5.0, 5.5, 20.0], deadline_s=10.0))
    assert verdict.outcome == "fired"
    assert verdict.fired is True
    assert verdict.signature == "Kernel panic"
    assert verdict.matched is not None and "Kernel panic" in verdict.matched
    assert verdict.elapsed_s == 0.5
    assert verdict.observed_at == _NOW


def test_core_reports_earliest_of_two_signatures() -> None:
    states = [b"[1] boot\n[2] Oops: 0000\n[3] Kernel panic - not syncing\n"]
    verdict = asyncio.run(_run_core(states, [0.0, 0.1]))
    assert verdict.signature == "Oops:"


def test_core_ignores_pre_mark_panic() -> None:
    body = b"[1] Kernel panic - not syncing: old\n[2] booting after\n"
    verdict = asyncio.run(_run_core([body], [0.0, 11.0], mark=len(body), deadline_s=10.0))
    assert verdict.outcome == "not_fired"
    assert verdict.fired is False


def test_core_not_fired_at_deadline() -> None:
    # Non-zero start clock: elapsed = 16 - 5 = 11 >= deadline 10. Pin elapsed_s and observed_at so
    # a not_fired verdict that drops either (WatchVerdict(..., None, now()) / (..., elapsed, None))
    # is caught.
    verdict = asyncio.run(_run_core([b"[1] still booting\n"], [5.0, 16.0], deadline_s=10.0))
    assert verdict.outcome == "not_fired"
    assert verdict.fired is False
    assert verdict.signature is None and verdict.matched is None
    assert verdict.elapsed_s == 11.0
    assert verdict.observed_at == _NOW


def test_core_not_fired_when_elapsed_exactly_reaches_deadline() -> None:
    # The deadline is inclusive (elapsed >= deadline_s): at exactly the deadline the watch stops
    # and returns that elapsed. A strict `>` would poll once more and report a later elapsed.
    verdict = asyncio.run(_run_core([b"[1] booting\n"], [0.0, 10.0, 11.0], deadline_s=10.0))
    assert verdict.outcome == "not_fired"
    assert verdict.elapsed_s == 10.0


@pytest.mark.parametrize(
    ("boot", "body"),
    [
        pytest.param("b", b"[1] watched boot\n[2] Kernel panic - not syncing\n", id="other-boot"),
        pytest.param("a", b"Kernel panic\n", id="shorter-log"),
    ],
)
def test_core_ends_with_the_watched_boot(boot: str, body: bytes) -> None:
    first = b"[1] watched boot\n"
    windows = [ConsoleWindowRead(first, 0, True, "a"), ConsoleWindowRead(body, 0, True, boot)]
    verdict = asyncio.run(_run_core(windows, [0.0, 0.5, 1.5, 20.0], mark=len(first), boot="a"))
    assert verdict == WatchVerdict("boot_ended", None, None, 1.5, _NOW)
    assert verdict.fired is False


_BANNER = b"[    0.000000][    T0] Linux version 6.9.0 (b@h) #1\r\n"
_CRASH = b"[2] Kernel panic - not syncing\r\n"


@pytest.mark.parametrize(
    ("first", "later", "outcome"),
    [
        pytest.param(_BANNER, _BANNER + _CRASH, "boot_ended", id="crash-in-the-next-boot"),
        pytest.param(_BANNER, _CRASH + _BANNER, "fired", id="crash-before-the-restart"),
        pytest.param(_BANNER + _BANNER[:20], _BANNER[20:], "boot_ended", id="banner-half-read"),
        pytest.param(b"", _BANNER + _CRASH, "fired", id="guest-still-starting"),
        pytest.param(b"[   41.5] up\r\n", _BANNER + _CRASH, "boot_ended", id="banner-not-kept"),
        pytest.param(_BANNER[:24], _BANNER[24:] + _CRASH, "fired", id="own-banner-half-read"),
        pytest.param(b"", _BANNER + _BANNER + _CRASH, "boot_ended", id="started-twice"),
        pytest.param(
            b"",
            b"Preparing to boot Linux version 6.9.0\r\n" + _BANNER + _CRASH,
            "fired",
            id="power",
        ),
    ],
)
def test_core_ends_at_the_banner_of_the_next_kernel(
    first: bytes, later: bytes, outcome: str
) -> None:
    """A reset or a reboot in the guest keeps the domain, its log and its boot identity."""
    windows = [ConsoleWindowRead(text, 0, True, "a") for text in (first, first + later)]
    verdict = asyncio.run(_run_core(windows, [0.0, 0.5, 1.5, 20.0], mark=len(first), boot="a"))
    assert verdict.outcome == outcome


def test_core_keeps_watching_a_boot_that_has_no_identity() -> None:
    windows = [b"[1] boot\n", b"[1] boot\n[2] Kernel panic - not syncing\n"]
    assert asyncio.run(_run_core(windows, [0.0, 0.5, 1.0], mark=9)).outcome == "fired"


def test_core_non_halting_signature_fires() -> None:
    states = [b"[1] rcu: INFO: rcu_sched self-detected stall on CPU\n"]
    verdict = asyncio.run(_run_core(states, [0.0, 0.5]))
    assert verdict.outcome == "fired"
    assert verdict.signature == "detected stall"


def test_core_decodes_invalid_utf8_console_with_replacement() -> None:
    # The console suffix is arbitrary bytes: an invalid UTF-8 byte must decode via "replace"
    # (U+FFFD), never "strict" (raises) or a bogus error-handler name (LookupError), and the scan
    # for a signature still fires.
    states = [b"[1] \xff garbage \xfe\n[2] Kernel panic - not syncing: die\n"]
    verdict = asyncio.run(_run_core(states, [0.0, 0.5]))
    assert verdict.outcome == "fired"
    assert verdict.signature == "Kernel panic"
    assert verdict.matched is not None and "�" in verdict.matched


def test_core_redacts_matched_slice() -> None:
    states = [b"[1] leak SECRET=abc\n[2] Kernel panic - not syncing\n"]
    verdict = asyncio.run(
        _run_core(states, [0.0, 0.5], redact=lambda s: s.replace("SECRET=abc", "[REDACTED]"))
    )
    assert verdict.matched is not None
    assert "SECRET=abc" not in verdict.matched
    assert "[REDACTED]" in verdict.matched


def test_core_bounds_context_lines() -> None:
    lines = [f"[{i}] line {i}" for i in range(20)]
    lines[10] = "[10] Kernel panic - not syncing"
    body = ("\n".join(lines) + "\n").encode()
    verdict = asyncio.run(_run_core([body], [0.0, 0.5], context_lines=1))
    # The window is anchored at the matched line's offset (not None/0), so it is exactly the panic
    # line plus one context line on each side — a mis-anchored offset would return other lines.
    assert verdict.matched == "[9] line 9\n[10] Kernel panic - not syncing\n[11] line 11"


def test_core_caps_matched_bytes() -> None:
    huge = "z" * 10_000
    body = f"[1] {huge}\n[2] Kernel panic - not syncing: {huge}\n".encode()
    verdict = asyncio.run(_run_core([body], [0.0, 0.5], context_lines=3, max_bytes=256))
    assert verdict.matched is not None
    assert len(verdict.matched.encode("utf-8")) <= 256


def test_core_redacts_secret_straddling_the_byte_cap() -> None:
    # A secret that straddles max_bytes must be masked *before* the cut, else its surviving
    # prefix would leak (redact-then-cap, not cap-then-redact).
    line = "Kernel panic " + "A" * 4090 + "SECRETVALUE" + "B" * 100
    verdict = asyncio.run(
        _run_core(
            [line.encode()],
            [0.0, 0.5],
            redact=lambda s: s.replace("SECRETVALUE", "[REDACTED]"),
            context_lines=3,
            max_bytes=4096,
        )
    )
    assert verdict.matched is not None
    assert "SECRET" not in verdict.matched
    assert len(verdict.matched.encode("utf-8")) <= 4096


def test_verdict_to_json_shapes() -> None:
    fired = WatchVerdict("fired", "Kernel panic", "slice", 1.5, _NOW)
    assert fired.fired is True  # derived from outcome
    doc = json.loads(fired.to_json())
    assert doc == {
        "outcome": "fired",
        "fired": True,
        "elapsed_s": 1.5,
        "observed_at": _NOW,
        "signature": "Kernel panic",
        "matched": "slice",
    }
    not_fired = WatchVerdict("not_fired", None, None, 10.0, _NOW)
    assert not_fired.fired is False
    assert json.loads(not_fired.to_json()) == {
        "outcome": "not_fired",
        "fired": False,
        "elapsed_s": 10.0,
        "observed_at": _NOW,
    }


# --- handler gates + end-to-end -------------------------------------------------------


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


async def _seed_system(pool: AsyncConnectionPool, state: SystemState) -> UUID:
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
                domain_name="kdive-x",
            ),
        )
    return system.id


def _job(system_id: UUID, deadline_s: float) -> Job:
    return Job(
        id=uuid4(),
        created_at=_DT,
        updated_at=_DT,
        kind=JobKind.WATCH_FOR_CRASH,
        payload={"system_id": str(system_id), "deadline_s": deadline_s},
        state=JobState.RUNNING,
        max_attempts=3,
        authorizing={"principal": "user-1", "agent_session": None, "project": "proj"},
        dedup_key=f"{system_id}:watch_for_crash:x",
    )


def _pool(url: str) -> AsyncConnectionPool:
    return AsyncConnectionPool(url, min_size=1, max_size=2, open=False)


async def _run_handler(
    worker_dsn: str,
    job: Job,
    *,
    resolver=None,
    secret_registry: SecretRegistry | None = None,
) -> str | None:
    async with _pool(worker_dsn) as worker_pool, worker_pool.connection() as conn:
        return await watch_for_crash_handler(
            conn,
            job,
            resolver=resolver or provider_resolver(),
            secret_registry=secret_registry or SecretRegistry(),
        )


def test_handler_fired_returns_verdict_with_slice(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(watch_for_crash, "POLL_INTERVAL_S", 0.0)
    log = tmp_path / "console.log"
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)
    # The panic appears only *after* the watch snapshots its start offset: the first read (mark)
    # sees a benign boot; the next read has grown with the panic line.
    reads = {"n": 0}
    booting = b"[1] booting\n"
    panicked = booting + b"[2] Kernel panic - not syncing: die\n"

    def _fake_read(_path: Path) -> bytes:
        reads["n"] += 1
        return booting if reads["n"] == 1 else panicked

    monkeypatch.setattr(runtime_paths, "read_console_log", _fake_read)

    async def _go() -> tuple[str | None, object, list[tuple]]:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_system(pool, SystemState.READY)
            ref = await _run_handler(authority_role_dsns("kdive_worker"), _job(system_id, 5.0))
            provider_kind = take_provider_kind()
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    "SELECT tool, object_kind, transition, args_digest FROM audit_log "
                    "WHERE object_id = %s",
                    (system_id,),
                )
                rows = await cur.fetchall()
            return ref, provider_kind, [(*r, str(system_id)) for r in rows]

    result_ref, provider_kind, rows = asyncio.run(_go())
    assert result_ref is not None
    doc = json.loads(result_ref)
    assert doc["outcome"] == "fired"
    assert doc["signature"] == "Kernel panic"
    # The handler tags the provider kind for metrics (local-libvirt), not None.
    assert provider_kind == "local-libvirt"
    # Exactly one audit row with the exact tool/object/transition/args for the fired outcome.
    assert len(rows) == 1
    tool, object_kind, transition, digest, sid = rows[0]
    assert (tool, object_kind, transition) == (
        "control.watch_for_crash",
        "systems",
        "watch_for_crash:fired",
    )
    assert digest == args_digest({"system_id": sid, "outcome": "fired"})


def test_handler_not_ready_raises_configuration_error(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = tmp_path / "console.log"
    log.write_bytes(b"boot\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)

    async def _go() -> None:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_system(pool, SystemState.PROVISIONING)
            await _run_handler(authority_role_dsns("kdive_worker"), _job(system_id, 5.0))

    with pytest.raises(CategorizedError) as excinfo:
        asyncio.run(_go())
    assert excinfo.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert excinfo.value.details["reason"] == "system_not_ready"
    assert str(excinfo.value) == "system is not ready; cannot watch for a crash signature"


def test_handler_unsupported_provider_raises_capability_configuration_error(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A provider that does not advertise supports_crash_watch is refused with a capability-shaped
    # configuration_error (ADR-0427), not an identity check.
    log = tmp_path / "console.log"
    log.write_bytes(b"boot\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)

    async def _go() -> None:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_system(pool, SystemState.READY)
            await _run_handler(
                authority_role_dsns("kdive_worker"),
                _job(system_id, 5.0),
                resolver=provider_resolver(supports_crash_watch=False),
            )

    with pytest.raises(CategorizedError) as excinfo:
        asyncio.run(_go())
    assert excinfo.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert excinfo.value.details["reason"] == "crash_watch_unsupported"


def test_handler_not_fired_at_deadline(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(watch_for_crash, "POLL_INTERVAL_S", 0.0)
    log = tmp_path / "console.log"
    log.write_bytes(b"[1] still booting\n")
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)

    async def _go() -> str | None:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_system(pool, SystemState.READY)
            return await _run_handler(authority_role_dsns("kdive_worker"), _job(system_id, 0.001))

    result_ref = asyncio.run(_go())
    assert result_ref is not None
    doc = json.loads(result_ref)
    assert doc["outcome"] == "not_fired"
    assert doc["fired"] is False


def test_handler_does_not_scan_the_boot_after_power_off_and_on(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next boot is longer than the watched one, so the length alone does not show it."""
    monkeypatch.setattr(watch_for_crash, "POLL_INTERVAL_S", 0.0)
    log = tmp_path / "console.log"
    monkeypatch.setattr(local_console, "console_log_path", lambda _sid: log)
    storage._prepare_console_log(log)
    log.write_bytes(b"[1] watched boot\n")

    async def _power_off_and_on(_seconds: float) -> None:
        storage._prepare_console_log(log)
        log.write_bytes(b"[1] the boot after it\n[2] Kernel panic - not syncing: die\n")

    async def _go() -> str | None:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_system(pool, SystemState.READY)
            job = _job(system_id, 30.0)
            monkeypatch.setattr(
                watch_for_crash, "asyncio", SimpleNamespace(sleep=_power_off_and_on)
            )
            return await _run_handler(authority_role_dsns("kdive_worker"), job)

    ref = asyncio.run(_go())
    assert ref is not None
    doc = json.loads(ref)
    assert (doc["outcome"], doc["fired"]) == ("boot_ended", False)
    assert "matched" not in doc


def test_handler_remote_fires_via_console_read_seam(
    migrated_url: str, authority_role_dsns: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A remote provider (console.reader_factory set, ADR-0433) watches the console through the
    # ADR-0429 strict read seam instead of a worker-local file. The seam's cumulative bytes grow
    # past the watch mark with a panic, so the verdict fires.
    monkeypatch.setattr(watch_for_crash, "POLL_INTERVAL_S", 0.0)
    booting = b"[1] booting\n"
    panicked = booting + b"[2] Kernel panic - not syncing: die\n"
    reader = _SeqReader([ConsoleWindowRead(booting, 1, True), ConsoleWindowRead(panicked, 2, True)])

    async def _go() -> tuple[str | None, list[tuple[UUID, int]], UUID]:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_system(pool, SystemState.READY)
            ref = await _run_handler(
                authority_role_dsns("kdive_worker"),
                _job(system_id, 5.0),
                resolver=provider_resolver(console_reader=reader),
            )
            return ref, reader.calls, system_id

    ref, reader_calls, system_id = asyncio.run(_go())
    assert ref is not None
    doc = json.loads(ref)
    assert doc["outcome"] == "fired"
    assert doc["signature"] == "Kernel panic"
    # The seam is always read for THIS System's console, never None.
    assert reader_calls and all(sid == system_id for sid, _ in reader_calls)


def test_handler_remote_unpumped_console_retries_to_not_fired(
    migrated_url: str, authority_role_dsns: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unlike one-shot SysRq, crash-watch is a poll loop: an un-pumped console (pumped=False) is not
    # fatal — the loop keeps polling the window and returns not_fired at the deadline (ADR-0433), so
    # a console that only starts pumping mid-watch could still fire.
    monkeypatch.setattr(watch_for_crash, "POLL_INTERVAL_S", 0.0)
    reader = _SeqReader([ConsoleWindowRead(b"", 0, False)])

    async def _go() -> str | None:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_system(pool, SystemState.READY)
            return await _run_handler(
                authority_role_dsns("kdive_worker"),
                _job(system_id, 0.001),
                resolver=provider_resolver(console_reader=reader),
            )

    ref = asyncio.run(_go())
    assert ref is not None
    doc = json.loads(ref)
    assert doc["outcome"] == "not_fired"
    assert doc["fired"] is False


def test_handler_reads_console_for_its_own_system(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The handler must resolve the console log path for THIS System's id; a hardcoded/None id would
    # watch the wrong (or no) guest's console. Record the id console_log_path is called with.
    monkeypatch.setattr(watch_for_crash, "POLL_INTERVAL_S", 0.0)
    log = tmp_path / "console.log"
    log.write_bytes(b"[1] still booting\n")
    seen: list[UUID] = []

    def _console_path(sid: UUID) -> Path:
        seen.append(sid)
        return log

    monkeypatch.setattr(local_console, "console_log_path", _console_path)

    async def _go() -> UUID:
        async with _pool(migrated_url) as pool:
            await pool.open()
            system_id = await _seed_system(pool, SystemState.READY)
            await _run_handler(authority_role_dsns("kdive_worker"), _job(system_id, 0.001))
            return system_id

    system_id = asyncio.run(_go())
    assert seen and set(seen) == {system_id}
