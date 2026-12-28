"""Tests for the diagnostic-SysRq capture core (ADR-0285, #925)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from uuid import UUID, uuid4

import pytest

from kdive.domain.operations.sysrq import SYSRQ_HEADERS, SysRqCommand
from kdive.jobs.handlers.control.diagnostic_sysrq import (
    MAX_POLLS,
    POLL_INTERVAL_SECONDS,
    SETTLE_POLLS,
    CaptureResult,
    capture_console_delta,
    header_pattern,
    redacted_output,
)
from kdive.providers.infra.console_hosting import _IDLE_PUMP_BACKOFF_SECONDS
from kdive.providers.remote_libvirt.console.collector import (
    IDLE_FLUSH_SECONDS,
    MIN_IDLE_SEAL_INTERVAL_SECONDS,
    ConsoleCollector,
)
from kdive.security.secrets.redaction import Redactor
from kdive.security.secrets.secret_registry import SecretRegistry


def _scripted_reader(frames: list[bytes]) -> Callable[[], Awaitable[bytes]]:
    """Return an async console reader that yields ``frames`` in order, then repeats the last."""
    state = {"i": 0}

    async def _read() -> bytes:
        i = min(state["i"], len(frames) - 1)
        state["i"] += 1
        return frames[i]

    return _read


async def _noop_sleep(_seconds: float) -> None:
    return None


_HEADER = header_pattern(SysRqCommand.SHOW_MEMORY)
_H = b"sysrq: Show Memory\n"


async def _capture(
    frames: list[bytes], *, seam_overlap: int = 0, max_polls: int = 8, settle_polls: int = 2
) -> CaptureResult:
    """Capture from ``frames``, of which the first is the console before the call."""
    return await capture_console_delta(
        _scripted_reader(frames[1:] or frames),
        len(frames[0]),
        _HEADER,
        _noop_sleep,
        seam_overlap=seam_overlap,
        poll_interval=0.0,
        max_polls=max_polls,
        settle_polls=settle_polls,
    )


def test_growth_then_stable_returns_delta() -> None:
    frames = [b"", _H, _H + b"dump", _H + b"dump", _H + b"dump"]
    result = asyncio.run(_capture(frames))
    assert result.exit_reason == "stabilized"
    assert result.raw == _H + b"dump"


def test_still_growing_at_bound_reports_hit_bound() -> None:
    frames = [b"", _H, _H + b"A", _H + b"AA", _H + b"AAA"]
    result = asyncio.run(_capture(frames, max_polls=3))
    assert result.exit_reason == "hit_bound"
    assert result.raw == _H + b"AA"


def test_no_growth_reports_no_output_with_empty_delta() -> None:
    frames = [b"xxx", b"xxx", b"xxx"]
    result = asyncio.run(_capture(frames))
    assert result.exit_reason == "no_output"
    assert result.raw == b""


def test_seam_overlap_keeps_a_secret_straddling_the_mark_contiguous() -> None:
    before = b"log line SEC"  # mark falls inside the "SECRET=abc" token
    grown = b"log line SECRET=abc\n" + _H
    result = asyncio.run(_capture([before, grown, grown, grown], seam_overlap=8))
    assert result.exit_reason == "stabilized"
    # The pre-mark overlap is included so the whole secret token is contiguous for redaction.
    assert b"SECRET=abc" in result.raw
    assert result.raw == grown[len(before) - 8 :]


def test_settle_requires_settle_polls_consecutive_no_growth_reads() -> None:
    # A single no-growth read is not enough: a second growth spurt resets the settle counter, so
    # the captured delta must include it. A `stable += 2` (settling after one read) would miss it.
    frames = [b"", _H, _H, _H + b"BB", _H + b"BB", _H + b"BB"]
    result = asyncio.run(_capture(frames, settle_polls=2))
    assert result.exit_reason == "stabilized"
    assert result.raw == _H + b"BB"  # both growth spurts captured, not just the first


def test_settle_fires_exactly_at_settle_polls_not_one_later() -> None:
    # With settle_polls=2 and a tight max_polls=3, the settle must trigger on the second
    # no-growth read (stable >= settle_polls). A strict `>` would need a 4th poll and hit the bound.
    frames = [b"", _H, _H, _H]
    result = asyncio.run(_capture(frames, max_polls=3, settle_polls=2))
    assert result.exit_reason == "stabilized"
    assert result.raw == _H


def test_zero_max_polls_reports_no_output_without_crashing() -> None:
    # No poll iterations: the delta buffer defaults to the pre-injection read (not None), so the
    # no-growth guard cleanly returns no_output rather than dereferencing a None body.
    result = asyncio.run(_capture([b"boot\n"], max_polls=0))
    assert result.exit_reason == "no_output"
    assert result.raw == b""


def test_disabled_marker_in_growth_reports_disabled() -> None:
    disabled = b"sysrq: This sysrq operation is disabled.\n"
    frames = [b"boot\n", b"boot\n" + disabled, b"boot\n" + disabled, b"boot\n" + disabled]
    result = asyncio.run(_capture(frames))
    assert result.exit_reason == "disabled"


def test_disabled_marker_present_before_mark_does_not_report_disabled() -> None:
    # The marker sits in the retained boot log (before the injection mark); a fresh, real
    # dump grows after it. Only the post-mark growth is inspected, so this is not `disabled`.
    before = b"boot\nsysrq: This sysrq operation is disabled.\n"
    grown = before + b"SysRq : Show Memory\n dump\n"
    result = asyncio.run(_capture([before, grown, grown, grown], seam_overlap=64))
    assert result.exit_reason == "stabilized"
    # The overlap still carries the old marker into the stored slice, but it did not fail.
    assert b"This sysrq operation is disabled." in result.raw


def test_remote_dump_is_captured_through_the_collector_idle_seal() -> None:
    """A ~2 KiB dump with no crash marker reaches the poll only via the collector's idle seal."""
    now = [0.0]
    dump = b"sysrq: Show Memory\nMem-Info:\n" + b"active_anon:1 inactive_anon:2\n" * 60
    script: list[bytes | None] = [b"boot\n" * 20, None]
    parts: dict[int, bytes] = {}

    class _Stream:
        def recv(self, nbytes: int) -> bytes | None:
            return script.pop(0) if script else None

        def close(self) -> None: ...

    class _Store:
        def put_part(self, system_id: UUID, index: int, data: bytes) -> None:
            parts[index] = data

        def list_part_indices(self, system_id: UUID) -> list[int]:
            return sorted(parts)

        def read_part(self, system_id: UUID, index: int) -> bytes:
            return parts[index]

        def write_console_artifact(self, system_id: UUID, data: bytes) -> None: ...

    collector = ConsoleCollector(
        uuid4(),
        open_console=lambda system_id: _Stream(),
        store=_Store(),
        secret_registry=SecretRegistry(),
        clock=lambda: now[0],
    )

    async def _sleep(seconds: float) -> None:
        now[0] += seconds
        await asyncio.to_thread(collector.pump_once)

    async def _read() -> bytes:
        return b"".join(parts[i] for i in sorted(parts))

    collector.pump_once()
    collector.pump_once()
    now[0] = 5.0  # the boot burst is long sealed before the keystroke
    collector.pump_once()
    mark = len(asyncio.run(_read()))
    script.append(dump)

    result = asyncio.run(
        capture_console_delta(
            _read,
            mark,
            _HEADER,
            _sleep,
            seam_overlap=0,
            poll_interval=POLL_INTERVAL_SECONDS,
            max_polls=MAX_POLLS,
            settle_polls=SETTLE_POLLS,
        )
    )
    assert result.exit_reason == "stabilized"
    assert b"Mem-Info:" in result.raw


