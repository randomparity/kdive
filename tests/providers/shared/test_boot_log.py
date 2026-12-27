"""Which boot wrote a console log (#3254, #3989)."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest

from kdive.artifacts.console.cursor import ZERO
from kdive.artifacts.console.rotation import rotate
from kdive.providers.local_libvirt.lifecycle import storage as storage_module
from kdive.providers.shared import runtime_paths
from kdive.providers.shared.runtime_paths import read_boot_log


def _identity(tmp_path: Path) -> tuple[Path, Callable[[], str]]:
    log = tmp_path / "guest.log"
    return log, lambda: read_boot_log(log)[0]


def _redact(data: bytes) -> bytes:
    return data


def _boot_bytes(tag: bytes, size: int) -> bytes:
    return (tag * (size // len(tag) + 1))[:size]


def test_console_growth_keeps_the_boot_identity_and_generation(
    tmp_path: Path,
) -> None:
    # #3254: appends (a crash's panic output among them) advance mtime but are the same boot.
    # The old dev:ino:mtime identity re-cut the whole log into a new generation here.
    log, boot_id = _identity(tmp_path)
    storage_module._prepare_console_log(log)
    log.write_bytes(_boot_bytes(b"boot-A ", 100_000))
    first = boot_id()
    state = rotate(ZERO, log.read_bytes(), first, _redact).next_state

    with log.open("ab") as stream:
        stream.write(_boot_bytes(b"Kernel panic - not syncing ", 80_000))
    later = log.stat().st_mtime + 120
    os.utime(log, (later, later))
    second = boot_id()
    result = rotate(state, log.read_bytes(), second, _redact)

    assert second == first
    assert {part.gen for part in result.parts} == {0}
    assert result.next_state.plaintext_offset == 180_000


def test_power_cycle_regrowing_past_the_offset_starts_a_new_generation(
    tmp_path: Path,
) -> None:
    # ADR-0258/ADR-0273: a power-cycle truncates the same inode; a new boot that regrows past
    # the prior cursor before the next rotation must still read as a new boot.
    log, boot_id = _identity(tmp_path)
    storage_module._prepare_console_log(log)
    log.write_bytes(_boot_bytes(b"boot-A ", 70_000))
    first = boot_id()
    state = rotate(ZERO, log.read_bytes(), first, _redact).next_state

    storage_module._prepare_console_log(log)
    with log.open("ab") as stream:
        stream.write(_boot_bytes(b"boot-B ", 150_000))
    second = boot_id()
    result = rotate(state, log.read_bytes(), second, _redact)

    assert second != first
    assert {part.gen for part in result.parts} == {1}
    assert result.parts[0].index == 0
    assert result.parts[0].redacted.startswith(b"boot-B ")


def test_power_cycle_truncate_then_shrink_still_resets(
    tmp_path: Path,
) -> None:
    # A rotation that sees the truncated log before the new nonce lands resets on the shrink
    # check; the nonce then resets once more, and no prior-boot bytes reach the new boot.
    log, boot_id = _identity(tmp_path)
    storage_module._prepare_console_log(log)
    log.write_bytes(_boot_bytes(b"boot-A ", 70_000))
    state = rotate(ZERO, log.read_bytes(), boot_id(), _redact).next_state
    stale = boot_id()

    log.write_bytes(b"")
    shrunk = rotate(state, log.read_bytes(), stale, _redact)
    storage_module._prepare_console_log(log)
    log.write_bytes(_boot_bytes(b"boot-B ", 70_000))
    regrown = rotate(shrunk.next_state, log.read_bytes(), boot_id(), _redact)

    assert shrunk.parts == [] and shrunk.next_state.boot_gen == 1
    assert {part.gen for part in regrown.parts} == {2}
    assert all(b"boot-A" not in part.redacted for part in regrown.parts)


@pytest.mark.parametrize("marker_kind", ["missing", "symlink", "fifo", "oversized", "malformed"])
def test_untrusted_boot_marker_contributes_an_empty_nonce(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    marker_kind: str,
) -> None:
    # The marker is saved and compared later: anything but a
    # worker-owned regular file holding exactly one nonce yields a stable empty nonce, and a
    # FIFO must not block the reader.
    log, boot_id = _identity(tmp_path)
    log.write_bytes(b"console")
    marker = log.with_suffix(".boot")
    if marker_kind == "symlink":
        target = tmp_path / "elsewhere"
        target.write_text("a" * 32)
        marker.symlink_to(target)
    elif marker_kind == "fifo":
        # A FIFO whose writer offers a well-formed nonce: only a regular file is trusted.
        os.mkfifo(marker)
        writer = os.open(marker, os.O_RDWR | os.O_NONBLOCK)
        os.write(writer, b"a" * 32)
        request.addfinalizer(lambda: os.close(writer))
    elif marker_kind == "oversized":
        marker.write_text("a" * 100)
    elif marker_kind == "malformed":
        marker.write_text("not-a-hex-nonce-but-32-chars-xx!")

    assert boot_id() == ""


def test_foreign_owned_boot_marker_contributes_an_empty_nonce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log, boot_id = _identity(tmp_path)
    storage_module._prepare_console_log(log)
    real_fstat = os.fstat

    def _foreign_fstat(fd: int) -> os.stat_result:
        found = real_fstat(fd)
        fields = list(found)
        fields[4] = found.st_uid + 1
        return os.stat_result(fields)

    monkeypatch.setattr(runtime_paths.os, "fstat", _foreign_fstat)

    assert boot_id() == ""
