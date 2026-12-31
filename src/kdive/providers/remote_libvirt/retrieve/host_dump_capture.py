"""Remote-libvirt host-side vmcore capture workflow.

Error propagation follows ADR-0848 and ADR-0850.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import logging
import os
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO
from uuid import UUID

import libvirt
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring as _safe_fromstring

from kdive.artifacts.storage import ConditionalArtifactWriteRequest, StoredArtifact
from kdive.artifacts.vmcore_retention import capture_metadata, require_capture_write, vmcore_keys
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.ports.retrieve import CaptureOutput
from kdive.providers.remote_libvirt.config import RemoteLibvirtConfig
from kdive.providers.remote_libvirt.retrieve.common import (
    RETENTION,
    TENANT,
    CoreBuildIdFromFile,
    CoreDmesgFromFile,
    OpenRetrieveConnection,
    StorePort,
    connection,
    lookup,
    persist_redacted,
)
from kdive.providers.shared.debug_common.core_file import DMESG_UNAVAILABLE
from kdive.providers.shared.runtime_paths import domain_name_for
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.security.secrets.secrets import SecretBackend

_log = logging.getLogger(__name__)

DIR_POOL_TYPES = frozenset({"dir", "fs", "netfs"})
SPOOL_CHUNK_BYTES = 8 * 1024 * 1024


def host_dump_volume_name(system_id: UUID) -> str:
    """The deterministic per-System dump-volume filename inside the storage pool."""
    return f"kdive-host-dump-{system_id}.kdump"


@dataclass(frozen=True, slots=True)
class HostDumpOptions:
    core_build_id_from_file: CoreBuildIdFromFile
    core_dmesg_from_file: CoreDmesgFromFile
    dump_format: int
    max_core_bytes: int


@dataclass(slots=True)
class _SpoolSink:
    handle: BinaryIO
    system_id: UUID
    max_bytes: int
    written: int = 0

    def write_chunk(self, data: bytes) -> None:
        self.written += len(data)
        if self.written > self.max_bytes:
            raise CategorizedError(
                "host_dump stream exceeded the 5 GiB ceiling mid-download",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"system_id": str(self.system_id), "streamed_bytes": self.written},
            )
        self.handle.write(data)

    def recv_all_callback(self, _stream: Any, data: bytes, _opaque: Any) -> None:
        self.write_chunk(data)


class HostDumpCapturer:
    """Public host_dump workflow entrypoint."""

    def __init__(
        self,
        *,
        secret_registry: SecretRegistry,
        config_factory: Callable[[], RemoteLibvirtConfig],
        open_connection: OpenRetrieveConnection,
        store_factory: Callable[[], StorePort],
        secret_backend_factory: Callable[[], SecretBackend],
        pki_base_dir: Path | None,
        options: HostDumpOptions,
    ) -> None:
        self._secret_registry = secret_registry
        self._config_factory = config_factory
        self._open_connection = open_connection
        self._store_factory = store_factory
        self._secret_backend_factory = secret_backend_factory
        self._pki_base_dir = pki_base_dir
        self._options = options
        self._spooler = _HostDumpSpooler(
            config_factory=config_factory,
            open_connection=open_connection,
            secret_backend_factory=secret_backend_factory,
            pki_base_dir=pki_base_dir,
            options=options,
        )
        self._persister = _HostDumpPersister(
            secret_registry=secret_registry,
            store_factory=store_factory,
            options=options,
        )

    def capture(self, system_id: UUID, run_id: UUID, *, execution_id: UUID) -> CaptureOutput:
        """Host-side core-dump -> storage-pool volume -> stream download -> upload.

        ``system_id`` locates the live domain/dump volume; ``run_id`` owns the stored core
        (``owner_kind='runs'``, ADR-0244).
        """
        with self._spooler.capture_to_spool(system_id) as spool:
            return self._persister.capture_output(
                system_id, run_id, spool, execution_id=execution_id
            )


class _HostDumpSpooler:
    """Libvirt dump/download stage that yields a bounded private spool file."""

    def __init__(
        self,
        *,
        config_factory: Callable[[], RemoteLibvirtConfig],
        open_connection: OpenRetrieveConnection,
        secret_backend_factory: Callable[[], SecretBackend],
        pki_base_dir: Path | None,
        options: HostDumpOptions,
    ) -> None:
        self._config_factory = config_factory
        self._open_connection = open_connection
        self._secret_backend_factory = secret_backend_factory
        self._pki_base_dir = pki_base_dir
        self._options = options

    @contextlib.contextmanager
    def capture_to_spool(self, system_id: UUID) -> Generator[Path]:
        config = self._config_factory()
        with connection(
            config, self._secret_backend_factory, self._open_connection, self._pki_base_dir
        ) as conn:
            domain = lookup(conn, domain_name_for(system_id))
            pool = self._lookup_pool(conn, config.storage_pool)
            pool_dir = self._preflight_pool_dir(pool, config.storage_pool)
            vol_name = host_dump_volume_name(system_id)
            self._delete_stale_volume(pool, vol_name)
            self._core_dump(domain, str(pool_dir / vol_name), system_id)
            with self._downloaded_spool(conn, pool, vol_name, system_id) as spool:
                yield spool

    @contextlib.contextmanager
    def _downloaded_spool(
        self, conn: Any, pool: Any, vol_name: str, system_id: UUID
    ) -> Generator[Path]:
        try:
            pool.refresh(0)
        except libvirt.libvirtError as exc:
            raise CategorizedError(
                "host_dump storage-pool refresh failed",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={
                    "operation": "refreshing host_dump storage pool",
                    "system_id": str(system_id),
                    "volume": vol_name,
                },
            ) from exc
        volume = self._resolve_volume(pool, vol_name, system_id)
        spool: Path | None = None
        try:
            self._enforce_ceiling(volume, vol_name, system_id)
            try:
                spool = Path(tempfile.mkdtemp(prefix="kdive-host-dump-")) / vol_name
            except OSError as exc:
                raise CategorizedError(
                    "host_dump spool creation failed",
                    category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                    details={
                        "operation": "creating host_dump spool",
                        "system_id": str(system_id),
                        "volume": vol_name,
                    },
                ) from exc
            self._download_to_file(conn, volume, spool, system_id)
            yield spool
        finally:
            if spool is not None:
                try:
                    spool.unlink(missing_ok=True)
                except OSError:
                    _log.warning(
                        "host_dump spool unlink failed for system %s at %s", system_id, spool
                    )
                try:
                    spool.parent.rmdir()
                except OSError:
                    _log.warning(
                        "host_dump spool directory removal failed for system %s at %s",
                        system_id,
                        spool.parent,
                    )
            try:
                volume.delete(0)
            except libvirt.libvirtError:
                _log.warning(
                    "host_dump volume deletion failed for system %s volume %s", system_id, vol_name
                )

    @staticmethod
    def _lookup_pool(conn: Any, pool_name: str) -> Any:
        try:
            return conn.storagePoolLookupByName(pool_name)
        except libvirt.libvirtError as exc:
            raise CategorizedError(
                "remote storage-pool lookup failed for host_dump",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"storage_pool": pool_name},
            ) from exc

    @staticmethod
    def _preflight_pool_dir(pool: Any, pool_name: str) -> Path:
        """Return the pool's target directory, or fail on a non-dir/filesystem pool."""
        try:
            pool_xml = pool.XMLDesc(0)
        except libvirt.libvirtError as exc:
            raise CategorizedError(
                "remote storage-pool XML lookup failed for host_dump",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={
                    "operation": "preflighting host_dump storage pool",
                    "storage_pool": pool_name,
                    "error": type(exc).__name__,
                },
            ) from exc
        pool_type, target = pool_type_and_target_strict(
            pool_xml,
            operation="preflighting host_dump storage pool",
            storage_pool=pool_name,
        )
        if pool_type not in DIR_POOL_TYPES or target is None:
            raise CategorizedError(
                "remote storage_pool is not a filesystem/dir pool; host_dump requires one",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"storage_pool": pool_name, "pool_type": pool_type or "unknown"},
            )
        return Path(target)

    def _delete_stale_volume(self, pool: Any, vol_name: str) -> None:
        """Delete a prior orphaned dump volume of the same deterministic name, if present."""
        try:
            stale = pool.storageVolLookupByName(vol_name)
        except libvirt.libvirtError as exc:
            if exc.get_error_code() == libvirt.VIR_ERR_NO_STORAGE_VOL:
                return
            raise CategorizedError(
                "host_dump stale volume lookup failed",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={
                    "operation": "deleting stale host_dump volume",
                    "volume": vol_name,
                    "error": type(exc).__name__,
                },
            ) from exc
        try:
            stale.delete(0)
        except libvirt.libvirtError as exc:
            raise CategorizedError(
                "host_dump stale volume deletion failed",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={
                    "operation": "deleting stale host_dump volume",
                    "volume": vol_name,
                    "error": type(exc).__name__,
                },
            ) from exc

    def _core_dump(self, domain: Any, path: str, system_id: UUID) -> None:
        flags = libvirt.VIR_DUMP_MEMORY_ONLY
        try:
            domain.coreDumpWithFormat(path, self._options.dump_format, flags)
        except libvirt.libvirtError as exc:
            raise CategorizedError(
                "remote host_dump core-dump failed",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"system_id": str(system_id)},
            ) from exc

    @staticmethod
    def _resolve_volume(pool: Any, vol_name: str, system_id: UUID) -> Any:
        try:
            return pool.storageVolLookupByName(vol_name)
        except libvirt.libvirtError as exc:
            raise CategorizedError(
                "host_dump volume not found after the dump + pool refresh",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"system_id": str(system_id), "volume": vol_name},
            ) from exc

    def _enforce_ceiling(self, volume: Any, vol_name: str, system_id: UUID) -> None:
        """Reject an over-ceiling volume before any download."""
        try:
            capacity = int(volume.info()[1])
        except (libvirt.libvirtError, TypeError, IndexError, ValueError) as exc:
            raise CategorizedError(
                "host_dump volume capacity lookup failed",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={
                    "system_id": str(system_id),
                    "volume": vol_name,
                    "error": type(exc).__name__,
                },
            ) from exc
        if capacity > self._options.max_core_bytes:
            raise CategorizedError(
                "host_dump core exceeds the single-PUT 5 GiB ceiling",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"system_id": str(system_id), "capacity_bytes": capacity},
            )

    def _download_to_file(self, conn: Any, volume: Any, spool: Path, system_id: UUID) -> None:
        """Spool the volume to a 0600 temp file; abort+raise if the stream overruns."""
        stream = None
        try:
            stream = conn.newStream(0)
            fd = os.open(spool, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as handle:
                sink = _SpoolSink(handle, system_id, self._options.max_core_bytes)
                volume.download(stream, 0, 0, 0)
                stream.recvAll(sink.recv_all_callback, None)
            stream.finish()
        except CategorizedError:
            if stream is not None:
                with contextlib.suppress(Exception):
                    stream.abort()
            raise
        except (libvirt.libvirtError, OSError, RuntimeError) as exc:
            if stream is not None:
                with contextlib.suppress(Exception):
                    stream.abort()
            raise CategorizedError(
                "host_dump stream download failed",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"system_id": str(system_id)},
            ) from exc


