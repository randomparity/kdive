"""What a failure to read or save a boot console does (#3942).

Who may save is tested with real workers in tests/integration/ownership/test_boot_console.py.
"""

from __future__ import annotations

import asyncio
from typing import cast
from uuid import uuid4

import pytest
from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.domain.errors import ErrorCategory
from kdive.domain.operations.jobs import Job
from kdive.jobs.handlers.runs.boot_console import BootConsole
from kdive.providers.ports.console import ConsoleSnapshotReadError, ConsoleSnapshotter
from tests.support.object_store import CreateOnlyStore


class _Snapshotter:
    def __init__(self, answer: bytes | Exception | None) -> None:
        self.answer = answer
        self.calls: list[tuple[object, int]] = []

    async def mark_boot_window(self, _system_id: object) -> int:
        return 0

    async def snapshot(self, system_id: object, start_index: int = 0) -> bytes | None:
        self.calls.append((system_id, start_index))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _console(snapshotter: _Snapshotter | None, store: CreateOnlyStore | None = None) -> BootConsole:
    return BootConsole(
        conn=cast(AsyncConnection, object()),
        job=cast(Job, object()),
        system_id=uuid4(),
        run_id=uuid4(),
        snapshotter=cast(ConsoleSnapshotter | None, snapshotter),
        store=(store or CreateOnlyStore()).port(),
        credential=SecretStr("unused"),
        mark=7,
    )


def test_the_text_is_read_from_the_mark_of_this_boot() -> None:
    snapshotter = _Snapshotter(b"text")
    console = _console(snapshotter)
    assert asyncio.run(console.read()) == b"text"
    assert snapshotter.calls == [(console.system_id, 7)]


@pytest.mark.parametrize(
    "snapshotter", [None, _Snapshotter(None), _Snapshotter(b""), _Snapshotter(RuntimeError("s3"))]
)
def test_an_attempt_without_text_saves_nothing(snapshotter: _Snapshotter | None) -> None:
    store = CreateOnlyStore()
    assert asyncio.run(_console(snapshotter, store).read_and_save()) is None
    assert store.created == []


def test_a_fatal_read_failure_is_raised() -> None:
    error = ConsoleSnapshotReadError("no access", category=ErrorCategory.INFRASTRUCTURE_FAILURE)
    with pytest.raises(ConsoleSnapshotReadError) as caught:
        asyncio.run(_console(_Snapshotter(error)).read_and_save())
    assert caught.value is error
