"""Worker handlers for the `vmcore.*` retrieve plane."""

from __future__ import annotations

import asyncio
import functools
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.artifacts.catalog.read_model import redacted_vmcore_artifact_id
from kdive.artifacts.catalog.registration import register_artifact_row
from kdive.artifacts.storage import HeadResult
from kdive.artifacts.uploads.upload_manifest import RUN_UPLOAD_OWNER
from kdive.artifacts.uploads.write_lease import hold_write_lease, release_write_lease
from kdive.artifacts.vmcore_retention import (
    VmcoreExecution,
    journal_vmcore,
    publish_vmcore,
    published_vmcore,
    require_vmcore_available,
)
from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import ARTIFACTS, RUNS, SYSTEMS
from kdive.domain.capacity.state import SystemState
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import Run, System
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.context import context_from_job as job_context_from_job
from kdive.jobs.context import invocation_from_job
from kdive.jobs.failures import describe_failure
from kdive.jobs.handlers.change_guard import require_recoverable
from kdive.jobs.handlers.console.capture_telemetry import CaptureTelemetry
from kdive.jobs.handlers.recorded import complete_job, fail_job, save_end
from kdive.jobs.models import Finalized, HandlerRegistry
from kdive.jobs.payloads import CaptureVmcorePayload, load_payload
from kdive.jobs.provider_context import set_provider_kind
from kdive.providers.core.availability import CAPTURE_METHOD_FEATURES
from kdive.providers.core.resolver import ProviderBinding, ProviderResolver
from kdive.providers.core.runtime import ChangeRecovery
from kdive.providers.ports.retrieve import CaptureOutput
from kdive.providers.shared.staging.host_dump_volume_leases import (
    hold_host_dump_volume_lease,
    release_host_dump_volume_lease,
)
from kdive.security import audit
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.effects import (
    Effect,
    EffectOperation,
    EffectResult,
    ReturnUnsaved,
    before_call,
    begin,
    require_free,
)
from kdive.services.runs.steps import existing_build_result
from kdive.services.systems.guest_crash import crash_begun_at
from kdive.services.systems.reclaim import guest_is_leaving

_DISABLED_TELEMETRY = CaptureTelemetry.disabled()
_TENANTS = {
    ResourceKind.LOCAL_LIBVIRT: "local",
    ResourceKind.REMOTE_LIBVIRT: "remote-libvirt",
    ResourceKind.FAULT_INJECT: "fault-inject",
}


class CaptureObjectStore(Protocol):
    """The one store read this plane needs: stat a key it is about to reference (ADR-0497).

    Narrower than :class:`~kdive.store.objectstore.ObjectStore` on purpose. The verify needs the
    object's current identity and nothing else, and a port that cannot delete or write is a port
    that cannot be misused into compensating for a failed verify.
    """

    def head(self, key: str) -> HeadResult | None: ...


@dataclass(frozen=True, slots=True)
class ExistingCapture:
    """A prior same-method core for this Run, and the artifact reference that replays it.

    ``redacted_artifact_id`` is ``None`` when the raw core survives but its redacted sibling does
    not — a reclaimed or expired artifact row. The replay then publishes no result reference rather
    than a raw object key the caller cannot read: ``refs.result`` means "the redacted vmcore
    artifact id" for every ``capture_vmcore`` job or it means nothing (ADR-0466).
    """

    redacted_artifact_id: str | None


async def precheck_run(
    conn: AsyncConnection, run_id: UUID, method: CaptureMethod
) -> tuple[Run, System] | ExistingCapture:
    """Resolve a capture target or replay its published method under the Run lock."""
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.RUN, run_id):
        run = await RUNS.get(conn, run_id)
        if run is None or run.system_id is None:
            raise CategorizedError(
                "capture target run is gone or not bound to a system",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"run_id": str(run_id)},
            )
        await require_vmcore_available(conn, run_id)
        system = await SYSTEMS.get(conn, run.system_id)
        if system is None:
            raise CategorizedError(
                "capture target system is gone",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"system_id": str(run.system_id)},
            )
        existing = await published_vmcore(conn, run_id)
        if existing is not None:
            if existing.method != method:
                raise CategorizedError(
                    "a vmcore captured via a different method already exists for this Run",
                    category=ErrorCategory.CONFIGURATION_ERROR,
                    details={
                        "run_id": str(run_id),
                        "existing_method": existing.method.value,
                        "requested_method": method.value,
                    },
                )
            return ExistingCapture(await redacted_vmcore_artifact_id(conn, run_id))
        return run, system


