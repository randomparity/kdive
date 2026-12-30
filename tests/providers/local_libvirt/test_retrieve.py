"""Tests for the local-libvirt Retrieve plane (ADR-0031)."""

from __future__ import annotations

import base64
import hashlib
import re
import sys
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest

from kdive.artifacts.storage import (
    ConditionalArtifactWriteRequest,
    HeadResult,
    StoredArtifact,
)
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.images.families._fedora_customize import fadump_capture_unit_source
from kdive.providers.local_libvirt.retrieve.guestfs import (
    _VAR_CRASH_GLOB,
    _VAR_CRASH_INCOMPLETE_GLOB,
    _LibguestfsCoreReader,
    _mount_guest_filesystems,
)
from kdive.providers.local_libvirt.retrieve.kdump import HarvestOutcome, harvest_vmcore
from kdive.providers.local_libvirt.retrieve.provider import LocalLibvirtRetrieve
from kdive.providers.ports.retrieve import (
    CaptureOutput,
    CrashOutput,
    CrashResult,
)
from kdive.providers.shared.runtime_paths import WORKER_READABILITY_REMEDIATION
from kdive.security.artifacts.crash_commands import crash_command_rejection_reason
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.clock import STORE_MTIME

_ALLOW = frozenset({"bt", "log", "ps", "p", "rd"})

_SYS = UUID("33333333-3333-3333-3333-333333333333")
_RUN = UUID("44444444-4444-4444-4444-444444444444")
_TENANT = "local"


@pytest.mark.parametrize("command", ["bt", "  log ", "ps -A", "p jiffies"])
def test_allowed_commands_pass(command: str) -> None:
    assert crash_command_rejection_reason(command, _ALLOW) is None


@pytest.mark.parametrize(
    "command",
    [
        "",
        "   ",
        "bt | sh",
        "log > /etc/passwd",
        "rd `whoami`",
        "ps; reboot",
        "log $(id)",
        "!touch x",
        "log\nbt",
        "nuke now",
    ],
)
def test_rejected_commands_have_a_reason(command: str) -> None:
    assert crash_command_rejection_reason(command, _ALLOW) is not None


