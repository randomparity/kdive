"""Shared image retention policy and deletion helpers."""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol, runtime_checkable
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from kdive.artifacts.downloads import begin_removal, finish_removal
from kdive.artifacts.storage import ArtifactWriteRequest, HeadResult, ObjectListing, StoredArtifact
from kdive.domain.catalog.images import ImageState, ImageVisibility
from kdive.domain.errors import CategorizedError
from kdive.images.cataloging.read_model import image_referenced_by_live_system

_log = logging.getLogger(__name__)

_PRIVATE_VISIBILITY = ImageVisibility.PRIVATE.value


@runtime_checkable
class ImageSweepStore(Protocol):
    """The object-store port the image sweeps and the reconcile inventory pass share.

    The sweeps use ``list_image_objects``/``head``/``head_present``/``delete_version`` and
    ``delete_retired_key_batch``; the inventory reconcile
    additionally uploads a staged image's captured kernel ``.config`` via ``put_artifact``
    (ADR-0336). The real :class:`~kdive.store.objectstore.ObjectStore` satisfies this combined
    surface, and the reconcile loop holds that store, so the shared port keeps one type flowing to
    both consumers.
    """

    def list_image_objects(self) -> list[ObjectListing]: ...
    def head(self, key: str) -> HeadResult | None: ...
    def head_present(self, key: str) -> bool: ...
    def delete_version(self, key: str, version_id: str) -> None: ...
    def delete_retired_key_batch(self, key: str, limit: int) -> bool: ...
    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact: ...


async def repair_expired_private_images(conn: AsyncConnection, store: ImageSweepStore) -> int:
    """Delete expired private images whose retention guards allow pruning.

    Candidates are ``private`` rows with ``expires_at < now()``. Each row is rechecked under
    :func:`expire_one_private_image`, which holds the row lock while honoring both the
    non-terminal-System reference guard and the concurrent-extend fence.
    """
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT id, object_key, kernel_config_key FROM image_catalog "
            "WHERE visibility = %s AND state <> %s "
            "AND expires_at IS NOT NULL AND expires_at < now()",
            (_PRIVATE_VISIBILITY, ImageState.PENDING.value),
        )
        candidates = await cur.fetchall()
    pruned = 0
    for cand in candidates:
        if await expire_one_private_image(
            conn, store, cand["id"], cand["object_key"], cand["kernel_config_key"]
        ):
            pruned += 1
    return pruned


async def expire_one_private_image(
    conn: AsyncConnection,
    store: ImageSweepStore,
    row_id: UUID,
    object_key: str | None,
    config_key: str | None,
) -> bool:
    """Delete one expired private image's objects and row if no retention guard blocks it.

    The locked ``expires_at < now()`` re-read is the extend fence: a concurrent operator extend
    committed after candidate selection turns this into a no-op. The reference guard runs under
    the same transaction so a System that still uses the image defers expiry. Object deletion
    precedes row deletion so a crash leaves at most a dangling row for the reconciler to heal; the
    kernel ``.config`` sibling (``config_key``, ADR-0317) is deleted alongside the qcow2 for prompt
    reclamation (the leaked-sweep is the backstop for the other row-deletion paths). Each retired
    key gets one 20-version batch per invocation. The row remains until both sibling keys report a
    complete history, which makes it the durable retry marker. The image also waits
    while a download link to its config is valid (#3942).
    """
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT 1 FROM image_catalog "
            "WHERE id = %s AND visibility = %s AND state <> %s "
            "  AND expires_at IS NOT NULL AND expires_at < now() FOR UPDATE",
            (row_id, _PRIVATE_VISIBILITY, ImageState.PENDING.value),
        )
        if await cur.fetchone() is None:
            return False
        if await image_referenced_by_live_system(cur, row_id):
            _log.info(
                "images: expired private image %s referenced by a non-terminal System; "
                "deferring expiry",
                row_id,
            )
            return False
        complete = True
        keys = [key for key in (object_key, config_key) if key is not None]
        if not await begin_removal(conn, keys):
            return False
        for key in keys:
            try:
                if not await asyncio.to_thread(store.delete_retired_key_batch, key, 20):
                    complete = False
            except CategorizedError:
                _log.warning(
                    "images: expired private image %s retired-key batch failed; retry next pass",
                    row_id,
                    exc_info=True,
                )
                complete = False
        if not complete:
            return False
        await cur.execute("DELETE FROM image_catalog WHERE id = %s", (row_id,))
        await finish_removal(conn, keys)
    _log.info("images: expired private image %s pruned (object + row deleted)", row_id)
    return True