async def capture_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
    artifact_store: CaptureObjectStore,
    secret_registry: SecretRegistry,
    incarnation_credential: SecretStr,
    telemetry: CaptureTelemetry = _DISABLED_TELEMETRY,
) -> str | None | Finalized:
    """Capture the System's vmcore, store the raw + redacted rows, return the redacted id.

    The returned value becomes the job's ``result_ref`` and reaches the agent as ``refs.result``
    on every ``jobs.wait`` / ``jobs.list`` read — the redacted artifact id it hands
    straight to ``artifacts.get`` (ADR-0466). ``None`` when no redacted row survives.

    The provider call is one recorded change (#3943, ADR 0902). While it is open it holds the
    System, so nothing else changes the guest that is being read. The pair is published in the
    transaction that closes the change and ends the job. An attempt that does not get there leaves
    its journal row ``capturing``, and retention removes what it wrote. A later attempt writes new
    objects, once the earlier call is proved to have ended and while the System is still crashed.

    The call also holds a write lease over the Run's object prefix (ADR-0502), and a ``host_dump``
    one over its System's dump volume (ADR-0562). Each is committed before the call and removed with
    the publication. After a failure the reconciler removes them once the job is no longer live.
    """
    payload = load_payload(job, CaptureVmcorePayload)
    run_id = UUID(payload.run_id)
    method = payload.method
    precheck = await precheck_run(conn, run_id, method)
    if isinstance(precheck, ExistingCapture):
        return precheck.redacted_artifact_id
    run, system = precheck
    await require_free(conn, system.id)
    async with conn.transaction():
        binding = await resolver.binding_for_system(
            conn, system.id, invocation=invocation_from_job(job)
        )
    set_provider_kind(binding.kind.value)
    if (feature := CAPTURE_METHOD_FEATURES.get(method)) is not None:
        binding.require_on(feature)
    recovery = await require_recoverable(conn, binding, job.kind, credential=incarnation_credential)
    # Read before the call: a database session lost during it must not fail the capture. Neither
    # value changes while the System is crashed.
    crash_begun = await crash_begun_at(conn, system.id)
    async with conn.transaction():
        build = await existing_build_result(conn, run.id)
    # Each lease needs a transaction of its own, so that the sweeps see it before the call.
    await hold_write_lease(conn, RUN_UPLOAD_OWNER, run.id, job.id)
    if method is CaptureMethod.HOST_DUMP:
        await hold_host_dump_volume_lease(conn, system.id, job.id)
    begun = await _begin(conn, job, method, system, binding, recovery, incarnation_credential)
    if isinstance(begun, ExistingCapture):
        return begun.redacted_artifact_id
    change, execution = begun
    record = functools.partial(telemetry.record, method.value, binding.kind.value)
    end = functools.partial(save_end, conn, job, change, credential=incarnation_credential)
    started = time.perf_counter()
    try:
        output = await asyncio.to_thread(
            binding.runtime.retriever.capture, system.id, run.id, method, execution_id=execution.id
        )
        await asyncio.to_thread(_require_stored, artifact_store, execution, output)
        _require_this_crash(crash_begun, output)
        _require_this_kernel(build.build_id if build else None, output)
    except Exception as exc:
        record("error", seconds=time.perf_counter() - started)
        if recovery.reply_lost(exc):
            raise ReturnUnsaved(change, None) from exc
        failure = describe_failure(job, exc, secret_registry)
        fail = functools.partial(fail_job, conn, job, failure, credential=incarnation_credential)
        return await end(EffectResult.PARTIAL, fail, failure=exc)
    publish = functools.partial(
        _publish, conn, job, run, system.id, execution, output, incarnation_credential
    )
    published = False
    try:
        saved = await end(EffectResult.COMPLETED, publish, run_id=run.id)
        published = saved.job is not None
    finally:
        elapsed = time.perf_counter() - started
        if published:
            record("ok", seconds=elapsed, size_bytes=output.raw_size_bytes)
        else:
            record("error", seconds=elapsed)
    return saved