def test_poll_window_covers_the_collector_idle_seal() -> None:
    # Worst case: the previous idle seal was just before the keystroke, so the dump waits out the
    # minimum seal interval, then one idle interval and one pump backoff.
    worst_delay = MIN_IDLE_SEAL_INTERVAL_SECONDS + IDLE_FLUSH_SECONDS + _IDLE_PUMP_BACKOFF_SECONDS
    assert worst_delay <= MAX_POLLS * POLL_INTERVAL_SECONDS


def test_other_console_text_is_not_the_output() -> None:
    """The kernel may answer late, so text without the header does not end the poll."""
    noise = b"eth0: link up\n"
    result = asyncio.run(_capture([b"", noise, noise, noise, noise + _H, noise + _H, noise + _H]))
    assert (result.exit_reason, result.raw) == ("stabilized", noise + _H)
    assert asyncio.run(_capture([b"", noise])).exit_reason == "no_output"
    assert asyncio.run(_capture([_H, _H + noise])).exit_reason == "no_output", "an old answer"


@pytest.mark.parametrize(
    "ours", [_H, b"[   12.5] sysrq: Show Memory\n", b"SysRq : Show Memory\r\n"]
)
@pytest.mark.parametrize("overlap", [4096, 30])
def test_output_of_an_earlier_command_is_left_out(ours: bytes, overlap: int) -> None:
    before = b"boot\n" + _H + b"old details password=hunter1\n"
    grown = before + b"late old detail\n" + ours + b"new details password=hunter2\n"
    result = asyncio.run(_capture([before, grown], seam_overlap=overlap))
    output = redacted_output(result, _HEADER, Redactor(registry=SecretRegistry()))
    assert output == ours + b"new details password=[REDACTED]\n"


def test_a_secret_across_the_mark_is_redacted() -> None:
    before = b"password=hun"
    result = asyncio.run(_capture([before, before + b"ter2\n" + _H], seam_overlap=64))
    assert b"password=hunter2" in result.raw
    assert redacted_output(result, _HEADER, Redactor(registry=SecretRegistry())) == _H


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"", _H + b"late answer to an earlier request\n" + _H + b"own\n"),
        (_H + b"earlier\nPassword: ", _H + b"own\n"),
        (b"Password: " + _H + b"earlier\n", _H + b"own\n"),
    ],
    ids=["two answers", "own header redacted", "earlier header redacted"],
)
def test_output_with_an_uncertain_start_is_not_saved(before: bytes, after: bytes) -> None:
    result = asyncio.run(_capture([before, before + after], seam_overlap=4096))
    assert result.exit_reason == "stabilized"
    assert redacted_output(result, _HEADER, Redactor(registry=SecretRegistry())) is None


def test_a_long_console_line_does_not_stall_the_worker() -> None:
    pattern = header_pattern(SysRqCommand.SHOW_LOCKS)
    line = b"sysrq: HELP : loglevel(0-9) " * 40_000
    started = time.monotonic()
    assert sum(1 for _ in pattern.finditer(line)) == 40_000
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("command", list(SysRqCommand))
def test_a_header_belongs_to_one_command(command: SysRqCommand) -> None:
    line = b"sysrq: " + SYSRQ_HEADERS[command.trigger] + b"\n"
    assert [other for other in SysRqCommand if header_pattern(other).search(line)] == [command]


def test_a_kernel_without_the_handler_answers_with_its_help() -> None:
    line = b"sysrq: HELP : loglevel(0-9) reboot(b) crash(c)\n"
    answered = {other for other in SysRqCommand if header_pattern(other).search(line)}
    assert answered == {SysRqCommand.SHOW_LOCKS, SysRqCommand.SHOW_BACKTRACE_ALL_CPUS}
