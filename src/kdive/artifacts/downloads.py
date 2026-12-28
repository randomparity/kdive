"""Signed download links that name one version and keep their object (#3942, ADR 0902).

A link is returned only after its protection and its audit entry are committed. Vmcore links have a
protection of their own (:mod:`kdive.artifacts.vmcore_retention`).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

import psycopg
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

import kdive.config as config
from kdive.artifacts.vmcore_retention import signed_get_deadline
from kdive.config.core_settings import ARTIFACT_DOWNLOAD_TTL_SECONDS
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.serialization import JsonValue

_log = logging.getLogger(__name__)

#: The server signs, the store checks the expiry and the database ends the protection, each with its
#: own clock. This is how far the clocks may differ; S3 has the same limit for signed requests.
CLOCK_ALLOWANCE = timedelta(minutes=15)
BEING_REMOVED = "being_removed"


class DownloadStore(Protocol):
    """The one store call that a link needs."""

    def presign_get(self, key: str, *, expires_in: int, version_id: str) -> str: ...


@dataclass(frozen=True, slots=True)
class DownloadLink:
    """A link whose object stays until the link has expired."""

    url: str
    server_time: datetime
    expires_at: datetime

    def times(self) -> dict[str, JsonValue]:
        """The two times that a response shows next to the link."""
        return {
            "server_time": self.server_time.isoformat(),
            "download_expires_at": self.expires_at.isoformat(),
        }


async def grant_download(
    pool: AsyncConnectionPool,
    store: DownloadStore,
    key: str,
    version_id: str,
    *,
    confirm: Callable[[AsyncConnection], Awaitable[None]],
) -> DownloadLink:
    """Sign a link to one version of ``key`` and return it once it is audited and protected.

    ``confirm`` runs in the transaction of the grant. It locks the row that owns the object, checks
    again that the caller may read it, and writes the audit entry.

    Raises:
        CategorizedError: the object is being removed, ``confirm`` refused, or the store or the
            database failed. No link was given out.
    """
    ttl = config.require(ARTIFACT_DOWNLOAD_TTL_SECONDS)
    url = await asyncio.to_thread(store.presign_get, key, expires_in=ttl, version_id=version_id)
    try:
        async with pool.connection() as conn, conn.transaction():
            await confirm(conn)
            return await protect_download(conn, key, url)
    except psycopg.Error as exc:
        raise CategorizedError(
            "the download link could not be saved, so it was not given out; call again",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
        ) from exc


async def lock_artifact_row(conn: AsyncConnection, key: str) -> None:
    """Hold the row of the object at ``key``, or raise if the object has been removed."""
    cur = await conn.execute("SELECT 1 FROM artifacts WHERE object_key = %s FOR KEY SHARE", (key,))
    if await cur.fetchone() is None:
        raise CategorizedError(
            "this object has been removed",
            category=ErrorCategory.NOT_FOUND,
            details={"reason": "removed"},
        )


async def protect_download(conn: AsyncConnection, key: str, url: str) -> DownloadLink:
    """Keep ``key`` until ``url`` has expired. Holds only if the caller commits."""
    expires_at = signed_get_deadline(url)
    cur = await conn.execute(
        "INSERT INTO object_downloads AS d (object_key, protected_until) VALUES (%s, %s) "
        "ON CONFLICT (object_key) DO UPDATE "
        "SET protected_until = GREATEST(d.protected_until, EXCLUDED.protected_until) "
        "WHERE d.removal_started_at IS NULL",
        (key, expires_at + CLOCK_ALLOWANCE),
    )
    if cur.rowcount == 0:
        raise CategorizedError(
            "this object is being removed, so no download link is given",
            category=ErrorCategory.NOT_FOUND,
            details={"reason": BEING_REMOVED},
        )
    server_time = datetime.now(UTC)  # the clock that signed the link
    if server_time >= expires_at:
        raise CategorizedError(
            "the download link expired before it could be saved; call again",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
        )
    return DownloadLink(url, server_time, expires_at)


async def begin_removal(conn: AsyncConnection, keys: Iterable[str]) -> bool:
    """Bar new links to ``keys``, or return ``False`` if a link to one of them is still valid.

    The caller commits before it deletes the first object. A removal that was cut off stays begun,
    and the next pass gets ``True`` again.
    """
    wanted = sorted(set(keys))
    async with conn.transaction():
        cur = await conn.execute(
            "INSERT INTO object_downloads AS d (object_key, removal_started_at) "
            "SELECT k, clock_timestamp() FROM unnest(%s::text[]) AS k ORDER BY k "
            "ON CONFLICT (object_key) DO UPDATE SET protected_until = NULL, "
            "removal_started_at = COALESCE(d.removal_started_at, clock_timestamp()) "
            "WHERE d.removal_started_at IS NOT NULL OR d.protected_until <= clock_timestamp()",
            (wanted,),
        )
        if cur.rowcount == len(wanted):
            return True
        await waits_for_download(conn, wanted)
        raise psycopg.Rollback
    return False


async def is_being_removed(conn: AsyncConnection, keys: Iterable[str]) -> bool:
    """Whether the removal of one of ``keys`` has begun, so that it may be gone already."""
    cur = await conn.execute(
        "SELECT 1 FROM object_downloads "
        "WHERE object_key = ANY(%s) AND removal_started_at IS NOT NULL",
        (list(keys),),
    )
    return await cur.fetchone() is not None


async def waits_for_download(conn: AsyncConnection, keys: Iterable[str]) -> bool:
    """Whether a link to one of ``keys`` is still valid. Logs which one and until when."""
    cur = await conn.execute(
        "SELECT object_key, protected_until FROM object_downloads "
        "WHERE object_key = ANY(%s) AND protected_until > clock_timestamp()",
        (list(keys),),
    )
    waiting = await cur.fetchall()
    for key, until in waiting:
        _log.info("removal of object %s waits for a download link until %s", key, until)
    return bool(waiting)


async def finish_removal(conn: AsyncConnection, keys: Iterable[str]) -> None:
    """Forget ``keys``, in the transaction that deletes the rows of the removed objects."""
    await conn.execute("DELETE FROM object_downloads WHERE object_key = ANY(%s)", (list(keys),))
