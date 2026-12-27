"""Provider-owned local console reads and caller-specific snapshot failures."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from psycopg import AsyncConnection

from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.jobs.handlers.control import diagnostic_sysrq, watch_for_crash
from kdive.providers.core.resolver import ProviderBinding
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.local_libvirt import console
from kdive.providers.local_libvirt.lifecycle import storage
from kdive.providers.ports.console import ConsoleSnapshotReadError
from kdive.providers.shared import console_evidence, runtime_paths
from kdive.providers.shared.runtime_paths import libvirt_system_handle, read_console_log
from kdive.security.secrets.secret_registry import SecretRegistry

_CONN = cast(AsyncConnection, object())


@pytest.fixture
def log_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "console.log"
    monkeypatch.setattr(console, "console_log_path", lambda _sid: path)
    monkeypatch.setattr(console_evidence, "console_log_path", lambda _sid: path)
    return path


@pytest.mark.parametrize("body", [b"", b"\xff value=raw-console-secret\n"])
def test_local_reader_preserves_raw_capture_offsets(log_path: Path, body: bytes) -> None:
    log_path.write_bytes(body)
    reader = console.LocalLibvirtConsoleReader()
    result = asyncio.run(reader.read_window(_CONN, uuid4()))
    assert result.data == body
    assert result.next_index == 0
    assert result.pumped is True


def test_local_reader_never_mixes_two_boots(
    log_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start between reading the nonce and the text must not put new text under the old boot."""
    storage._prepare_console_log(log_path)
    log_path.write_bytes(b"first boot\n")
    reader = console.LocalLibvirtConsoleReader()
    first = asyncio.run(reader.read_window(_CONN, uuid4()))

    def start_then_read(path: Path) -> bytes:
        monkeypatch.setattr(runtime_paths, "read_console_log", read_console_log)
        storage._prepare_console_log(path)
        path.write_bytes(b"second boot\n")
        return read_console_log(path)

    monkeypatch.setattr(runtime_paths, "read_console_log", start_then_read)
    second = asyncio.run(reader.read_window(_CONN, uuid4()))

    assert (first.data, second.data) == (b"first boot\n", b"second boot\n")
    assert first.boot_id and second.boot_id and first.boot_id != second.boot_id
    assert asyncio.run(reader.read_window(_CONN, uuid4())).boot_id == second.boot_id


def test_local_reader_missing_file_is_empty(log_path: Path) -> None:
    assert not log_path.exists()
    result = asyncio.run(console.LocalLibvirtConsoleReader().read_window(_CONN, uuid4()))
    assert result.data == b""
    assert result.next_index == 0
    assert result.pumped is True
    assert result.boot_id is None


@pytest.mark.parametrize("index", [-1, 1])
def test_local_reader_rejects_nonzero_part_window(index: int) -> None:
    with pytest.raises(ValueError, match="use start_index=0"):
        asyncio.run(console.LocalLibvirtConsoleReader().read_window(_CONN, uuid4(), index))


def test_local_reader_preserves_source_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    error = CategorizedError("source failed", category=ErrorCategory.INFRASTRUCTURE_FAILURE)

    def fail(_path: Path) -> bytes:
        raise error

    monkeypatch.setattr(runtime_paths, "read_console_log", fail)
    with pytest.raises(CategorizedError) as caught:
        asyncio.run(console.LocalLibvirtConsoleReader().read_window(_CONN, uuid4()))
    assert caught.value is error


@pytest.mark.parametrize("terminal", [False, True])
@pytest.mark.parametrize(
    "category", [ErrorCategory.CONFIGURATION_ERROR, ErrorCategory.INFRASTRUCTURE_FAILURE]
)
def test_fatal_snapshot_read_does_not_depend_on_diagnostic_string(
    monkeypatch: pytest.MonkeyPatch, category: ErrorCategory, terminal: bool
) -> None:
    error = CategorizedError(
        "source unavailable",
        category=category,
        details={"remediation": "repair source"},
        terminal=terminal,
    )

    def fail(_path: Path) -> bytes:
        raise error

    monkeypatch.setattr(console_evidence, "read_console_log", fail)
    snapshotter = console.LocalLibvirtConsoleSnapshotter(secret_registry=SecretRegistry())
    with pytest.raises(ConsoleSnapshotReadError) as caught:
        asyncio.run(snapshotter.snapshot(uuid4()))
    assert caught.value.category is category
    assert caught.value.details == error.details
    assert caught.value.terminal is terminal
    assert caught.value.__cause__ is error


@pytest.mark.parametrize("available", [False, True])
def test_empty_or_missing_local_snapshot_has_no_text(log_path: Path, available: bool) -> None:
    if available:
        log_path.write_bytes(b"")
    snapshotter = console.LocalLibvirtConsoleSnapshotter(secret_registry=SecretRegistry())
    assert asyncio.run(snapshotter.mark_boot_window(uuid4())) == 0
    assert asyncio.run(snapshotter.snapshot(uuid4())) is None


def test_local_snapshot_is_redacted(log_path: Path) -> None:
    registry = SecretRegistry()
    registry.register("console-fixture-value", scope=None)
    log_path.write_bytes(b"\xff console-fixture-value booted")
    snapshotter = console.LocalLibvirtConsoleSnapshotter(secret_registry=registry)
    assert asyncio.run(snapshotter.snapshot(uuid4())) == "\ufffd [REDACTED] booted".encode()


def test_controls_reject_absent_reader_without_local_fallback() -> None:
    port = cast(Any, object())
    runtime = ProviderRuntime(
        system_handle=libvirt_system_handle,
        profile_policy=port,
        provisioner=port,
        installer=port,
        booter=port,
        connector=port,
        controller=port,
        retriever=port,
        crash_postmortem=port,
        vmcore_introspector=port,
        live_introspector=port,
    )
    binding = ProviderBinding(ResourceKind.LOCAL_LIBVIRT, runtime)
    with pytest.raises(CategorizedError) as sysrq:
        diagnostic_sysrq._console_reader(_CONN, uuid4(), None)
    with pytest.raises(CategorizedError) as watch:
        watch_for_crash._console_reader(_CONN, uuid4(), binding)
    assert sysrq.value.details["reason"] == "console_reader_unavailable"
    assert watch.value.details["reason"] == "console_reader_unavailable"
