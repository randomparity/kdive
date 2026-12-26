"""The console log of a fake guest, saved for a Run (#3942).

Each snapshot is a new object with a new row, where the real adapters still replace one per Run.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from kdive.artifacts.catalog.registration import register_artifact_row
from kdive.artifacts.storage import ArtifactWriteRequest
from kdive.db.repositories import ARTIFACTS
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.providers.fault_inject._common import TENANT, StorePort
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.ports.console import ConsoleSnapshot
from kdive.security.secrets.redaction import Redactor
from kdive.security.secrets.secret_registry import SecretRegistry

if TYPE_CHECKING:
    from psycopg import AsyncConnection


class FaultInjectConsole:
    """ConsoleSnapshotter port over the guests of the inventory; a mark is a boot generation."""

    def __init__(
        self,
        inventory: FaultInjectInventory,
        store_factory: Callable[[], StorePort],
        secret_registry: SecretRegistry,
    ) -> None:
        self._inventory = inventory
        self._store_factory = store_factory
        self._secret_registry = secret_registry

    async def mark_boot_window(self, system_id: UUID) -> int:
        return self._inventory.guest(domain_name(system_id)).generation + 1

    async def snapshot(
        self, conn: AsyncConnection, system_id: UUID, run_id: UUID, start_index: int = 0
    ) -> ConsoleSnapshot | None:
        """Save the logs of the boots since ``start_index`` under a key of their own."""
        logs = self._inventory.guest(domain_name(system_id)).logs
        text = b"".join(log for generation, log in logs if generation >= start_index)
        if not text:
            return None
        redactor = Redactor(registry=self._secret_registry)
        data = redactor.redact_text(text.decode("utf-8", "replace")).encode("utf-8")
        request = ArtifactWriteRequest(
            tenant=TENANT,
            owner_kind="systems",
            owner_id=str(system_id),
            name=f"console-{run_id}-{uuid4()}",
            data=data,
            sensitivity=Sensitivity.REDACTED,
            retention_class="console",
        )
        stored = await asyncio.to_thread(self._store_factory().put_artifact, request)
        row = register_artifact_row(stored, owner_kind="systems", owner_id=system_id, run_id=run_id)
        async with conn.transaction():
            saved = await ARTIFACTS.insert(conn, row)
        return ConsoleSnapshot(saved.id, saved.object_key, data)
