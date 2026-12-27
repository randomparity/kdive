"""The console log of a fake guest (#3942)."""

from __future__ import annotations

from uuid import UUID

from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.security.secrets.redaction import Redactor
from kdive.security.secrets.secret_registry import SecretRegistry


class FaultInjectConsole:
    """ConsoleSnapshotter port over the guests of the inventory; a mark is a boot generation."""

    def __init__(self, inventory: FaultInjectInventory, secret_registry: SecretRegistry) -> None:
        self._inventory = inventory
        self._secret_registry = secret_registry

    async def mark_boot_window(self, system_id: UUID) -> int:
        return self._inventory.guest(domain_name(system_id)).generation + 1

    async def snapshot(self, system_id: UUID, start_index: int = 0) -> bytes | None:
        """Return the logs of the boots since ``start_index``."""
        logs = self._inventory.guest(domain_name(system_id)).logs
        text = b"".join(log for generation, log in logs if generation >= start_index)
        redactor = Redactor(registry=self._secret_registry)
        return redactor.redact_text(text.decode("utf-8", "replace")).encode("utf-8") or None
