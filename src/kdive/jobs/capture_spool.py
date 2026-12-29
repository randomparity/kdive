"""Remove the dump files that lost captures left on the worker's host (#4074, ADR 0902).

The worker does this and not the reconciler, because the worker created the files.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import threading
from collections.abc import Callable, Collection, Sequence
from uuid import UUID

from psycopg_pool import AsyncConnectionPool

from kdive.providers.ports.capture_spool import CaptureSpoolPort

_log = logging.getLogger(__name__)

_INTERVAL_S = 60.0


async def clean_capture_spools(
    pool: AsyncConnectionPool,
    spools: Sequence[CaptureSpoolPort],
    *,
    interval_s: float = _INTERVAL_S,
) -> None:
    """Remove leftovers now and then after each interval, until cancelled."""
    while spools:
        for spool in spools:
            try:
                await remove_ended_captures(pool, spool)
            except Exception:  # noqa: BLE001 - the next pass tries again
                _log.warning("the cleanup of lost vmcore dumps failed; trying again", exc_info=True)
        await asyncio.sleep(interval_s)


async def remove_ended_captures(pool: AsyncConnectionPool, spool: CaptureSpoolPort) -> int:
    """Remove each dump whose capture is proved to have ended; return how many.

    A capture has ended when its recorded change is closed. This worker closes the change of its own
    capture only after the provider call has returned, so it no longer reads the file then.
    """
    removed = 0
    for execution_id in await _ended(pool, await _in_thread(spool.executions)):
        try:
            await _in_thread(functools.partial(spool.remove, execution_id))
        except Exception:  # noqa: BLE001 - one dump must not keep the others
            _log.warning(
                "the dump of lost capture %s was not removed; trying again",
                execution_id,
                exc_info=True,
            )
            continue
        removed += 1
        _log.info("removed the dump of lost capture %s", execution_id)
    return removed


async def _ended(pool: AsyncConnectionPool, found: Collection[UUID]) -> list[UUID]:
    """Return which of these captures have a closed change. An unknown ID is not one of them."""
    if not found:
        return []
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT v.id FROM vmcore_capture_executions v JOIN effects e ON e.id = v.change_id "
            "WHERE v.id = ANY(%s) AND e.closed_at IS NOT NULL",
            (list(found),),
        )
        return [row[0] for row in await cursor.fetchall()]


async def _in_thread[T](call: Callable[[], T]) -> T:
    """Run ``call`` in a daemon thread.

    Threads of ``asyncio.to_thread`` are shared with the jobs, and the process waits for them when
    it stops. A slow disk must hold up neither.
    """
    loop = asyncio.get_running_loop()
    done: asyncio.Future[T] = loop.create_future()

    def settle(finish: Callable[[], None]) -> None:
        if not done.done():  # else the caller was cancelled
            finish()

    def run() -> None:
        try:
            finish = functools.partial(done.set_result, call())
        except Exception as exc:  # noqa: BLE001 - raised again in the caller
            finish = functools.partial(done.set_exception, exc)
        with contextlib.suppress(RuntimeError):  # the loop is closed; nobody waits
            loop.call_soon_threadsafe(settle, finish)

    threading.Thread(target=run, name="capture-spool", daemon=True).start()
    return await done
