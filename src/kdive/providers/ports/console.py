"""Provider-owned console reads and boot snapshots (ADR-0235, ADR-0429, ADR-0864).

Local files and remote object-store parts use explicit collaborators. Missing ports never imply
a storage backend. A provider only reads; the boot handler saves what it returns (#3942). Control
callers redact buffers before persistence or response, retaining
local raw byte offsets; remote readers additionally redact at their own seam (ADR-0429).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple, Protocol
from uuid import UUID

from kdive.domain.errors import CategorizedError

if TYPE_CHECKING:
    from psycopg import AsyncConnection


class ConsoleSnapshotReadError(CategorizedError):
    """A console-source read failure that fails the boot instead of counting as no text."""


class ConsoleSnapshotter(Protocol):
    """Read the console text of a System's current boot. An implementation saves nothing."""

    async def mark_boot_window(self, system_id: UUID) -> int:
        """Return the boot-window mark to record before the boot starts (ADR-0241).

        For a part-based collector this is the next part index (parts produced from now on belong
        to this boot). The boot handler reads it before ``booter.boot`` and passes it back to
        :meth:`snapshot` as ``start_index`` so only this boot's parts are assembled. A part-store
        failure propagates; the boot handler logs it and uses mark ``0`` (cumulative — the
        pre-slicing behavior).
        """
        ...

    async def snapshot(self, system_id: UUID, start_index: int = 0) -> bytes | None:
        """Return the redacted console text of this boot window, or ``None`` if there is none yet.

        ``start_index`` (the mark from :meth:`mark_boot_window`) slices to one boot window: only
        parts with index ``>= start_index`` are assembled (ADR-0241). Default ``0`` is the whole
        history. ConsoleSnapshotReadError fails the boot and keeps its operator remediation. The
        boot handler logs any other failure and goes on without the text.
        """
        ...


class ConsoleWindowRead(NamedTuple):
    """Internal console buffer and provider-specific cursor/freshness, never a safe-output type.

    Control consumers must redact ``data`` before publishing or persisting it. Local data remains
    raw so capture byte offsets retain their meaning; remote data is also redacted by its reader.
    Remote ``next_index`` is the highest observed part index plus one, or the requested index for
    an empty window. Local reads are cumulative: start/next index is always zero. ``pumped`` is
    true after a successful local read, or when the remote console-hosting leader is alive. False
    means an un-pumped source, rather than a silent console; each control caller owns that policy.
    ``boot_id`` changes with every start that creates the domain, and ``data`` is then empty of
    earlier text. It does not change when a running domain is reset or reboots, so ``data`` can hold
    text of several boots. It is ``None`` where the source does not know its start.
    """

    data: bytes
    next_index: int
    pumped: bool
    boot_id: str | None = None


class ConsoleReader(Protocol):
    """Read a running System's console through its provider (ADR-0429, ADR-0864).

    Propagate source/database failures; do not return an empty successful result for failed I/O.
    A missing local log retains the existing empty-file behavior. Control consumers own final
    redaction and freshness policy; remote readers also re-redact assembled parts at their seam.
    """

    async def read_window(
        self, conn: AsyncConnection, system_id: UUID, start_index: int = 0
    ) -> ConsoleWindowRead:
        """Read console bytes and freshness; consumers must redact before output.

        Remote reads assemble parts at indices >= ``start_index`` and report a next-part cursor.
        Local reads accept only zero and return the cumulative raw file with next index zero;
        a nonzero local index raises ValueError, recoverable by requesting zero. Read failures
        propagate. Neither errors nor an un-pumped source imply a silent successful console.
        """
        ...
