"""Worker handlers for the `systems.*` plane."""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from pydantic import SecretStr

from kdive.db.external_boot_activations import ExternalBootActivationRepository
from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import (
    ALLOCATIONS,
    SNAPSHOTS,
    SYSTEMS,
    ObjectNotFound,
    delete_devices_for_system,
    delete_snapshots_for_system,
    mark_attached_devices_lost,
    record_system_failure_category,
    snapshot_by_name,
)
from kdive.domain.capacity.state import IllegalTransition, SnapshotState, SystemState
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import System
from kdive.domain.lifecycle.rules import TERMINAL_SYSTEM_STATES
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.context import context_from_job as job_context_from_job
from kdive.jobs.context import invocation_from_job
from kdive.jobs.failures import describe_failure
from kdive.jobs.handlers.change_guard import require_recoverable
from kdive.jobs.handlers.connectivity.ssh_authorize import authorize_ssh_key_handler
from kdive.jobs.handlers.connectivity.ssh_reachable import check_ssh_reachable_handler
from kdive.jobs.handlers.external_boot.operations import ExternalBootOperations
from kdive.jobs.handlers.external_boot.router import route_marked
from kdive.jobs.handlers.recorded import complete_job, fail_job, save_end
from kdive.jobs.handlers.system_authority import (
    AuthoritySystemWorkerPorts,
    execute_authority_system_job,
    require_buildable,
)
from kdive.jobs.models import Finalized, HandlerRegistry, JobHandlerResult
from kdive.jobs.payloads import (
    ReprovisionPayload,
    RestorePayload,
    SnapshotDeletePayload,
    SnapshotPayload,
    SystemPayload,
    TeardownPayload,
    load_payload,
)
from kdive.jobs.provider_context import set_provider_kind
from kdive.profiles.provisioning import ProvisioningProfile, profile_digest
from kdive.providers.core.availability import Feature
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderBinding, ProviderResolver
from kdive.providers.core.runtime import ChangeRecovery, ProviderRuntime, SystemHandleResolver
from kdive.providers.ports.lifecycle import Snapshotter, is_domain_ownership_refusal
from kdive.security import audit
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.security.secrets.system_bootstrap_key import (
    ensure_system_bootstrap_key,
)
from kdive.serialization import JsonValue
from kdive.services.allocation.host_identity import new_guest_refusal, teardown_refusal
from kdive.services.effects import (
    Effect,
    EffectOperation,
    EffectResult,
    ReturnUnsaved,
    before_call,
    begin,
    last_change,
    last_change_of_request,
    require_free,
)
from kdive.services.systems.reclaim import (
    RetiredKeyBatchDeleter,
    reclaim_system_core_after_provider_teardown,
    settle_torn_down,
    teardown_completed,
)

_log = logging.getLogger(__name__)
_EXTERNAL_BOOT_ACTIVATIONS = ExternalBootActivationRepository()


async def _bootstrap_key_material(
    conn: AsyncConnection,
    system_id: UUID,
    runtime: ProviderRuntime,
    secret_registry: SecretRegistry,
) -> tuple[tuple[Callable[[str], None], ...], str]:
    """Ensure the System's bootstrap key (committed) and return ``(overlay_customizers, pubkey)``.

    The ``ensure`` commits in its own transaction BEFORE this returns (ADR-0289, #963): the
    overlay is created and the key injected into it strictly after this call, so a later
    rollback in the caller's transaction never un-records a key the overlay may already trust.
    A provider runtime with no ``bootstrap_key`` capability (no local overlay to
    customize) yields no customizers; the returned ``pubkey`` is still passed to the provider as
    ``bootstrap_pubkey`` so remote-libvirt can inject it over the guest agent (ADR-0291, #966).
    """
    async with conn.transaction():
        pubkey = await ensure_system_bootstrap_key(conn, system_id, secret_registry=secret_registry)
    customizers = (
        () if runtime.bootstrap_key is None else (runtime.bootstrap_key.customizer(pubkey),)
    )
    return customizers, pubkey


async def audit_transition(
    conn: AsyncConnection, job: Job, *, project: str, object_id: UUID, transition: str, tool: str
) -> None:
    await audit.record(
        conn,
        job_context_from_job(job, project),
        audit.AuditEvent(
            tool=tool,
            object_kind="systems",
            object_id=object_id,
            transition=transition,
            args={"system_id": str(object_id)},
            project=project,
        ),
    )


async def open_billing_interval(conn: AsyncConnection, allocation_id: UUID) -> None:
    """Stamp the allocation's ``active_started_at`` when its first System reaches ``ready``."""
    await conn.execute(
        "UPDATE allocations SET active_started_at = now() "
        "WHERE id = %s AND active_started_at IS NULL",
        (allocation_id,),
    )


