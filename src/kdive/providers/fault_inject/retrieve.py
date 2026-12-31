"""Fault-inject Retrieve and crash-postmortem planes."""

from __future__ import annotations

import time
from collections.abc import Callable
from uuid import UUID

from kdive.artifacts.vmcore_retention import vmcore_keys
from kdive.domain.capture import CaptureMethod
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.fault_inject._common import (
    SYNTHETIC_BUILD_ID,
    TENANT,
    StorePort,
    fake_core,
    read_fake_core,
)
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.fault_inject.work import CoreUpload, FaultInjectWork
from kdive.providers.ports.retrieve import (
    CaptureOutput,
    CrashOutput,
    core_time_unknown,
    guest_still_running,
)
from kdive.providers.ports.work_status import RecordedChange
from kdive.security.artifacts.crash_commands import validate_crash_commands


class FaultInjectRetrieve:
    """Retriever + CrashPostmortem ports: store a synthetic vmcore, symbolize synthetically."""

    def __init__(
        self,
        inventory: FaultInjectInventory,
        work: FaultInjectWork,
        *,
        invocation: ProviderInvocation,
        store_factory: Callable[[], StorePort],
    ) -> None:
        self._inventory = inventory
        self._work = work
        self._invocation = invocation
        self._store_factory = store_factory

    def capture(
        self, system_id: UUID, run_id: UUID, method: CaptureMethod, *, execution_id: UUID
    ) -> CaptureOutput:
        name = domain_name(system_id)
        if method is CaptureMethod.HOST_DUMP:
            self._inventory.require_owned(name)
        guest = self._inventory.guest(name)
        # Kdump keeps the core of the guest's last crash; a host dump reads the guest as it is now.
        # Two differences from a real provider: kdump gives a core even if this inventory saw no
        # crash, because another worker may have made it, and it leaves the guest on.
        written_at = None
        if method is CaptureMethod.KDUMP:
            if guest.dumping:
                raise guest_still_running(system_id)
            if guest.dumped and guest.dumped_at is None:
                raise core_time_unknown(system_id)
            written_at = guest.dumped_at if guest.dumped else time.time()
        if guest.dumped and (method is CaptureMethod.KDUMP or guest.stopped):
            data = fake_core(system_id, *guest.dumped)
        else:
            data = fake_core(system_id, guest.generation)
        no_core = guest.gone or (method is CaptureMethod.HOST_DUMP and guest.power is None)
        keys = vmcore_keys(TENANT, run_id, method, execution_id)
        try:
            done = self._work.run(
                RecordedChange(
                    self._invocation.identity, self._invocation.claim_number, "capture_vmcore"
                ),
                system_id,
                name,
                ("write_raw", "write_redacted"),
                dump=method is CaptureMethod.HOST_DUMP,
                core=None if no_core else CoreUpload(execution_id, *keys, data),
                failure=ErrorCategory.READINESS_FAILURE
                if no_core
                else ErrorCategory.INFRASTRUCTURE_FAILURE,
            )
        except TimeoutError:
            raise  # The reply is lost, so the provider may still write the dump.
        except Exception:
            self._work.remove(execution_id)
            raise
        self._work.remove(execution_id)
        raw, redacted = done.stored
        return CaptureOutput(
            raw=raw,
            redacted=redacted,
            vmcore_build_id=SYNTHETIC_BUILD_ID,
            raw_size_bytes=len(data),
            core_written_at=written_at,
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
        read_fake_core(self._store_factory(), vmcore_ref, vmcore_version_id)
        results: dict[str, object] = {command: "synthetic" for command in commands}
        return CrashOutput(results=results, transcript="fault-inject postmortem", truncated=False)