async def _begin(
    conn: AsyncConnection,
    job: Job,
    method: CaptureMethod,
    system: System,
    binding: ProviderBinding,
    recovery: ChangeRecovery,
    credential: SecretStr,
) -> tuple[Effect, VmcoreExecution] | ExistingCapture:
    """Record the change and where it writes, or return the core that was published meanwhile.

    A System that is still ``crashed`` still has the same crash, because it can crash only once.

    Raises:
        SystemHeld: Another change is open. The job runs again later.
        CategorizedError: The System is not crashed any more, or is about to be torn down. Nothing
            was changed.
    """
    run_id = UUID(load_payload(job, CaptureVmcorePayload).run_id)
    async with (
        before_call(conn, job, system.id),
        advisory_xact_lock(conn, LockScope.RUN, run_id),
    ):
        await require_free(conn, system.id)
        now = await precheck_run(conn, run_id, method)
        if isinstance(now, ExistingCapture):
            return now
        current = now[1]
        if current.state is not SystemState.CRASHED or await guest_is_leaving(conn, current):
            raise CategorizedError(
                "this System is no longer crashed, or it is about to be torn down, so no vmcore "
                "was captured",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"current_status": current.state.value},
                terminal=True,
            )
        change = await begin(
            conn,
            job,
            system.id,
            binding.runtime.system_handle(system.id, system.domain_name),
            EffectOperation.CAPTURE_VMCORE,
            local_endpoint=recovery.local_endpoint,
            credential=credential,
        )
        return change, await journal_vmcore(
            conn,
            change_id=change.id,
            run_id=run_id,
            job_id=job.id,
            attempt=job.attempt,
            method=method,
            tenant=_TENANTS[binding.kind],
        )


def _require_stored(
    store: CaptureObjectStore, execution: VmcoreExecution, output: CaptureOutput
) -> None:
    """Refuse a pair that is not in the store exactly as the provider returned it."""
    if (
        output.raw.key != execution.raw_key
        or output.redacted.key != execution.redacted_key
        or output.raw.sensitivity != Sensitivity.SENSITIVE
        or output.redacted.sensitivity != Sensitivity.REDACTED
    ):
        raise CategorizedError(
            "provider returned inconsistent vmcore destinations or sensitivity",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
        )
    for name, stored in (("raw", output.raw), ("redacted", output.redacted)):
        if stored.sha256_b64 is None:
            raise CategorizedError(
                "provider returned a vmcore object without its SHA-256",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                terminal=True,
            )
        head = store.head(stored.key)
        if (
            head is None
            or head.version_id != stored.version_id
            or head.etag != stored.etag
            or head.metadata.get("vmcore-execution") != str(execution.id)
            or head.metadata.get("vmcore-kind") != "capture"
            or head.sensitivity != stored.sensitivity
        ):
            raise CategorizedError(
                "vmcore object identity changed before publication",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={
                    "object_key": stored.key,
                    "captured_etag": stored.etag,
                    "stored_etag": head.etag if head is not None else None,
                },
            )
        if head.checksum_sha256 is None:
            raise CategorizedError(
                "the vmcore was not published, because the object store reports no SHA-256 for "
                f"its {name} object; configure a store that returns "
                "ChecksumSHA256 on HeadObject, then ask for the vmcore again",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"reason": "vmcore_checksum_missing"},
                terminal=True,
            )
        if head.checksum_sha256 != stored.sha256_b64:
            raise CategorizedError(
                "the vmcore was not published, because the object store reports another SHA-256 "
                f"for its {name} object than KDIVE sent",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"reason": "vmcore_checksum_mismatch"},
            )


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds")