async def _record_system_failure(
    conn: AsyncConnection,
    job: Job,
    *,
    system_id: UUID,
    project: str,
    transition: str,
    tool: str,
    operation: str,
    category: ErrorCategory,
) -> None:
    """Drive ``system_id`` to ``failed`` and record **why**, in one transaction (ADR-0492).

    ``category`` lands on ``systems.failure_category`` inside the same transaction as the
    state change, so the two commit together or not at all. Before #1562 the reason had one
    durable home — ``jobs.error_category``, written by ``queue.fail`` on a *different*
    connection after this function returned and the handler re-raised — and a worker that
    died in that window (or a ``queue.fail`` that raised, which ``_claim_loop`` swallows)
    lost it permanently: the job was either stamped ``lease_expired`` by the reconciler or
    reclaimed, re-entered this System while it was already terminal, and ended ``succeeded``.

    The write is inside the ``try``, so it inherits this function's best-effort contract: a
    failure to record the reason must never displace the provider error the caller re-raises.

    Args:
        conn: Connection owning the failure-recording transaction.
        job: Job whose authorization is audited.
        system_id: System to transition to ``failed``.
        project: Owning project written to the audit record.
        transition: Audit transition name for the failed operation.
        tool: Agent-facing tool name that initiated the operation.
        operation: Human-readable operation name used in fallback logs.
        category: The provider error's category — the System's own verdict, independent of
            whatever the job row later comes to say.
    """
    try:
        async with conn.transaction():
            await SYSTEMS.update_state(conn, system_id, SystemState.FAILED)
            await record_system_failure_category(conn, system_id, category)
            await audit_transition(
                conn,
                job,
                project=project,
                object_id=system_id,
                transition=transition,
                tool=tool,
            )
    except IllegalTransition:
        _log.info("%s of system %s failed but it is already terminal", operation, system_id)
    except Exception:  # noqa: BLE001 - failure recording is best-effort; preserve provider error
        _log.warning(
            "%s of system %s failed but failure recording failed; preserving provider error",
            operation,
            system_id,
            exc_info=True,
        )


async def _locked_system_state(conn: AsyncConnection, system_id: UUID) -> SystemState | None:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT state FROM systems WHERE id = %s FOR UPDATE", (system_id,))
        row = await cur.fetchone()
    return SystemState(row["state"]) if row is not None else None


async def _mark_ready(
    conn: AsyncConnection,
    job: Job,
    system: System,
    profile: ProvisioningProfile,
    domain_name: str,
) -> None:
    """Publish the System that ``job`` built, in the caller's transaction."""
    if await _locked_system_state(conn, system.id) is not system.state:
        return
    await conn.execute(
        "UPDATE systems SET state = %s, domain_name = %s WHERE id = %s",
        (SystemState.READY.value, domain_name, system.id),
    )
    if system.state is SystemState.REPROVISIONING:
        await conn.execute(
            "UPDATE systems SET target_fingerprint = %s WHERE id = %s",
            (profile_digest(profile), system.id),
        )
        # The old guest took its snapshots and devices with it.
        await delete_snapshots_for_system(conn, system.id)
        await delete_devices_for_system(conn, system.id)
    else:
        # The investigation-scoped uploaded rootfs is committed at finalize
        # (investigations.complete_rootfs_upload), before any System provisions (ADR-0441 §3), so
        # provision only opens billing and audits the ready transition.
        await open_billing_interval(conn, system.allocation_id)
    await audit_transition(
        conn,
        job,
        project=system.project,
        object_id=system.id,
        transition=f"{system.state.value}->ready",
        tool=f"systems.{job.kind.value}",
    )


async def _mark_failed(
    conn: AsyncConnection, job: Job, system: System, category: ErrorCategory
) -> None:
    """Fail the System that ``job`` was building, in the caller's transaction."""
    if await _locked_system_state(conn, system.id) is not system.state:
        return
    await SYSTEMS.update_state(conn, system.id, SystemState.FAILED)
    await record_system_failure_category(conn, system.id, category)
    if system.state is SystemState.REPROVISIONING:
        await mark_attached_devices_lost(conn, system.id)
    await audit_transition(
        conn,
        job,
        project=system.project,
        object_id=system.id,
        transition=f"{system.state.value}->failed",
        tool=f"systems.{job.kind.value}",
    )


