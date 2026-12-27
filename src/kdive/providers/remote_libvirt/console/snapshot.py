"""The console text of a remote-libvirt boot (ADR-0235).

The remote console is streamed out-of-band by a reconciler-resident
:class:`~kdive.providers.remote_libvirt.console.collector.ConsoleCollector` into rotating S3
parts. The boot worker cannot reach that in-process collector, so this snapshotter assembles the
System's already-uploaded parts itself. It reads the parts as of boot completion and may trail the
collector's pump latency.
"""

from __future__ import annotations

import asyncio
from uuid import UUID

from kdive.providers.remote_libvirt.console.wiring import RemoteConsolePartStore
from kdive.security.secrets.redaction import Redactor
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.store.assembly import UNCONFIGURED_OBJECT_STORE
from kdive.store.objectstore import ObjectStore


class RemoteLibvirtConsoleSnapshotter:
    """Assemble the console text of a boot from the System's S3 parts."""

    def __init__(
        self,
        store: ObjectStore = UNCONFIGURED_OBJECT_STORE,
        *,
        secret_registry: SecretRegistry | None = None,
    ) -> None:
        self._store = store
        self._secret_registry = secret_registry or SecretRegistry()

    def _redact(self, data: bytes) -> bytes:
        redactor = Redactor(registry=self._secret_registry)
        return redactor.redact_text(data.decode("utf-8", "replace")).encode("utf-8")

    async def mark_boot_window(self, system_id: UUID) -> int:
        """Return the next part index for ``system_id`` — this boot's window starts here.

        Read from the S3 part-index list (not the collector's memory), so it is unaffected by a
        collector restart/reconnect: ``_take_index`` keeps part indices monotonic (ADR-0241).
        """

        def _next_index() -> int:
            parts = RemoteConsolePartStore(self._store, "")
            existing = parts.list_part_indices(system_id)
            return (max(existing) + 1) if existing else 0

        return await asyncio.to_thread(_next_index)

    async def snapshot(self, system_id: UUID, start_index: int = 0) -> bytes | None:
        """Return the redacted text of this boot's parts (index ``>= start_index``), if any."""
        parts = RemoteConsolePartStore(self._store, "")
        data = await asyncio.to_thread(parts.assemble, system_id, start_index)
        if not data:
            return None
        # An idle seal holds no overlap back (ADR-0806), so a secret split across two parts is
        # whole only here, in the joined bytes.
        return await asyncio.to_thread(self._redact, data)