def _require_this_crash(begun: datetime | None, output: CaptureOutput) -> None:
    """Refuse a core that the guest disk held before the forced crash (ADR 0902).

    A core without a time was made by the call itself, or its provider cannot tell.
    """
    if output.core_written_at is None:
        return
    if begun is not None and output.core_written_at >= begun.timestamp():
        return
    written = _utc(datetime.fromtimestamp(output.core_written_at, UTC))
    crash, next_step = "no forced crash of this System is recorded", ""
    if begun is not None:
        crash = f"the forced crash of this System began at {_utc(begun)}"
        next_step = (
            ". If the clocks agree, this crash left no core: provision a new System and "
            "reproduce it"
        )
    raise CategorizedError(
        f"the vmcore was not published: the newest complete core on the guest was written at "
        f"{written}, and {crash} (UTC). The dump of that crash may have failed, or the clock of "
        f"the guest differs from the host's. The core is still on the guest disk{next_step}",
        category=ErrorCategory.CONFIGURATION_ERROR,
        details={"reason": "vmcore_older_than_crash"},
        terminal=True,
    )


def _require_this_kernel(recorded: str | None, output: CaptureOutput) -> None:
    """Refuse a core of another kernel build than the Run recorded (ADR 0902).

    A core is published when either build ID is unknown, because it may be the only one.
    """
    if not recorded or not output.vmcore_build_id or recorded == output.vmcore_build_id:
        return
    raise CategorizedError(
        f"the vmcore was not published, because the crashed kernel (build ID "
        f"{output.vmcore_build_id}) is not the kernel of this Run; call vmcore.fetch for the Run "
        "whose kernel crashed. The guest disk was not changed",
        category=ErrorCategory.CONFIGURATION_ERROR,
        details={"reason": "vmcore_other_kernel"},
        terminal=True,
    )


async def _publish(
    conn: AsyncConnection,
    job: Job,
    run: Run,
    system_id: UUID,
    execution: VmcoreExecution,
    output: CaptureOutput,
    credential: SecretStr,
) -> Job | None:
    """Save the pair, its audit and the job. The caller holds the transaction and both locks."""
    await ARTIFACTS.insert(
        conn, register_artifact_row(output.raw, owner_kind="runs", owner_id=run.id)
    )
    redacted = await ARTIFACTS.insert(
        conn, register_artifact_row(output.redacted, owner_kind="runs", owner_id=run.id)
    )
    await publish_vmcore(conn, execution, output.raw, output.redacted)
    await release_write_lease(conn, RUN_UPLOAD_OWNER, run.id, job.id)
    await release_host_dump_volume_lease(conn, system_id, job.id)
    await audit.record(
        conn,
        job_context_from_job(job, run.project),
        audit.AuditEvent(
            tool="vmcore.fetch",
            object_kind="runs",
            object_id=run.id,
            transition="capture_vmcore",
            args={"run_id": str(run.id)},
            project=run.project,
        ),
    )
    return await complete_job(conn, job, str(redacted.id), credential=credential)


def register_handlers(
    registry: HandlerRegistry,
    *,
    resolver: ProviderResolver,
    artifact_store: CaptureObjectStore,
    secret_registry: SecretRegistry,
    incarnation_credential: SecretStr,
    telemetry: CaptureTelemetry = _DISABLED_TELEMETRY,
) -> None:
    """Bind the `capture_vmcore` job handler."""
    registry.register(
        JobKind.CAPTURE_VMCORE,
        functools.partial(
            capture_handler,
            resolver=resolver,
            artifact_store=artifact_store,
            secret_registry=secret_registry,
            incarnation_credential=incarnation_credential,
            telemetry=telemetry,
        ),
    )