async def _read_local_resolved_cpu(
    binding: ProviderBinding, system_id: UUID
) -> dict[str, JsonValue] | None:
    """Read a running local domain's CPU as libvirt resolved it (ADR-0369); never raises."""
    if binding.kind is not ResourceKind.LOCAL_LIBVIRT:
        return None
    return await asyncio.to_thread(binding.runtime.provisioner.read_resolved_cpu, system_id)


async def _save_local_resolved_cpu(
    conn: AsyncConnection,
    kind: ResourceKind,
    system_id: UUID,
    resolved_cpu: dict[str, JsonValue] | None,
) -> None:
    """Save the CPU of a System that is still ``ready``, recording NULL if it could not be read.

    Local-libvirt only: other providers keep the snapshot taken when the System was created
    (ADR-0368), which a NULL from their ports would erase.
    """
    if kind is ResourceKind.LOCAL_LIBVIRT:
        await SYSTEMS.set_json_column(
            conn,
            system_id,
            "resolved_cpu",
            resolved_cpu,
            allowed_states=frozenset({SystemState.READY}),
        )


def _not_repeatable(change: Effect) -> CategorizedError:
    return CategorizedError(
        f"an earlier {change.operation} of this System did not finish cleanly, so it is not "
        "repeated; systems.teardown removes what it left",
        category=ErrorCategory.INFRASTRUCTURE_FAILURE,
        details={"reason": "earlier_change_incomplete", "earlier_result": change.result},
        terminal=True,
    )


@dataclass(frozen=True, slots=True)
class _Build:
    """A provision or reprovision job at work on its System.

    Each provider call is recorded before it is made (#3940). A provision makes one call. A
    reprovision makes two, ``teardown`` and then ``provision`` (#3941), and the second is recorded
    only by a worker that still holds the job, while the System is still ``reprovisioning``.
    """

    conn: AsyncConnection
    job: Job
    system: System
    binding: ProviderBinding
    recovery: ChangeRecovery
    secret_registry: SecretRegistry
    credential: SecretStr

    async def _begin(self, operation: EffectOperation) -> Effect | str | Finalized:
        """Record a call, or return the job's result if it may make none.

        A teardown has then taken over the System, or its host lost the machine that counts it. The
        second fails the System before its old guest is removed.
        """
        async with before_call(self.conn, self.job, self.system.id):
            # Nothing held the System until now, so a teardown may have run since the first read.
            if await _locked_system_state(self.conn, self.system.id) is not self.system.state:
                return str(self.system.id)
            allocation = await ALLOCATIONS.get(self.conn, self.system.allocation_id)
            host = None if allocation is None else allocation.resource_id
            refusal = await new_guest_refusal(self.conn, host)
            if refusal is None:
                if operation is EffectOperation.TEARDOWN:
                    await _refuse_unowned_teardown(self.conn, self.system)
                return await begin(
                    self.conn,
                    self.job,
                    self.system.id,
                    self.binding.runtime.system_handle(self.system.id, self.system.domain_name),
                    operation,
                    local_endpoint=self.recovery.local_endpoint,
                    credential=self.credential,
                )
        return await self.failed(self.system.id, refusal)

    async def _ready(
        self, change: Effect | UUID, profile: ProvisioningProfile, domain_name: str
    ) -> Finalized:
        conn, system_id = self.conn, self.system.id
        resolved_cpu = await _read_local_resolved_cpu(self.binding, system_id)

        async def save() -> Job | None:
            await _mark_ready(conn, self.job, self.system, profile, domain_name)
            await _save_local_resolved_cpu(conn, self.binding.kind, system_id, resolved_cpu)
            return await complete_job(conn, self.job, str(system_id), credential=self.credential)

        return await save_end(
            conn, self.job, change, EffectResult.COMPLETED, save, credential=self.credential
        )

    async def failed(self, change: Effect | UUID, exc: Exception) -> Finalized:
        """Fail the System and the job together; the call is not repeated."""
        failure = replace(describe_failure(self.job, exc, self.secret_registry), terminal=True)

        async def save() -> Job:
            await _mark_failed(self.conn, self.job, self.system, failure.category)
            return await fail_job(self.conn, self.job, failure, credential=self.credential)

        return await save_end(
            self.conn,
            self.job,
            change,
            EffectResult.PARTIAL,
            save,
            credential=self.credential,
            failure=exc,
        )

    async def remove_old_guest(self) -> str | Finalized | None:
        """Tear down the guest that is being replaced; return ``None`` if the job may go on."""
        effect = await self._begin(EffectOperation.TEARDOWN)
        if not isinstance(effect, Effect):
            return effect
        try:
            await _destroy_guest(
                self.binding.runtime, self.system.id, effect.domain_name, self.recovery
            )
        except Exception as exc:
            if self.recovery.reply_lost(exc):
                raise ReturnUnsaved(effect, None) from exc
            return await self.failed(effect, exc)

        async def keep_job() -> Job:
            return self.job

        saved = await save_end(
            self.conn,
            self.job,
            effect,
            EffectResult.COMPLETED,
            keep_job,
            credential=self.credential,
        )
        return saved if saved.job is None else None

    async def create_guest(self, last: Effect | None) -> str | Finalized:
        """Provision the System, unless ``last`` already tried to."""
        profile = ProvisioningProfile.parse(self.system.provisioning_profile)
        if last is not None and last.operation == EffectOperation.TEARDOWN:
            last = None  # an ended teardown of this job, or another job's, which ``_begin`` sees
        if last is not None and last.result == EffectResult.COMPLETED:
            return await self._ready(self.system.id, profile, last.domain_name)
        if last is not None and last.result != EffectResult.NOTHING:
            return await self.failed(self.system.id, _not_repeatable(last))
        customizers, pubkey = await _bootstrap_key_material(
            self.conn, self.system.id, self.binding.runtime, self.secret_registry
        )
        effect = await self._begin(EffectOperation.PROVISION)
        if not isinstance(effect, Effect):
            return effect
        try:
            # ``job_id`` is not diagnostic (ADR-0522, #1740): local-libvirt fences the download of
            # an uploaded rootfs on it.
            domain_name = await asyncio.to_thread(
                functools.partial(
                    self.binding.runtime.provisioner.provision,
                    self.system.id,
                    profile,
                    overlay_customizers=customizers,
                    bootstrap_pubkey=pubkey,
                    job_id=self.job.id,
                )
            )
        except Exception as exc:
            if self.recovery.reply_lost(exc):
                raise ReturnUnsaved(effect, None) from exc
            return await self.failed(effect, exc)
        return await self._ready(effect, profile, domain_name)