class _HostDumpPersister:
    """Artifact persistence stage that turns a local spool file into ``CaptureOutput``."""

    def __init__(
        self,
        *,
        secret_registry: SecretRegistry,
        store_factory: Callable[[], StorePort],
        options: HostDumpOptions,
    ) -> None:
        self._secret_registry = secret_registry
        self._store_factory = store_factory
        self._options = options

    def capture_output(
        self, system_id: UUID, run_id: UUID, spool: Path, *, execution_id: UUID
    ) -> CaptureOutput:
        try:
            build_id = self._options.core_build_id_from_file(spool)
        except CategorizedError:
            raise
        except Exception as exc:
            raise CategorizedError(
                "host_dump build-id extraction failed",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={
                    "system_id": str(system_id),
                    "capture_method": CaptureMethod.HOST_DUMP.value,
                },
            ) from exc
        dmesg = self._dmesg_best_effort(spool, system_id)
        try:
            sha256_b64 = file_sha256_b64(spool)
        except OSError as exc:
            raise CategorizedError(
                "host_dump core digest read failed",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={
                    "system_id": str(system_id),
                    "path": str(spool),
                    "error": type(exc).__name__,
                },
            ) from exc
        try:
            raw_size_bytes = spool.stat().st_size
        except OSError as exc:
            raise CategorizedError(
                "host_dump spool size lookup failed",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={
                    "operation": "reading host_dump spool size",
                    "system_id": str(system_id),
                    "path": str(spool),
                },
            ) from exc
        raw = self._stream_put(run_id, spool, sha256_b64, execution_id=execution_id)
        self._verify_stored(raw.key, sha256_b64, system_id)
        redacted = persist_redacted(
            self._store_factory,
            self._secret_registry,
            run_id,
            CaptureMethod.HOST_DUMP,
            dmesg,
            execution_id=execution_id,
        )
        return CaptureOutput(
            raw=raw,
            redacted=redacted,
            vmcore_build_id=build_id,
            raw_size_bytes=raw_size_bytes,
            core_written_at=None,
        )

    def _dmesg_best_effort(self, spool: Path, system_id: UUID) -> bytes:
        try:
            return self._options.core_dmesg_from_file(spool)
        except CategorizedError as exc:
            if exc.category is ErrorCategory.MISSING_DEPENDENCY:
                raise
            _log.warning(
                "host_dump dmesg extraction failed for system %s; persisting a placeholder "
                "(core + build-id captured): %s",
                system_id,
                exc,
            )
            return DMESG_UNAVAILABLE
        except Exception:
            _log.warning(
                "host_dump dmesg extraction failed for system %s; persisting a placeholder "
                "(core + build-id captured)",
                system_id,
                exc_info=True,
            )
            return DMESG_UNAVAILABLE

    def _stream_put(
        self, run_id: UUID, spool: Path, sha256_b64: str, *, execution_id: UUID
    ) -> StoredArtifact:
        key, _ = vmcore_keys(TENANT, run_id, CaptureMethod.HOST_DUMP, execution_id)
        return require_capture_write(
            self._store_factory().create_if_absent(
                ConditionalArtifactWriteRequest(
                    key=key,
                    data=spool,
                    metadata=capture_metadata(execution_id),
                    sha256_b64=sha256_b64,
                    sensitivity=Sensitivity.SENSITIVE,
                    retention_class=RETENTION,
                )
            )
        )

    def _verify_stored(self, raw_key: str, sha256_b64: str, system_id: UUID) -> None:
        head = self._store_factory().head(raw_key)
        if head is None:
            raise CategorizedError(
                "stored host_dump core is absent after a success-reporting put",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"system_id": str(system_id), "key": raw_key},
            )
        if head.checksum_sha256 is not None and head.checksum_sha256 != sha256_b64:
            raise CategorizedError(
                "stored host_dump core checksum does not match the streamed core",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"system_id": str(system_id), "key": raw_key},
            )


def pool_type_and_target_strict(
    pool_xml: str, *, operation: str, storage_pool: str
) -> tuple[str | None, str | None]:
    """Return storage-pool type and target; malformed XML is an infrastructure fault."""
    try:
        root: ET.Element = _safe_fromstring(pool_xml)
    except (ET.ParseError, DefusedXmlException) as exc:
        raise CategorizedError(
            "malformed remote-libvirt storage-pool XML",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"operation": operation, "storage_pool": storage_pool},
        ) from exc
    target = root.findtext("./target/path")
    return root.get("type"), target


def file_sha256_b64(path: Path) -> str:
    """Stream a file through sha256 and return the base64 digest S3 signs."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(SPOOL_CHUNK_BYTES), b""):
            digest.update(chunk)
    return base64.b64encode(digest.digest()).decode("ascii")
