"""The console text of one boot attempt, saved where no other attempt can touch it (#3942)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import NamedTuple
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.artifacts.catalog.discard import discard_unregistered_objects
from kdive.artifacts.catalog.registration import register_artifact_row
from kdive.artifacts.storage import (
    ConditionalArtifactWriteRequest,
    StoredArtifact,
    artifact_key,
)
from kdive.db.repositories import ARTIFACTS, SYSTEMS
from kdive.domain.catalog.artifacts import Artifact, Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.rules import TERMINAL_SYSTEM_STATES
from kdive.domain.operations.jobs import Job
from kdive.providers.ports.console import ConsoleSnapshotReadError, ConsoleSnapshotter
from kdive.services.effects import locked_target, require_claim
from kdive.store.objectstore import ObjectStore

_log = logging.getLogger(__name__)

_OWNER_KIND = "systems"


class SavedConsole(NamedTuple):
    """A saved console text: the id of its artifact row and its redacted bytes."""

    id: UUID
    data: bytes


@dataclass(slots=True, kw_only=True)
class BootConsole:
    """The console of the boot that one job attempt makes.

    Only the source read may fail the boot, and only with ``ConsoleSnapshotReadError``. Any other
    failure is logged and leaves the attempt without console text.
    """

    conn: AsyncConnection
    job: Job
    system_id: UUID
    run_id: UUID
    snapshotter: ConsoleSnapshotter | None
    store: ObjectStore
    credential: SecretStr
    mark: int = 0
    _last_read: bytes | None = field(init=False, default=None)

    async def read(self) -> bytes | None:
        """Return the redacted text that this boot has written so far, or ``None``."""
        if self.snapshotter is None:
            return None
        try:
            text = await self.snapshotter.snapshot(self.system_id, self.mark) or None
        except ConsoleSnapshotReadError:
            raise
        except Exception:
            self._warn("reading the console failed")
            return None
        self._last_read = text or self._last_read
        return text

    async def save(self, data: bytes | None) -> SavedConsole | None:
        """Save ``data`` as an object and a row of its own, or return ``None``."""
        if not data:
            return None
        try:
            stored = await asyncio.to_thread(self._create, data)
        except Exception:
            self._warn("uploading the console failed")
            return None
        try:
            row = await self._register(stored)
        except Exception:
            self._warn("the uploaded console was not saved")
            await discard_unregistered_objects(
                self.store, [stored], still_unregistered=self._unregistered
            )
            return None
        return SavedConsole(row.id, data)

    async def read_and_save(self) -> SavedConsole | None:
        """Read the console and save it, or what an earlier read of this boot returned."""
        try:
            await self.read()
        finally:
            saved = await self.save(self._last_read)
        return saved

    def _create(self, data: bytes) -> StoredArtifact:
        """Create the object under a key that no other attempt uses."""
        key = artifact_key(
            "local", _OWNER_KIND, str(self.system_id), f"console-{self.run_id}-{uuid4()}"
        )
        created = self.store.create_if_absent(
            ConditionalArtifactWriteRequest(
                key=key,
                data=data,
                metadata={},
                sensitivity=Sensitivity.REDACTED,
                retention_class="console",
            )
        )
        if isinstance(created, StoredArtifact):
            return created
        # Nobody else knows the key. So the reply to the first request was lost, and the client
        # sent it again.
        head = self.store.head(key)
        if head is None:
            raise CategorizedError(
                "the uploaded console is gone",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"object_key": key},
            )
        return StoredArtifact(key, head.etag, Sensitivity.REDACTED, "console", head.version_id)

    async def _register(self, stored: StoredArtifact) -> Artifact:
        """Save the row, unless this worker lost the job or the System is gone.

        Objects without a row are removed once their System is gone, so none may get a row then.
        """
        row = register_artifact_row(
            stored, owner_kind=_OWNER_KIND, owner_id=self.system_id, run_id=self.run_id
        )
        async with locked_target(self.conn, self.system_id, None):
            system = await SYSTEMS.get(self.conn, self.system_id)
            if system is None or system.state in TERMINAL_SYSTEM_STATES:
                raise CategorizedError(
                    "the System of this console is gone",
                    category=ErrorCategory.CONFLICT,
                    details={"system_id": str(self.system_id)},
                )
            await require_claim(self.conn, self.job, credential=self.credential)
            return await ARTIFACTS.insert(self.conn, row)

    async def _unregistered(self, key: str) -> bool:
        found = await self.conn.execute("SELECT 1 FROM artifacts WHERE object_key = %s", (key,))
        return await found.fetchone() is None

    def _warn(self, what: str) -> None:
        _log.warning(
            "%s for system %s run %s",
            what,
            self.system_id,
            self.run_id,
            exc_info=True,
        )