async def _open_build(
    conn: AsyncConnection,
    job: Job,
    system_id: UUID,
    building: SystemState,
    *,
    resolver: ProviderResolver,
    secret_registry: SecretRegistry,
    credential: SecretStr,
) -> _Build | None:
    """Return the job's work on its System, or ``None`` if the System has left ``building``."""
    system = await SYSTEMS.get(conn, system_id)
    if system is None:
        raise CategorizedError(
            f"{job.kind.value} target system is gone",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"system_id": str(system_id)},
        )
    await require_free(conn, system_id)
    if system.state is not building:
        return None
    binding = await resolver.binding_for_system(
        conn, system_id, invocation=invocation_from_job(job)
    )
    set_provider_kind(binding.kind.value)
    require_buildable(binding, system)
    recovery = await require_recoverable(conn, binding, job.kind, credential=credential)
    return _Build(conn, job, system, binding, recovery, secret_registry, credential)


async def provision_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
    secret_registry: SecretRegistry,
    credential: SecretStr,
) -> str | Finalized:
    """Define+start the tagged domain and drive the System ``provisioning -> ready``.

    The change is recorded before the provider call and finished with the System, job, billing and
    audit in one transaction (#3940). A failed provision is not repeated. The provider removes what
    it can; ``systems.teardown`` removes the rest.
    """
    system_id = UUID(load_payload(job, SystemPayload).system_id)
    build = await _open_build(
        conn,
        job,
        system_id,
        SystemState.PROVISIONING,
        resolver=resolver,
        secret_registry=secret_registry,
        credential=credential,
    )
    if build is None:
        return str(system_id)
    return await build.create_guest(await last_change(conn, system_id))


async def reprovision_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
    secret_registry: SecretRegistry,
    credential: SecretStr,
) -> str | Finalized:
    """Replace the guest in place and drive the System ``reprovisioning -> ready`` or ``failed``.

    A new attempt continues from the last change that this request made. Only a teardown may be
    repeated, and only if its result is known. If a teardown job takes over the System, the job
    makes no further call and succeeds, as a superseded provision does; the System then belongs to
    that teardown.
    """
    system_id = UUID(load_payload(job, ReprovisionPayload).system_id)
    build = await _open_build(
        conn,
        job,
        system_id,
        SystemState.REPROVISIONING,
        resolver=resolver,
        secret_registry=secret_registry,
        credential=credential,
    )
    if build is None:
        return str(system_id)
    last = await last_change_of_request(conn, job.id)
    if last is None or (
        last.operation == EffectOperation.TEARDOWN and last.result != EffectResult.COMPLETED
    ):
        if last is not None and last.result == EffectResult.UNKNOWN:
            return await build.failed(system_id, _not_repeatable(last))
        stopped = await build.remove_old_guest()
        if stopped is not None:
            return stopped
    return await build.create_guest(last)


