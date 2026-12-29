"""The loop that removes dumps of lost captures (#4074). Which ones: tests/integration/ownership."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Collection
from typing import Any
from uuid import UUID, uuid4

import pytest

from kdive.jobs import capture_spool

_POOL: Any = object()


class _Spool:
    def __init__(self, dumps: Collection[UUID], remove: Callable[[UUID], None]) -> None:
        self._dumps = dumps
        self._remove = remove

    def executions(self) -> Collection[UUID]:
        return list(self._dumps)

    def remove(self, execution_id: UUID) -> None:
        self._remove(execution_id)


@pytest.fixture(autouse=True)
def all_captures_have_ended(monkeypatch: pytest.MonkeyPatch) -> None:
    async def ended(_pool: object, found: Collection[UUID]) -> list[UUID]:
        return list(found)

    monkeypatch.setattr(capture_spool, "_ended", ended)


def test_a_failed_removal_is_reported_and_tried_again(caplog: pytest.LogCaptureFixture) -> None:
    stuck, other = uuid4(), uuid4()
    dumps, faults = [stuck, other], [OSError("disk error"), OSError("disk error")]

    async def drive() -> None:
        loop, gone = asyncio.get_running_loop(), asyncio.Event()

        def remove(dump: UUID) -> None:
            if dump == stuck and faults:
                raise faults.pop()
            dumps.remove(dump)
            if not dumps:
                loop.call_soon_threadsafe(gone.set)

        cleanup = asyncio.create_task(
            capture_spool.clean_capture_spools(_POOL, [_Spool(dumps, remove)], interval_s=0)
        )
        async with asyncio.timeout(10):
            await gone.wait()
        cleanup.cancel()

    asyncio.run(drive())
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert (
        warnings
        == [f"the dump of lost capture {stuck} was not removed; trying again: disk error"] * 2
    )


def test_a_blocked_removal_delays_neither_the_loop_nor_the_exit() -> None:
    release = threading.Event()
    rescue = threading.Timer(20, release.set)  # so that a wrong version fails and does not hang
    rescue.start()

    async def drive() -> None:
        loop, blocked = asyncio.get_running_loop(), asyncio.Event()

        def remove(_dump: UUID) -> None:
            loop.call_soon_threadsafe(blocked.set)
            release.wait()

        cleanup = asyncio.create_task(
            capture_spool.clean_capture_spools(_POOL, [_Spool([uuid4()], remove)])
        )
        async with asyncio.timeout(10):
            await blocked.wait()
        cleanup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cleanup

    try:
        asyncio.run(drive())
        assert not release.is_set(), "the exit waited for the removal"
        threads = [t for t in threading.enumerate() if t.name == "capture-spool"]
        assert threads and all(thread.daemon for thread in threads)
    finally:
        rescue.cancel()
        release.set()
