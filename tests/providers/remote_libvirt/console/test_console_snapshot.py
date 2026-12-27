"""The remote console snapshotter assembles one boot's text from S3 parts (ADR-0235)."""

from __future__ import annotations

import asyncio
from typing import cast
from uuid import UUID, uuid4

from kdive.providers.remote_libvirt.console.snapshot import RemoteLibvirtConsoleSnapshotter
from kdive.providers.remote_libvirt.console.wiring import RemoteConsolePartStore
from kdive.security.secrets.redaction import REDACTION
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.store.objectstore import ObjectStore
from tests.providers.remote_libvirt.fakes import FakeObjectStore


def _seed_parts(store: FakeObjectStore, system_id: UUID, parts: list[bytes]) -> None:
    part_store = RemoteConsolePartStore(store, "")
    for index, data in enumerate(parts):
        part_store.put_part(system_id, index, data)


def _snapshotter(
    store: FakeObjectStore, registry: SecretRegistry | None = None
) -> RemoteLibvirtConsoleSnapshotter:
    return RemoteLibvirtConsoleSnapshotter(cast("ObjectStore", store), secret_registry=registry)


def test_mark_boot_window_is_next_part_index() -> None:
    store = FakeObjectStore()
    system_id = uuid4()
    assert asyncio.run(_snapshotter(store).mark_boot_window(system_id)) == 0
    _seed_parts(store, system_id, [b"a", b"b"])  # parts 0, 1
    assert asyncio.run(_snapshotter(store).mark_boot_window(system_id)) == 2


def test_snapshot_slices_to_boot_window() -> None:
    # Prior boot wrote parts 0..1 (ending in a panic); this boot's window starts at the mark.
    store = FakeObjectStore()
    system_id = uuid4()
    prior = [b"prior ", b"Kernel panic\n"]
    _seed_parts(store, system_id, prior)
    mark = asyncio.run(_snapshotter(store).mark_boot_window(system_id))
    # A healthy boot whose bytes never rotated into a part has no text.
    assert asyncio.run(_snapshotter(store).snapshot(system_id, mark)) is None

    _seed_parts(store, system_id, [*prior, b"this boot READY\n"])

    snapshot = _snapshotter(store).snapshot
    assert asyncio.run(snapshot(system_id, mark)) == b"this boot READY\n"
    assert asyncio.run(snapshot(system_id)) == b"prior Kernel panic\nthis boot READY\n"


def test_snapshot_writes_nothing() -> None:
    store = FakeObjectStore()
    system_id = uuid4()
    _seed_parts(store, system_id, [b"boot ...\n"])
    before = dict(store.objects)
    assert asyncio.run(_snapshotter(store).snapshot(system_id)) is not None
    assert store.objects == before


def test_snapshot_redacts_a_secret_split_across_two_parts() -> None:
    # An idle seal (ADR-0806) can leave the two halves of a secret in adjacent parts; only the
    # joined bytes hold the whole value, so the snapshot must redact after assembling.
    secret = "abcdefghijklmnop"  # pragma: allowlist secret - synthetic test redaction target
    registry = SecretRegistry()
    registry.register(secret, scope=None)
    store = FakeObjectStore()
    system_id = uuid4()
    _seed_parts(store, system_id, [b"boot " + secret[:8].encode(), secret[8:].encode() + b"\n"])

    text = asyncio.run(_snapshotter(store, registry).snapshot(system_id))

    assert text is not None
    assert secret.encode() not in text
    assert REDACTION.encode() in text