def _require_snapshotter(runtime: ProviderRuntime, system_id: UUID) -> Snapshotter:
    if runtime.snapshot is None:  # Defense in depth: the tool gates on supports_snapshots.
        raise CategorizedError(
            "provider does not support snapshots",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"system_id": str(system_id)},
        )
    return runtime.snapshot


async def _snapshot_ports(
    conn: AsyncConnection,
    resolver: ProviderResolver,
    system_id: UUID,
    *,
    invocation: ProviderInvocation,
) -> tuple[Snapshotter, SystemHandleResolver]:
    """Bind snapshot operations and target policy to the same resource."""
    binding = await resolver.binding_for_system(conn, system_id, invocation=invocation)
    set_provider_kind(binding.kind.value)
    binding.require_on(Feature.SNAPSHOTS)
    return _require_snapshotter(binding.runtime, system_id), binding.runtime.system_handle


async def _fail_snapshot_row(conn: AsyncConnection, snapshot_id: UUID) -> None:
    """Drive a ``snapshots`` row to ``failed``; tolerant of an already-terminal/absent row."""
    try:
        await SNAPSHOTS.update_state(conn, snapshot_id, SnapshotState.FAILED)
    except IllegalTransition, ObjectNotFound:
        _log.info("snapshot row %s already terminal or gone; not marking failed", snapshot_id)


async def snapshot_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
) -> str | None:
    """Create the libvirt snapshot and drive the ledger row ``creating -> available|failed``.

    The System row is never touched: a snapshot is non-destructive to System identity and is
    permitted during a live Run (ADR-0378).
    """
    payload = load_payload(job, SnapshotPayload)
    system_id = UUID(payload.system_id)
    snapshot_id = UUID(payload.snapshot_id)
    system = await SYSTEMS.get(conn, system_id)
    if system is None:
        await _fail_snapshot_row(conn, snapshot_id)
        raise CategorizedError(
            "snapshot target system is gone",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"system_id": str(system_id)},
        )
    await require_free(conn, system_id)
    snapshotter, system_handle = await _snapshot_ports(
        conn, resolver, system_id, invocation=invocation_from_job(job)
    )
    if system.state is not SystemState.READY:  # Re-verify at start: a mid-flight teardown/revert.
        await _fail_snapshot_row(conn, snapshot_id)
        return str(snapshot_id)
    domain = system_handle(system.id, system.domain_name)
    try:
        await asyncio.to_thread(
            functools.partial(
                snapshotter.create, domain, payload.name, include_memory=payload.include_memory
            )
        )
    except CategorizedError as exc:
        await _fail_snapshot_row(conn, snapshot_id)
        # A failed capture is terminal (terminal recycling frees a fresh re-issue),
        # so it dead-letters at once rather than retrying and racing the failed row to available.
        exc.terminal = True
        raise
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        # Idempotent under at-least-once delivery: a worker that dies after this transition commits
        # but before the job is marked complete re-runs the handler. Only a still-``creating`` row
        # transitions, so an already-``available`` row (the capture already landed) is a no-op
        # success rather than an ``available -> available`` IllegalTransition that would dead-letter
        # a snapshot that actually succeeded.
        row = await SNAPSHOTS.get(conn, snapshot_id)
        if row is not None and row.state is SnapshotState.CREATING:
            await SNAPSHOTS.update_state(conn, snapshot_id, SnapshotState.AVAILABLE)
    return str(snapshot_id)


async def _commit_restore_result(
    conn: AsyncConnection, job: Job, system_id: UUID, project: str, *, start_paused: bool
) -> None:
    """Commit ``restoring -> paused|ready`` under the SYSTEM lock (re-reading state first).

    Committed before the handler returns, so the worker marks the RESTORE job terminal only
    after this transition lands — the RESTORING stuck-transition repair therefore never observes
    a terminal job alongside a still-RESTORING System on the success path (ADR-0378).
    """
    target = SystemState.PAUSED if start_paused else SystemState.READY
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        current = await _locked_system_state(conn, system_id)
        if current is SystemState.RESTORING:
            await SYSTEMS.update_state(conn, system_id, target)
            # The revert replaced the running device set (ADR-0823).
            await mark_attached_devices_lost(conn, system_id)
            await audit_transition(
                conn,
                job,
                project=project,
                object_id=system_id,
                transition=f"restoring->{target.value}",
                tool="systems.restore",
            )