def _sha256_b64(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")


@dataclass
class _FakeStore:
    """Records both byte puts and streamed puts; serves a matching ``head`` for verification."""

    puts: list[tuple[str, str, Sensitivity, bytes]] = field(default_factory=list)
    streams: list[tuple[str, str, Path, str]] = field(default_factory=list)
    heads: dict[str, HeadResult] = field(default_factory=dict)
    fail_on: str | None = None

    def create_if_absent(self, request: ConditionalArtifactWriteRequest) -> StoredArtifact:
        name = request.key.rsplit("/", 1)[-1]
        if self.fail_on == name:
            raise CategorizedError(
                "synthetic put failure", category=ErrorCategory.INFRASTRUCTURE_FAILURE
            )
        assert request.metadata["vmcore-execution"] == str(UUID(int=1))
        assert request.metadata["vmcore-kind"] == "capture"
        if isinstance(request.data, Path):
            assert request.sha256_b64 is not None
            self.streams.append((request.key, name, request.data, request.sha256_b64))
            size = request.data.stat().st_size
        else:
            self.puts.append((request.key, name, request.sensitivity, request.data))
            size = len(request.data)
        self.heads[request.key] = HeadResult(
            size_bytes=size,
            checksum_sha256=request.sha256_b64,
            etag="etag-" + name,
            sensitivity=request.sensitivity,
            last_modified=STORE_MTIME,
            version_id="test-version",
            metadata=request.metadata,
        )
        return StoredArtifact(
            request.key,
            "etag-" + name,
            request.sensitivity,
            request.retention_class,
            "test-version",
        )

    def head(self, key: str) -> HeadResult | None:
        return self.heads.get(key)


def _kdump_retriever(
    store: _FakeStore, *, core_path: Path | None, build_id: str = "deadbeef"
) -> LocalLibvirtRetrieve:
    return LocalLibvirtRetrieve(
        tenant=_TENANT,
        store_factory=lambda: store,
        wait_for_vmcore=lambda system_id: HarvestOutcome(
            core=core_path, incomplete_found=False, core_written_at=123.0
        ),
        read_vmcore_build_id=lambda data: pytest.fail("bytes build-id seam used on kdump path"),
        read_vmcore_build_id_from_file=lambda path: build_id,
        extract_redacted_from_file=lambda path: b"dmesg: password=[REDACTED]",
        host_dump_capture=lambda *_: pytest.fail("host_dump seam used on kdump path"),
        secret_registry=SecretRegistry(),
    )


def _spooled_core(tmp_path: Path, data: bytes) -> Path:
    """A core in its own spool dir, mirroring ``_real_wait_for_vmcore``'s ``mkdtemp`` layout."""
    spool = tmp_path / "spool"
    spool.mkdir()
    core = spool / "vmcore"
    core.write_bytes(data)
    return core


def test_a_kdump_core_without_a_file_time_is_refused(tmp_path: Path) -> None:
    core = _spooled_core(tmp_path, b"RAWCORE")
    store = _FakeStore()
    retriever = _kdump_retriever(store, core_path=core)
    retriever._wait_for_vmcore = lambda _system: HarvestOutcome(core=core, incomplete_found=False)

    with pytest.raises(CategorizedError) as caught:
        retriever.capture(_SYS, _RUN, CaptureMethod.KDUMP, execution_id=UUID(int=1))

    assert caught.value.details["reason"] == "vmcore_time_unknown"
    assert store.streams == [] and store.puts == []
    assert not core.parent.exists()


def test_capture_streams_raw_core_and_returns_build_id(tmp_path: Path) -> None:
    core = _spooled_core(tmp_path, b"RAWCORE")
    store = _FakeStore()
    out = _kdump_retriever(store, core_path=core).capture(
        _SYS, _RUN, CaptureMethod.KDUMP, execution_id=UUID(int=1)
    )
    assert isinstance(out, CaptureOutput)
    assert out.raw.key == f"{_TENANT}/runs/{_RUN}/vmcore-kdump-00000000-0000-0000-0000-000000000001"
    assert (
        out.redacted.key
        == f"{_TENANT}/runs/{_RUN}/vmcore-kdump-00000000-0000-0000-0000-000000000001-redacted"
    )
    assert out.vmcore_build_id == "deadbeef"
    assert out.raw_size_bytes == len(b"RAWCORE")
    assert out.core_written_at == 123.0
    # raw core went through the streaming put (a path), not a bytes put.
    assert len(store.streams) == 1
    stream_key, stream_name, stream_path, stream_sha = store.streams[0]
    assert stream_name == "vmcore-kdump-00000000-0000-0000-0000-000000000001"
    assert stream_sha == _sha256_b64(b"RAWCORE")
    # only the redacted derivative is a bytes put.
    assert [name for _, name, _, _ in store.puts] == [
        "vmcore-kdump-00000000-0000-0000-0000-000000000001-redacted"
    ]
    redacted_data = next(
        d
        for _, name, _, d in store.puts
        if name == "vmcore-kdump-00000000-0000-0000-0000-000000000001-redacted"
    )
    assert b"hunter2" not in redacted_data and b"[REDACTED]" in redacted_data


def test_capture_fadump_shares_the_overlay_harvest_and_keys_the_core(tmp_path: Path) -> None:
    # "Retrieve is shared" (ADR-0349): FADUMP is not host_dump, so capture() falls through to the
    # same overlay harvest as kdump (the _kdump_retriever fails if the host_dump seam is touched),
    # The persisted key carries both the fadump method and this execution identity.
    core = _spooled_core(tmp_path, b"FADUMPCORE")
    store = _FakeStore()
    out = _kdump_retriever(store, core_path=core).capture(
        _SYS, _RUN, CaptureMethod.FADUMP, execution_id=UUID(int=1)
    )
    assert (
        out.raw.key == f"{_TENANT}/runs/{_RUN}/vmcore-fadump-00000000-0000-0000-0000-000000000001"
    )
    assert (
        out.redacted.key
        == f"{_TENANT}/runs/{_RUN}/vmcore-fadump-00000000-0000-0000-0000-000000000001-redacted"
    )
    assert [name for _, name, _, _ in store.streams] == [
        "vmcore-fadump-00000000-0000-0000-0000-000000000001"
    ]


def test_capture_removes_the_spool_dir_on_success(tmp_path: Path) -> None:
    core = _spooled_core(tmp_path, b"RAWCORE")
    _kdump_retriever(_FakeStore(), core_path=core).capture(
        _SYS, _RUN, CaptureMethod.KDUMP, execution_id=UUID(int=1)
    )
    assert not core.exists()
    assert not core.parent.exists()


def test_capture_removes_the_spool_dir_on_store_failure(tmp_path: Path) -> None:
    core = _spooled_core(tmp_path, b"RAWCORE")
    retr = _kdump_retriever(
        _FakeStore(fail_on="vmcore-kdump-00000000-0000-0000-0000-000000000001"), core_path=core
    )
    with pytest.raises(CategorizedError) as exc:
        retr.capture(_SYS, _RUN, CaptureMethod.KDUMP, execution_id=UUID(int=1))
    assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert not core.exists()
    assert not core.parent.exists()


def test_capture_no_core_is_readiness_failure() -> None:
    with pytest.raises(CategorizedError) as exc:
        _kdump_retriever(_FakeStore(), core_path=None).capture(
            _SYS, _RUN, CaptureMethod.KDUMP, execution_id=UUID(int=1)
        )
    assert exc.value.category is ErrorCategory.READINESS_FAILURE


def test_capture_store_failure_is_infrastructure_failure(tmp_path: Path) -> None:
    core = _spooled_core(tmp_path, b"X")
    with pytest.raises(CategorizedError) as exc:
        _kdump_retriever(
            _FakeStore(fail_on="vmcore-kdump-00000000-0000-0000-0000-000000000001"), core_path=core
        ).capture(_SYS, _RUN, CaptureMethod.KDUMP, execution_id=UUID(int=1))
    assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE


def test_libguestfs_reader_close_failure_preserves_open_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Guest:
        launch_error = RuntimeError("launch failed")

        def add_drive_opts(self, _filename: str, *, readonly: bool) -> None:
            assert readonly is True

        def launch(self) -> None:
            raise self.launch_error

        def close(self) -> None:
            raise RuntimeError("close failed")

    guest = _Guest()
    monkeypatch.setitem(
        sys.modules,
        "guestfs",
        SimpleNamespace(GuestFS=lambda **_kwargs: guest),
    )

    with pytest.raises(CategorizedError) as exc:
        _LibguestfsCoreReader("overlay.qcow2")

    assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert exc.value.details == {"overlay": "overlay.qcow2", "error": "RuntimeError"}
    assert exc.value.__cause__ is guest.launch_error


def test_libguestfs_reader_mount_failure_closes_handle_and_is_typed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Guest:
        mount_error = RuntimeError("mount failed")
        closed = False

        def add_drive_opts(self, _filename: str, *, readonly: bool) -> None:
            assert readonly is True

        def launch(self) -> None:
            pass

        def inspect_os(self) -> list[str]:
            return ["/dev/root"]

        def inspect_get_mountpoints(self, _root: str) -> dict[str, str]:
            return {"/": "/dev/root"}

        def mount_ro(self, _root: str, _mountpoint: str) -> None:
            raise self.mount_error

        def close(self) -> None:
            self.closed = True

    guest = _Guest()
    monkeypatch.setitem(sys.modules, "guestfs", SimpleNamespace(GuestFS=lambda **_kwargs: guest))

    with pytest.raises(CategorizedError) as exc:
        _LibguestfsCoreReader("overlay.qcow2")

    assert guest.closed is True
    assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert exc.value.details == {"overlay": "overlay.qcow2", "error": "RuntimeError"}
    assert exc.value.__cause__ is guest.mount_error


def test_capture_verifies_stored_checksum(tmp_path: Path) -> None:
    core = _spooled_core(tmp_path, b"RAWCORE")

    @dataclass
    class _CorruptingStore(_FakeStore):
        def head(self, key: str) -> HeadResult | None:
            base = super().head(key)
            if base is None:
                return None
            return HeadResult(
                size_bytes=base.size_bytes,
                checksum_sha256="mismatch",
                etag=base.etag,
                sensitivity=base.sensitivity,
                last_modified=STORE_MTIME,
                version_id="test-version",
            )

    with pytest.raises(CategorizedError) as exc:
        _kdump_retriever(_CorruptingStore(), core_path=core).capture(
            _SYS, _RUN, CaptureMethod.KDUMP, execution_id=UUID(int=1)
        )
    assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert not core.exists()


def _crash_retriever(*, observed_build_id: str, crash: CrashResult) -> LocalLibvirtRetrieve:
    return LocalLibvirtRetrieve(
        tenant=_TENANT,
        store_factory=_FakeStore,
        wait_for_vmcore=lambda s: HarvestOutcome(core=None, incomplete_found=False),
        read_vmcore_build_id=lambda data: observed_build_id,
        read_vmcore_build_id_from_file=lambda path: observed_build_id,
        extract_redacted_from_file=lambda path: b"",
        host_dump_capture=lambda *_: None,
        secret_registry=SecretRegistry(),
        fetch_object=lambda ref: b"BYTES",
        fetch_versioned_object=lambda ref, version: b"BYTES",
        run_crash=lambda vmlinux, vmcore, script: crash,
    )


def test_run_returns_redacted_crash_output() -> None:
    crash = CrashResult(exit_status=0, stdout=b"$ log\npassword=hunter2\nok", stderr=b"")
    out = _crash_retriever(observed_build_id="deadbeef", crash=crash).run_crash_postmortem(
        vmcore_ref="k/systems/s/vmcore",
        vmcore_version_id="core-v1",
        debuginfo_ref="k/runs/r/vmlinux",
        expected_build_id="deadbeef",
        commands=["log"],
    )
    assert isinstance(out, CrashOutput)
    assert "hunter2" not in out.transcript and "[REDACTED]" in out.transcript


def test_run_build_id_mismatch_is_configuration_error() -> None:
    crash = CrashResult(exit_status=0, stdout=b"", stderr=b"")
    with pytest.raises(CategorizedError) as exc:
        _crash_retriever(observed_build_id="aaaa", crash=crash).run_crash_postmortem(
            vmcore_ref="v",
            vmcore_version_id="core-v1",
            debuginfo_ref="d",
            expected_build_id="bbbb",
            commands=["log"],
        )
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR


def test_run_rejects_bad_command_before_fetching_or_running_crash() -> None:
    fetched: list[str] = []

    retriever = LocalLibvirtRetrieve(
        tenant=_TENANT,
        store_factory=_FakeStore,
        wait_for_vmcore=lambda s: HarvestOutcome(core=None, incomplete_found=False),
        read_vmcore_build_id=lambda data: "deadbeef",
        read_vmcore_build_id_from_file=lambda path: "deadbeef",
        extract_redacted_from_file=lambda path: b"",
        host_dump_capture=lambda *_: None,
        secret_registry=SecretRegistry(),
        fetch_object=lambda ref: fetched.append(ref) or b"BYTES",
        fetch_versioned_object=lambda ref, version: fetched.append(ref) or b"BYTES",
        run_crash=lambda vmlinux, vmcore, script: pytest.fail("crash seam should not run"),
    )

    with pytest.raises(CategorizedError) as exc:
        retriever.run_crash_postmortem(
            vmcore_ref="v",
            vmcore_version_id="core-v1",
            debuginfo_ref="d",
            expected_build_id="deadbeef",
            commands=["bt | sh"],
        )

    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["reason"] == "disallowed metacharacter '|'"
    assert fetched == []


def _host_dump_retriever(
    store: _FakeStore, *, core_path: Path | None, build_id: str = "hostbid"
) -> LocalLibvirtRetrieve:
    """A retriever whose host_dump seam yields a spooled ``Path`` (file-streamed, #657)."""
    return LocalLibvirtRetrieve(
        tenant=_TENANT,
        store_factory=lambda: store,
        wait_for_vmcore=lambda _sid: pytest.fail("kdump seam used for host_dump"),
        read_vmcore_build_id=lambda _b: pytest.fail("bytes build-id seam used on host_dump path"),
        read_vmcore_build_id_from_file=lambda _p: build_id,
        extract_redacted_from_file=lambda _p: b"dmesg: password=[REDACTED]",
        host_dump_capture=lambda *_: core_path,
        secret_registry=SecretRegistry(),
    )


def test_capture_host_dump_streams_raw_core_and_returns_build_id(tmp_path: Path) -> None:
    core = _spooled_core(tmp_path, b"\x7fELFcore")
    store = _FakeStore()
    retriever, asked = _host_dump_retriever(store, core_path=core), []

    def host_dump(*ids: UUID) -> Path:
        asked.append(ids)
        return core

    retriever._host_dump_capture = host_dump
    out = retriever.capture(_SYS, _RUN, CaptureMethod.HOST_DUMP, execution_id=UUID(int=1))
    assert asked == [(_SYS, UUID(int=1))], "the cleanup finds the dump by the execution ID"
    assert isinstance(out, CaptureOutput)
    assert (
        out.raw.key
        == f"{_TENANT}/runs/{_RUN}/vmcore-host_dump-00000000-0000-0000-0000-000000000001"
    )
    assert (
        out.redacted.key
        == f"{_TENANT}/runs/{_RUN}/vmcore-host_dump-00000000-0000-0000-0000-000000000001-redacted"
    )
    assert out.vmcore_build_id == "hostbid"
    assert out.raw_size_bytes == len(b"\x7fELFcore")
    assert out.core_written_at is None, "a host dump is made by this call"
    # the raw core is streamed (a path), not held as bytes.
    assert len(store.streams) == 1
    stream_key, stream_name, stream_path, stream_sha = store.streams[0]
    assert stream_name == "vmcore-host_dump-00000000-0000-0000-0000-000000000001"
    assert stream_sha == _sha256_b64(b"\x7fELFcore")
    assert [name for _, name, _, _ in store.puts] == [
        "vmcore-host_dump-00000000-0000-0000-0000-000000000001-redacted"
    ]
    redacted_data = next(
        d
        for _, name, _, d in store.puts
        if name == "vmcore-host_dump-00000000-0000-0000-0000-000000000001-redacted"
    )
    assert b"[REDACTED]" in redacted_data


def test_capture_host_dump_removes_the_spool_dir_on_success(tmp_path: Path) -> None:
    core = _spooled_core(tmp_path, b"\x7fELFcore")
    _host_dump_retriever(_FakeStore(), core_path=core).capture(
        _SYS, _RUN, CaptureMethod.HOST_DUMP, execution_id=UUID(int=1)
    )
    assert not core.exists()
    assert not core.parent.exists()


def test_capture_host_dump_removes_the_spool_dir_on_store_failure(tmp_path: Path) -> None:
    core = _spooled_core(tmp_path, b"\x7fELFcore")
    retr = _host_dump_retriever(
        _FakeStore(fail_on="vmcore-host_dump-00000000-0000-0000-0000-000000000001"), core_path=core
    )
    with pytest.raises(CategorizedError) as exc:
        retr.capture(_SYS, _RUN, CaptureMethod.HOST_DUMP, execution_id=UUID(int=1))
    assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert not core.exists()
    assert not core.parent.exists()


def test_capture_host_dump_no_core_is_readiness_failure() -> None:
    with pytest.raises(CategorizedError) as exc:
        _host_dump_retriever(_FakeStore(), core_path=None).capture(
            _SYS, _RUN, CaptureMethod.HOST_DUMP, execution_id=UUID(int=1)
        )
    assert exc.value.category is ErrorCategory.READINESS_FAILURE


def _retriever_with_build_id_seam(
    store: _FakeStore, *, core_path: Path, build_id_seam: Callable[[Path], str]
) -> LocalLibvirtRetrieve:
    """A host_dump retriever whose build-id seam (the first spooled-core read) the caller sets."""
    return LocalLibvirtRetrieve(
        tenant=_TENANT,
        store_factory=lambda: store,
        wait_for_vmcore=lambda _sid: pytest.fail("kdump seam used for host_dump"),
        read_vmcore_build_id=lambda _b: pytest.fail("bytes build-id seam used on host_dump path"),
        read_vmcore_build_id_from_file=build_id_seam,
        extract_redacted_from_file=lambda _p: pytest.fail("dmesg read after a build-id failure"),
        host_dump_capture=lambda *_: core_path,
        secret_registry=SecretRegistry(),
    )


def test_capture_host_dump_unreadable_core_is_configuration_error(tmp_path: Path) -> None:
    """A root-owned host_dump core (qemu:///system writes it as root) is a host config problem,
    not an uncategorized infrastructure failure (ADR-0223). The build-id read fails first."""

    def deny(_p: Path) -> str:
        raise PermissionError(13, "Permission denied")

    core = _spooled_core(tmp_path, b"\x7fELFcore")
    retr = _retriever_with_build_id_seam(_FakeStore(), core_path=core, build_id_seam=deny)
    with pytest.raises(CategorizedError) as exc:
        retr.capture(_SYS, _RUN, CaptureMethod.HOST_DUMP, execution_id=UUID(int=1))
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert exc.value.details["operation"] == "read_spooled_core"
    assert exc.value.details["remediation"] == WORKER_READABILITY_REMEDIATION
    # the spool is still cleaned up despite the failure.
    assert not core.exists()
    assert not core.parent.exists()


def test_capture_host_dump_missing_dependency_is_not_remapped(tmp_path: Path) -> None:
    """A drgn-absent MISSING_DEPENDENCY (a CategorizedError, not a PermissionError) must surface
    unchanged — the PermissionError remap must not swallow it."""

    def no_drgn(_p: Path) -> str:
        raise CategorizedError(
            "drgn is not installed on this worker host",
            category=ErrorCategory.MISSING_DEPENDENCY,
        )

    core = _spooled_core(tmp_path, b"\x7fELFcore")
    retr = _retriever_with_build_id_seam(_FakeStore(), core_path=core, build_id_seam=no_drgn)
    with pytest.raises(CategorizedError) as exc:
        retr.capture(_SYS, _RUN, CaptureMethod.HOST_DUMP, execution_id=UUID(int=1))
    assert exc.value.category is ErrorCategory.MISSING_DEPENDENCY
    assert not core.parent.exists()


def test_capture_host_dump_verifies_stored_checksum(tmp_path: Path) -> None:
    core = _spooled_core(tmp_path, b"\x7fELFcore")

    @dataclass
    class _CorruptingStore(_FakeStore):
        def head(self, key: str) -> HeadResult | None:
            base = super().head(key)
            if base is None:
                return None
            return HeadResult(
                size_bytes=base.size_bytes,
                checksum_sha256="mismatch",
                etag=base.etag,
                sensitivity=base.sensitivity,
                last_modified=STORE_MTIME,
                version_id="test-version",
            )

    with pytest.raises(CategorizedError) as exc:
        _host_dump_retriever(_CorruptingStore(), core_path=core).capture(
            _SYS, _RUN, CaptureMethod.HOST_DUMP, execution_id=UUID(int=1)
        )
    assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert not core.exists()


def test_fadump_capture_unit_writes_only_paths_the_harvest_globs_match() -> None:
    # The in-guest fadump capture unit and this harvest are two halves of one contract, held
    # together by nothing but these globs: the unit picks the /var/crash layout, the reader
    # decides what it can see. A flat /var/crash/vmcore is at depth 1 and matches neither glob,
    # so a correctly captured core would be invisible and the run would report readiness_failure
    # with a valid compressed dump sitting on the overlay (#2381).
    exec_start = next(
        line
        for line in fadump_capture_unit_source().read_text().splitlines()
        if line.startswith("ExecStart=")
    )
    # %b is the systemd boot-ID specifier, expanded before exec; stand in a plausible value so
    # the assertion tests the path *shape* rather than the literal specifier. Shell
    # metacharacters end a token, so a path is everything up to one of them.
    targets = set(re.findall(r"/var/crash/[^\s'\";&|]+", exec_start.replace("%b", "0" * 32)))
    # The mkdir target is the per-capture directory itself, which matches neither glob by design.
    files = {target for target in targets if target.count("/") > 3}
    assert files, f"the capture unit writes no file under /var/crash: {exec_start}"
    for target in files:
        assert fnmatch(target, _VAR_CRASH_GLOB) or fnmatch(target, _VAR_CRASH_INCOMPLETE_GLOB), (
            f"{target} matches neither {_VAR_CRASH_GLOB} nor {_VAR_CRASH_INCOMPLETE_GLOB}, so "
            "the offline harvest would never list the core the unit just wrote"
        )
    # The reader tells a truncated dump from a finished one only because kdump stages under
    # -incomplete and renames on success (ADR-0251); a unit writing the final name directly
    # would present a makedumpfile killed mid-write as a complete core.
    assert any(fnmatch(t, _VAR_CRASH_INCOMPLETE_GLOB) for t in files), (
        "the capture unit must stage to vmcore-incomplete, not write the final name directly"
    )
    assert any(fnmatch(t, _VAR_CRASH_GLOB) for t in files), (
        "the capture unit must rename to the final vmcore name on success"
    )


def test_harvest_mounts_every_guest_filesystem_not_only_the_root() -> None:
    # #2381, proved live on emulated POWER10: a real fadump capture wrote
    # /var/crash/<boot-id>/vmcore into a Fedora Cloud image, and the harvest listed NOTHING —
    # those images put /var on its own btrfs subvolume, so a root-only mount leaves /var/crash
    # empty. The unit and the globs agreeing is not enough if /var is never mounted.
    mounted: list[tuple[str, str]] = []

    class _FakeGuest:
        def inspect_get_mountpoints(self, root: str) -> dict[str, str]:
            assert root == "btrfsvol:/dev/sda3/root"
            return {
                "/": "btrfsvol:/dev/sda3/root",
                "/boot": "/dev/sda2",
                "/home": "btrfsvol:/dev/sda3/home",
                "/var": "btrfsvol:/dev/sda3/var",
            }

        def mount_ro(self, device: str, mountpoint: str) -> None:
            mounted.append((mountpoint, device))

    _mount_guest_filesystems(cast("Any", _FakeGuest()), "btrfsvol:/dev/sda3/root")

    assert ("/var", "btrfsvol:/dev/sda3/var") in mounted, (
        "/var was never mounted, so /var/crash is empty and every captured core is invisible"
    )
    # A parent must be mounted before its child, or the child is shadowed by the later mount.
    assert mounted == sorted(mounted), f"mountpoints were not mounted parent-first: {mounted}"


def test_harvest_survives_one_unmountable_filesystem() -> None:
    # A core sitting on a healthy /var must still be found when an unrelated filesystem is
    # unreadable, so a single bad mount is logged rather than fatal.
    mounted: list[str] = []

    class _FakeGuest:
        def inspect_get_mountpoints(self, root: str) -> dict[str, str]:
            return {"/": "/dev/sda3", "/home": "/dev/sda4", "/var": "/dev/sda5"}

        def mount_ro(self, device: str, mountpoint: str) -> None:
            if mountpoint == "/home":
                raise RuntimeError("mount_ro: unsupported filesystem")
            mounted.append(mountpoint)

    _mount_guest_filesystems(cast("Any", _FakeGuest()), "/dev/sda3")

    assert mounted == ["/", "/var"]


def test_local_retrieve_from_env_wires_real_crash_runner() -> None:
    # Production assembly must wire the real crash(8) runner, not the removed stub, so
    # postmortem.crash/triage actually run over a captured core on the deployed worker.
    from kdive.providers.shared.debug_common.crash_postmortem import _real_run_crash

    retriever = LocalLibvirtRetrieve.from_env(secret_registry=SecretRegistry())
    assert retriever._run_crash is _real_run_crash


@dataclass
class _CrashMountGuest:
    mountpoints: dict[str, str]
    failed_mount: str | None = None
    fault: BaseException = field(default_factory=lambda: OSError("mount unavailable"))
    files: dict[str, bytes] = field(default_factory=lambda: {"/var/crash/boot/vmcore": b"CORE"})
    mounted: list[tuple[str, str]] = field(default_factory=list)
    downloads: list[str] = field(default_factory=list)
    listed: bool = False
    closes: int = 0

    def add_drive_opts(self, filename: str, *, readonly: bool) -> None:
        assert filename == "overlay.qcow2"
        assert readonly is True

    def launch(self) -> None:
        pass

    def inspect_os(self) -> list[str]:
        return ["/dev/root"]

    def inspect_get_mountpoints(self, root: str) -> dict[str, str]:
        assert root == "/dev/root"
        return self.mountpoints

    def mount_ro(self, device: str, mountpoint: str) -> None:
        self.mounted.append((mountpoint, device))
        if mountpoint == self.failed_mount:
            raise self.fault

    def glob_expand(self, pattern: str) -> list[str]:
        self.listed = True
        return [path for path in self.files if fnmatch(path, pattern)]

    def statns(self, path: str) -> dict[str, int]:
        return {"st_mtime_sec": 1, "st_size": len(self.files[path])}

    def download(self, path: str, dest: str) -> None:
        self.downloads.append(path)
        Path(dest).write_bytes(self.files[path])

    def close(self) -> None:
        self.closes += 1


@pytest.mark.parametrize(
    "mountpoint",
    ["/", "/var", "/var/", "/var/crash", "/var/crash/", "/var/crash/boot", "/var/crash/boot/"],
)
@pytest.mark.parametrize("fault_type", [OSError, RuntimeError])
def test_required_crash_mount_failure_is_not_dump_absence(
    mountpoint: str, fault_type: type[Exception], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guest = _CrashMountGuest(
        {"/": "/dev/root", mountpoint: "/dev/crash"},
        mountpoint,
        fault_type("required mount unavailable"),
    )
    monkeypatch.setitem(sys.modules, "guestfs", SimpleNamespace(GuestFS=lambda **_kwargs: guest))
    dest = tmp_path / "vmcore"
    with (
        pytest.raises(CategorizedError) as caught,
        closing(_LibguestfsCoreReader("overlay.qcow2")) as reader,
    ):
        harvest_vmcore(reader, "overlay.qcow2", dest=dest, max_bytes=1024)
    assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert caught.value.__cause__ is guest.fault
    assert caught.value.details == {"overlay": "overlay.qcow2", "error": fault_type.__name__}
    assert guest.closes == 1
    assert not guest.listed
    assert guest.downloads == []
    assert not dest.exists()


@pytest.mark.parametrize(
    "mountpoint",
    ["/home", "/var/log", "/var/crash-old", "/var/crash-old/boot", "/var/crash/boot/aux"],
)
def test_unrelated_mount_fault_still_allows_actual_core_harvest(
    mountpoint: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guest = _CrashMountGuest(
        {
            mountpoint: "/dev/other",
            "/var/crash/boot": "/dev/capture",
            "/var": "/dev/var",
            "/": "/dev/root",
        },
        mountpoint,
    )
    monkeypatch.setitem(sys.modules, "guestfs", SimpleNamespace(GuestFS=lambda **_kwargs: guest))
    dest = tmp_path / "vmcore"
    with closing(_LibguestfsCoreReader("overlay.qcow2")) as reader:
        outcome = harvest_vmcore(reader, "overlay.qcow2", dest=dest, max_bytes=1024)
    assert outcome == HarvestOutcome(core=dest, incomplete_found=False, core_written_at=1)
    assert dest.read_bytes() == b"CORE"
    assert guest.closes == 1
    assert guest.mounted == sorted(guest.mountpoints.items())
    assert guest.downloads == ["/var/crash/boot/vmcore"]


@pytest.mark.parametrize("include_root", [True, False])
@pytest.mark.parametrize("capture", ["vmcore", "vmcore-incomplete", None])
def test_healthy_crash_mount_observation_and_root_fallback(
    include_root: bool, capture: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mounts = {"/var/crash/boot": "/dev/capture", "/var": "/dev/var", "/var/crash": "/dev/crash"}
    if include_root:
        mounts["/"] = "/dev/root"
    files = {} if capture is None else {f"/var/crash/boot/{capture}": b"CORE"}
    guest = _CrashMountGuest(mounts, files=files)
    monkeypatch.setitem(sys.modules, "guestfs", SimpleNamespace(GuestFS=lambda **_kwargs: guest))
    dest = tmp_path / "vmcore"
    with closing(_LibguestfsCoreReader("overlay.qcow2")) as reader:
        outcome = harvest_vmcore(reader, "overlay.qcow2", dest=dest, max_bytes=1024)
    assert outcome == HarvestOutcome(
        dest if capture == "vmcore" else None,
        capture == "vmcore-incomplete",
        1 if capture == "vmcore" else None,
    )
    assert guest.closes == 1
    assert guest.mounted == [
        ("/", "/dev/root"),
        ("/var", "/dev/var"),
        ("/var/crash", "/dev/crash"),
        ("/var/crash/boot", "/dev/capture"),
    ]
    assert dest.exists() is (capture == "vmcore")
