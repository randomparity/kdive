"""What a failure to read or save a boot console does (#3942).

Who may save is tested with real workers in tests/integration/ownership/test_boot_console.py.
"""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch
from uuid import uuid4

import pytest
from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.artifacts.storage import StoredArtifact
from kdive.domain.errors import ErrorCategory
from kdive.domain.operations.jobs import Job
from kdive.jobs.handlers.runs.boot_console import BootConsole, SavedConsole
from kdive.providers.ports.console import ConsoleSnapshotReadError, ConsoleSnapshotter
from kdive.store.objectstore import ObjectStore
from tests.store.conftest import minio_store as minio_store
from tests.support.object_store import CreateOnlyStore


class _Snapshotter:
    """Give each of ``answers`` once, and the last one from then on."""

    def __init__(self, *answers: bytes | Exception | None) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[object, int]] = []

    async def mark_boot_window(self, _system_id: object) -> int:
        return 0

    async def snapshot(self, system_id: object, start_index: int = 0) -> bytes | None:
        self.calls.append((system_id, start_index))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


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


_UNREADABLE = ConsoleSnapshotReadError("no access", category=ErrorCategory.INFRASTRUCTURE_FAILURE)


@pytest.mark.parametrize("later", [None, b"", RuntimeError("s3"), _UNREADABLE], ids=repr)
def test_the_text_of_an_earlier_read_is_saved_when_a_later_one_fails(
    later: bytes | Exception | None,
) -> None:
    saved: list[bytes | None] = []

    class _Recorded(BootConsole):
        async def save(self, data: bytes | None) -> SavedConsole | None:
            saved.append(data)
            return None

    plain = _console(_Snapshotter(b"first", later))
    console = _Recorded(
        **{f.name: getattr(plain, f.name) for f in dataclasses.fields(plain) if f.init}
    )

    async def read_twice() -> None:
        assert await console.read() == b"first"
        await console.read_and_save()

    if later is _UNREADABLE:
        with pytest.raises(ConsoleSnapshotReadError):
            asyncio.run(read_twice())
    else:
        asyncio.run(read_twice())
    assert saved == [b"first"]


def test_a_later_text_replaces_an_earlier_one() -> None:
    console = _console(_Snapshotter(b"first", b"first and more"))
    assert asyncio.run(console.read()) == b"first"
    assert asyncio.run(console.read()) == b"first and more"


class _BadLine:
    """A store client that changes the text on its way to the store."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def put_object(self, **request: Any) -> Any:
        return self._client.put_object(**request | {"Body": b"other text"})


@pytest.mark.parametrize("damaged", [False, True])
def test_the_store_refuses_a_text_that_was_damaged_on_its_way(
    minio_store: ObjectStore, damaged: bool
) -> None:
    client = minio_store._client
    store = ObjectStore(_BadLine(client) if damaged else client, minio_store._bucket)
    console = _console(_Snapshotter(b"text"))
    console.store = store
    registered: list[StoredArtifact] = []

    async def register(_console: BootConsole, stored: StoredArtifact) -> Any:
        registered.append(stored)
        return SimpleNamespace(id=console.run_id)

    with patch.object(BootConsole, "_register", register):
        saved = asyncio.run(console.read_and_save())

    keys = minio_store.list_prefix(f"local/systems/{console.system_id}/")
    if damaged:
        assert (saved, registered, keys) == (None, [], [])
        return
    assert saved == SavedConsole(console.run_id, b"text")
    assert [stored.key for stored in registered] == keys
    head = minio_store.head(keys[0])
    assert head is not None and head.checksum_sha256 == registered[0].sha256_b64 is not None