async def _return_refused_restore(
    conn: AsyncConnection, job: Job, system_id: UUID, project: str
) -> None:
    """``restoring -> ready`` for a first attempt refused before any revert; devices still hold."""
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        if await _locked_system_state(conn, system_id) is SystemState.RESTORING:
            await SYSTEMS.update_state(conn, system_id, SystemState.READY)
            await audit_transition(
                conn,
                job,
                project=project,
                object_id=system_id,
                transition="restoring->ready",
                tool="systems.restore",
            )


async def restore_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
) -> str | None:
    """Revert the domain and drive ``restoring -> ready|paused``.

    A provider error drives ``restoring -> failed``. A domain not proved to be the System's was
    not reverted, so on the first delivery that System returns to ``ready`` (#3949).
    """
    payload = load_payload(job, RestorePayload)
    system_id = UUID(payload.system_id)
    system = await SYSTEMS.get(conn, system_id)
    if system is None:
        raise CategorizedError(
            "restore target system is gone",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"system_id": str(system_id)},
        )
    await require_free(conn, system_id)
    try:
        snapshotter, system_handle = await _snapshot_ports(
            conn, resolver, system_id, invocation=invocation_from_job(job)
        )
    except CategorizedError as exc:
        # A later attempt may follow a partial revert, so only the first one gives the System back.
        if exc.details.get("reason") == "capability_unsupported" and job.attempt <= 1:
            await _return_refused_restore(conn, job, system_id, system.project)
        raise
    if system.state is not SystemState.RESTORING:
        return str(system_id)
    domain = system_handle(system.id, system.domain_name)
    try:
        await asyncio.to_thread(
            functools.partial(
                snapshotter.revert, domain, payload.name, start_paused=payload.start_paused
            )
        )
    except CategorizedError as exc:
        # A later delivery may follow a revert that an earlier one began, so it fails below.
        if is_domain_ownership_refusal(exc) and job.attempt <= 1:
            await _return_refused_restore(conn, job, system_id, system.project)
            raise
        # A half-reverted guest is indeterminate: route RESTORING -> FAILED, never back to READY.
        await _record_system_failure(
            conn,
            job,
            system_id=system_id,
            project=system.project,
            transition="restoring->failed",
            tool="systems.restore",
            operation="restore",
            category=exc.category,
        )
        # Terminal: the System is now FAILED, so a retry would read `not RESTORING` and early-return
        # str(system_id), marking the RESTORE job succeeded while the System is actually FAILED.
        exc.terminal = True
        raise
    await _commit_restore_result(
        conn, job, system_id, system.project, start_paused=payload.start_paused
    )
    return str(system_id)


async def snapshot_delete_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
) -> str | None:
    """Delete the libvirt snapshot and remove the ledger row (idempotent, ABA-safe).

    Anchored on ``snapshot_id``: the delete proceeds only while the ``(system_id, name)`` row is
    still the exact one admission targeted. A row that is gone, or now a *different* snapshot that
    reused the name (an at-least-once redelivery after the name was recreated), is a no-op — so a
    stale redelivery never destroys a fresh, reported-successful checkpoint.
    """
    payload = load_payload(job, SnapshotDeletePayload)
    system_id = UUID(payload.system_id)
    snapshot_id = UUID(payload.snapshot_id)
    system = await SYSTEMS.get(conn, system_id)
    if system is None:
        raise CategorizedError(
            "delete-snapshot target system is gone",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"system_id": str(system_id)},
        )
    await require_free(conn, system_id)
    snapshotter, system_handle = await _snapshot_ports(
        conn, resolver, system_id, invocation=invocation_from_job(job)
    )
    # The still-present row holds the name, so no concurrent snapshot can reuse it until we delete
    # it (admission rejects an in-use name); if the id no longer matches, this delete already ran
    # and the name belongs to a newer snapshot — leave it alone.
    row = await snapshot_by_name(conn, system_id, payload.name)
    if row is None or row.id != snapshot_id:
        return str(system_id)
    domain = system_handle(system.id, system.domain_name)
    await asyncio.to_thread(snapshotter.delete, domain, payload.name)
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        row = await snapshot_by_name(conn, system_id, payload.name)
        if row is not None and row.id == snapshot_id:
            await SNAPSHOTS.delete(conn, row.id)
    return str(system_id)


async def _best_effort_release_all(
    release_all: Callable[[str], None] | None,
    system_id: UUID,
    domain_name: str,
    what: str,
    reply_lost: Callable[[BaseException], bool],
) -> None:
    """Run a provider ``release_all`` off the loop; only a lost reply stops the caller."""
    if release_all is None:
        return
    try:
        await asyncio.to_thread(release_all, domain_name)
    except CategorizedError as exc:
        if reply_lost(exc):
            raise
        _log.warning(
            "best-effort %s release_all for system %s failed; continuing",
            what,
            system_id,
            exc_info=True,
        )


