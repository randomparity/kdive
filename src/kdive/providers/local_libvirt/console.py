"""Local provider console collaborators (ADR-0864)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import UUID

from psycopg import AsyncConnection

from kdive.domain.errors import CategorizedError
from kdive.providers.ports.console import ConsoleSnapshotReadError, ConsoleWindowRead
from kdive.providers.shared.console_evidence import read_redacted_console
from kdive.providers.shared.runtime_paths import (
    console_log_path,
    read_boot_nonce,
    read_console_log,
)
from kdive.security.secrets.secret_registry import SecretRegistry


class LocalLibvirtConsoleReader:
    """Read cumulative raw local console bytes; control callers own final redaction."""

    async def read_window(
        self, conn: AsyncConnection, system_id: UUID, start_index: int = 0
    ) -> ConsoleWindowRead:
        if start_index != 0:
            raise ValueError("local console reads are cumulative; use start_index=0")
        boot, data = await asyncio.to_thread(_read_one_boot, console_log_path(system_id))
        return ConsoleWindowRead(data, 0, True, boot)


def _read_one_boot(path: Path) -> tuple[str | None, bytes]:
    """Read the log and the boot that wrote it, again if the domain started in between.

    A start empties the log, then changes the nonce, then runs the guest. So text read between
    two equal nonces is of that boot.
    """
    while True:
        before = _boot_nonce(path)
        data = read_console_log(path)
        if _boot_nonce(path) == before:
            return before, data


def _boot_nonce(path: Path) -> str | None:
    try:
        return read_boot_nonce(path, path.stat().st_uid) or None
    except OSError:
        return None


class LocalLibvirtConsoleSnapshotter:
    """Read the current boot's local file, redacted."""

    def __init__(self, *, secret_registry: SecretRegistry) -> None:
        self._secret_registry = secret_registry

    async def mark_boot_window(self, system_id: UUID) -> int:
        return 0

    async def snapshot(self, system_id: UUID, start_index: int = 0) -> bytes | None:
        try:
            return await read_redacted_console(system_id, self._secret_registry)
        except CategorizedError as exc:
            raise ConsoleSnapshotReadError(
                str(exc), category=exc.category, details=exc.details, terminal=exc.terminal
            ) from exc
