"""Fault-inject Retrieve and crash-postmortem planes."""

from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from kdive.artifacts.storage import ConditionalArtifactWriteRequest, StoredArtifact
from kdive.artifacts.vmcore_retention import (
    capture_metadata,
    require_capture_write,
    vmcore_keys,
)
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.fault_inject._common import (
    SYNTHETIC_BUILD_ID,
    TENANT,
    StorePort,
    read_fake_core,
)
from kdive.providers.ports.retrieve import (
    CaptureOutput,
    CrashOutput,
)
from kdive.security.artifacts.crash_commands import validate_crash_commands

_RETENTION_CLASS = "vmcore"


class FaultInjectRetrieve:
    """Retriever + CrashPostmortem ports: store a synthetic vmcore, symbolize synthetically."""

    def __init__(self, *, store_factory: Callable[[], StorePort]) -> None:
        self._store_factory = store_factory
        self._store: StorePort | None = None

    _SYNTHETIC_DATA = b"fault-inject-vmcore"

    def capture(
        self, system_id: UUID, run_id: UUID, method: CaptureMethod, *, execution_id: UUID
    ) -> CaptureOutput:
        raw_key, redacted_key = vmcore_keys(TENANT, run_id, method, execution_id)
        raw = self._put(raw_key, execution_id, Sensitivity.SENSITIVE)
        redacted = self._put(redacted_key, execution_id, Sensitivity.REDACTED)
        return CaptureOutput(
            raw=raw,
            redacted=redacted,
            vmcore_build_id=SYNTHETIC_BUILD_ID,
            raw_size_bytes=len(self._SYNTHETIC_DATA),
        )

    def run_crash_postmortem(
        self,
        *,
        vmcore_ref: str,
        vmcore_version_id: str,
        debuginfo_ref: str,
        debuginfo_version_id: str | None = None,
        expected_build_id: str,
        commands: list[str],
    ) -> CrashOutput:
        rejected = validate_crash_commands(commands)
        if rejected is not None:
            raise CategorizedError(
                "crash command batch rejected",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"reason": rejected},
            )
        read_fake_core(self._open_store(), vmcore_ref, vmcore_version_id)
        results: dict[str, object] = {command: "synthetic" for command in commands}
        return CrashOutput(results=results, transcript="fault-inject postmortem", truncated=False)

    def _open_store(self) -> StorePort:
        if self._store is None:
            self._store = self._store_factory()
        return self._store

    def _put(self, key: str, execution_id: UUID, sens: Sensitivity) -> StoredArtifact:
        return require_capture_write(
            self._open_store().create_if_absent(
                ConditionalArtifactWriteRequest(
                    key=key,
                    data=self._SYNTHETIC_DATA,
                    metadata=capture_metadata(execution_id),
                    sensitivity=sens,
                    retention_class=_RETENTION_CLASS,
                )
            )
        )