async def _destroy_guest(
    runtime: ProviderRuntime, system_id: UUID, domain_name: str, recovery: ChangeRecovery
) -> None:
    """Remove a System's snapshots, devices, domain and files; every step may be repeated."""
    await _best_effort_release_all(
        None if runtime.snapshot is None else runtime.snapshot.delete_all,
        system_id,
        domain_name,
        "snapshot",
        recovery.reply_lost,
    )
    await _best_effort_release_all(
        None if runtime.device_hotplug is None else runtime.device_hotplug.release_all,
        system_id,
        domain_name,
        "device",
        recovery.reply_lost,
    )
    await asyncio.to_thread(runtime.provisioner.teardown, domain_name)


async def _refuse_unowned_teardown(conn: AsyncConnection, system: System) -> None:
    activation = await _EXTERNAL_BOOT_ACTIVATIONS.get_latest_for_system(conn, system.id)
    if activation is not None and not await _EXTERNAL_BOOT_ACTIVATIONS.is_settled(
        conn, activation.id
    ):
        raise CategorizedError(
            "ordinary teardown is fenced by external-boot authority: the provider-host "
            "authority owns this System's host domain (ADR-0620); run systems.teardown",
            category=ErrorCategory.CONFLICT,
            details={
                "reason": "external_boot_teardown_not_supported",
                "activation_id": str(activation.id),
                "activation_state": activation.state.value,
            },
            terminal=True,
        )


async def _refuse_teardown_elsewhere(conn: AsyncConnection, system: System) -> None:
    allocation = await ALLOCATIONS.get(conn, system.allocation_id)
    resource_id = None if allocation is None else allocation.resource_id
    if (refusal := await teardown_refusal(conn, resource_id)) is not None:
        raise refusal


async def _reclaim_core(
    conn: AsyncConnection, artifact_store: RetiredKeyBatchDeleter, system_id: UUID
) -> None:
    """Delete a torn-down System's files and objects; a failure must not reopen the System.

    The investigation-scoped uploaded rootfs (ADR-0441) is a base that sibling Systems may still
    boot, so only the reconciler sweeps reclaim it (ADR-0442).
    """
    try:
        await reclaim_system_core_after_provider_teardown(
            conn,
            artifact_store,
            system_id,
            reclaim_snapshot_ledger=False,
            reclaim_device_ledger=False,
            discharge_mutation_obligations=False,
        )
    except Exception:  # noqa: BLE001 - the teardown is already saved
        _log.warning("core reclaim after teardown of system %s failed", system_id, exc_info=True)


async def teardown_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
    artifact_store: RetiredKeyBatchDeleter,
    secret_registry: SecretRegistry,
    credential: SecretStr,
) -> str | None | Finalized:
    """Destroy the domain, reclaim console artifacts, and drive the System ``-> torn_down``.

    Snapshots, devices, the domain and its files are one recorded change (#3940), finished with the
    System, job and audit in one transaction. Every step may be repeated, so a retry repeats them
    all, unless the last attempt is already known to have completed.

    A terminal System (``torn_down`` or ``failed``) takes no state transition: its provider and
    core reclaim re-run idempotently and it keeps its state, so a teardown queued behind a
    provision that failed reclaims the leftovers instead of attempting the illegal
    ``failed -> tearing_down`` move (ADR-0435 amendment, #2908). A ``reprovisioning`` System may be
    torn down before or between the reprovision's two calls, which ends the reprovision (#3941).

    Any external-boot activation, restricting or completed, fails the job as a terminal
    ``conflict``: the authority still owns the host domain, and only the authority-marked teardown
    that ``systems.teardown`` enqueues may destroy it (ADR-0620, #2966). The one exception is a
    latest activation the stranded-activation settlement ended: both owners proved the domain is
    this worker's, so the ordinary teardown reclaims it (ADR-0816 amendment, #3551).
    """
    payload = load_payload(job, TeardownPayload)
    system_id = UUID(payload.system_id)
    async with before_call(conn, job, system_id):
        system = await SYSTEMS.get(conn, system_id)
        if system is None:
            return None
        await require_free(conn, system_id)
        await _refuse_unowned_teardown(conn, system)
        binding = await resolver.binding_for_system(
            conn, system_id, invocation=invocation_from_job(job)
        )
        set_provider_kind(binding.kind.value)
        recovery = await require_recoverable(conn, binding, job.kind, credential=credential)
        runtime = binding.runtime
        domain_name = runtime.system_handle(system.id, system.domain_name)
        change: Effect | UUID = system_id
        if not await teardown_completed(conn, system):
            if payload.past_host_id_change_v1 is None:
                await _refuse_teardown_elsewhere(conn, system)
            change = await begin(
                conn,
                job,
                system_id,
                domain_name,
                EffectOperation.TEARDOWN,
                local_endpoint=recovery.local_endpoint,
                credential=credential,
            )
            if system.state not in {SystemState.TEARING_DOWN, *TERMINAL_SYSTEM_STATES}:
                await SYSTEMS.update_state(conn, system_id, SystemState.TEARING_DOWN)

    async def torn_down() -> Job | None:
        if await settle_torn_down(conn, system_id):
            await audit_transition(
                conn,
                job,
                project=system.project,
                object_id=system_id,
                transition="tearing_down->torn_down",
                tool="systems.teardown",
            )
        return await complete_job(conn, job, str(system_id), credential=credential)

    if isinstance(change, Effect):
        try:
            await _destroy_guest(runtime, system_id, domain_name, recovery)
        except Exception as exc:
            if recovery.reply_lost(exc):
                raise ReturnUnsaved(change, None) from exc
            failure = describe_failure(job, exc, secret_registry)
            return await save_end(
                conn,
                job,
                change,
                EffectResult.PARTIAL,
                functools.partial(fail_job, conn, job, failure, credential=credential),
                credential=credential,
                failure=exc,
            )
    done = await save_end(
        conn, job, change, EffectResult.COMPLETED, torn_down, credential=credential
    )
    if done.job is not None:
        await _reclaim_core(conn, artifact_store, system_id)
    return done


