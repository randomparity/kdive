"""The real providers analyze the core version that the capture recorded (#3943)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

import pytest

from kdive.artifacts.storage import FetchedArtifact
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.local_libvirt.debug.introspect import LocalLibvirtVmcoreIntrospect
from kdive.providers.local_libvirt.retrieve.provider import LocalLibvirtRetrieve
from kdive.providers.ports.retrieve import CrashResult
from kdive.providers.remote_libvirt import composition as remote_composition
from kdive.providers.remote_libvirt.debug.introspect import RemoteLibvirtVmcoreIntrospect
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.store.objectstore import ObjectStore


class _Versions:
    """A store with several versions of one core; a read without a version gets the newest."""

    def __init__(self, cores: dict[str, bytes], *, down: bool = False) -> None:
        self.cores = cores
        self.down = down

    def get_artifact(
        self, key: str, etag: str | None, *, version_id: str | None = None
    ) -> FetchedArtifact:
        if key == "vmlinux":
            return FetchedArtifact(b"vmlinux", Sensitivity.SENSITIVE, "build")
        if self.down:
            raise CategorizedError("store down", category=ErrorCategory.INFRASTRUCTURE_FAILURE)
        data = self.cores.get(version_id or list(self.cores)[-1])
        if data is None:
            raise CategorizedError("gone", category=ErrorCategory.STALE_HANDLE)
        return FetchedArtifact(data, Sensitivity.SENSITIVE, "vmcore")


type _Read = Callable[[ObjectStore, Callable[[bytes], str]], object]


def _introspect(cls: Any) -> _Read:
    def read(store: ObjectStore, read_build_id: Callable[[bytes], str]) -> object:
        reader = cls.from_env(secret_registry=SecretRegistry(), store=store)
        reader._read_vmcore_build_id = read_build_id
        reader._open_program = lambda _core, _vmlinux: object()
        reader._run_helper = lambda _program, _name: {}
        return reader.from_vmcore(
            vmcore_ref="core",
            vmcore_version_id="recorded",
            debuginfo_ref="vmlinux",
            expected_build_id="BID",
        )

    return read


def _crash(build: Callable[[ObjectStore], Any], build_id_seam: str) -> _Read:
    def read(store: ObjectStore, read_build_id: Callable[[bytes], str]) -> object:
        reader = build(store)
        setattr(reader, build_id_seam, read_build_id)
        reader._run_crash = lambda _vmlinux, _core, _script: CrashResult(0, b"ok", b"")
        return reader.run_crash_postmortem(
            vmcore_ref="core",
            vmcore_version_id="recorded",
            debuginfo_ref="vmlinux",
            expected_build_id="BID",
            commands=["bt"],
        )

    return read


_READERS = pytest.mark.parametrize(
    "read",
    [
        pytest.param(_introspect(LocalLibvirtVmcoreIntrospect), id="local-introspect"),
        pytest.param(_introspect(RemoteLibvirtVmcoreIntrospect), id="remote-introspect"),
        pytest.param(
            _crash(
                lambda store: LocalLibvirtRetrieve.from_env(
                    secret_registry=SecretRegistry(), store=store
                ),
                "_read_vmcore_build_id",
            ),
            id="local-crash",
        ),
        pytest.param(
            _crash(
                lambda store: (
                    remote_composition.build_runtime(
                        secret_registry=SecretRegistry(), store=store
                    ).crash_postmortem
                ),
                "_read_build_id",
            ),
            id="remote-crash",
        ),
    ],
)


@_READERS
def test_real_provider_reads_the_recorded_core(read: _Read) -> None:
    analyzed: list[bytes] = []
    store = cast(ObjectStore, _Versions({"recorded": b"recorded core", "newer": b"newer core"}))

    read(store, lambda data: analyzed.append(data) or "BID")

    assert analyzed == [b"recorded core"]


@_READERS
def test_real_provider_refuses_when_the_recorded_core_is_gone(read: _Read) -> None:
    store = cast(ObjectStore, _Versions({"newer": b"newer core"}))

    with pytest.raises(CategorizedError) as refused:
        read(store, lambda _data: "BID")

    assert refused.value.category is ErrorCategory.STALE_HANDLE
    assert refused.value.details == {"reason": "vmcore_version_gone"}


@_READERS
def test_real_provider_does_not_call_an_outage_a_lost_core(read: _Read) -> None:
    store = cast(ObjectStore, _Versions({"recorded": b"recorded core"}, down=True))

    with pytest.raises(CategorizedError) as failed:
        read(store, lambda _data: "BID")

    assert failed.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert failed.value.details.get("reason") != "vmcore_version_gone"