def register_handlers(
    registry: HandlerRegistry,
    *,
    resolver: ProviderResolver,
    secret_registry: SecretRegistry,
    artifact_store: RetiredKeyBatchDeleter,
    external_boot: ExternalBootOperations,
    incarnation_credential: SecretStr,
    authority_system: AuthoritySystemWorkerPorts | None = None,
) -> None:
    """Bind the provision/teardown/reprovision/authorize_ssh_key/check_ssh_reachable handlers.

    ``external_boot`` is required rather than defaulted: a call site that omitted it would send an
    authority-marked job to ``teardown_handler``, which tears a System down. Making it required
    means that mistake is a ``TypeError`` at registration instead of a wrong operation against a
    live System.
    """

    async def provision(conn: AsyncConnection, job: Job) -> JobHandlerResult:
        if "authority_system_v1" in job.payload:
            if authority_system is None:
                raise CategorizedError(
                    "authority System route is not configured",
                    category=ErrorCategory.CONFIGURATION_ERROR,
                    terminal=True,
                )
            return await execute_authority_system_job(conn, job, ports=authority_system)
        return await provision_handler(
            conn,
            job,
            resolver=resolver,
            secret_registry=secret_registry,
            credential=incarnation_credential,
        )

    async def teardown(conn: AsyncConnection, job: Job) -> JobHandlerResult:
        if "authority_system_v1" in job.payload:
            if authority_system is None:
                raise CategorizedError(
                    "authority System route is not configured",
                    category=ErrorCategory.CONFIGURATION_ERROR,
                    terminal=True,
                )
            return await execute_authority_system_job(conn, job, ports=authority_system)
        return await teardown_handler(
            conn,
            job,
            resolver=resolver,
            artifact_store=artifact_store,
            secret_registry=secret_registry,
            credential=incarnation_credential,
        )

    registry.register(JobKind.PROVISION, provision)
    registry.register(
        JobKind.TEARDOWN,
        route_marked(
            external_boot,
            teardown,
        ),
    )
    registry.register(
        JobKind.REPROVISION,
        lambda conn, job: reprovision_handler(
            conn,
            job,
            resolver=resolver,
            secret_registry=secret_registry,
            credential=incarnation_credential,
        ),
    )
    registry.register(
        JobKind.SNAPSHOT,
        lambda conn, job: snapshot_handler(conn, job, resolver=resolver),
    )
    registry.register(
        JobKind.RESTORE,
        lambda conn, job: restore_handler(conn, job, resolver=resolver),
    )
    registry.register(
        JobKind.DELETE_SNAPSHOT,
        lambda conn, job: snapshot_delete_handler(conn, job, resolver=resolver),
    )
    registry.register(
        JobKind.AUTHORIZE_SSH_KEY,
        lambda conn, job: authorize_ssh_key_handler(
            conn,
            job,
            resolver=resolver,
            secret_registry=secret_registry,
            credential=incarnation_credential,
        ),
    )
    registry.register(
        JobKind.CHECK_SSH_REACHABLE,
        lambda conn, job: check_ssh_reachable_handler(
            conn, job, resolver=resolver, secret_registry=secret_registry
        ),
    )
