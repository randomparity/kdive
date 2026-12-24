"""Worker handlers for the `systems.*` plane."""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from kdive.db.external_boot_activations import ExternalBootActivationRepository
from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.remote_module_attempt_obligations import RemoteModuleAttemptObligationRepository
from kdive.db.repositories import (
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
from kdive.domain.lifecycle.rules import (
    PROVISION_SUPERSEDED_SYSTEM_STATES,
    TERMINAL_SYSTEM_STATES,
)
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.context import context_from_job as job_context_from_job
from kdive.jobs.context import invocation_from_job
from kdive.jobs.handlers.connectivity.ssh_authorize import authorize_ssh_key_handler
from kdive.jobs.handlers.connectivity.ssh_reachable import check_ssh_reachable_handler
from kdive.jobs.handlers.external_boot.operations import ExternalBootOperations
from kdive.jobs.handlers.external_boot.router import route_marked
from kdive.jobs.handlers.system_authority import (
    AuthoritySystemWorkerPorts,
    execute_authority_system_job,
)
from kdive.jobs.models import HandlerRegistry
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
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import ProviderRuntime, SystemHandleResolver
from kdive.providers.ports.lifecycle import DeviceHotplugger, Snapshotter
from kdive.providers.system_authority.protocol import AuthoritySystemResponseV1
from kdive.security import audit
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.security.secrets.system_bootstrap_key import (
    ensure_system_bootstrap_key,
)
from kdive.services.effects import require_free
from kdive.services.systems.reclaim import (
    RetiredKeyBatchDeleter,
    reclaim_system_core_after_provider_teardown,
)

_log = logging.getLogger(__name__)
_EXTERNAL_BOOT_ACTIVATIONS = ExternalBootActivationRepository()


class _ProviderLifecycleCall(Protocol):
    def __call__(
        self,
        system_id: UUID,
        profile: ProvisioningProfile,
        *,
        overlay_customizers: tuple[Callable[[str], None], ...],
        bootstrap_pubkey: str,
        job_id: UUID | None,
    ) -> str: ...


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


async def _finalize_provision_ready(
    conn: AsyncConnection,
    job: Job,
    system: System,
) -> None:
    # The investigation-scoped uploaded rootfs is committed at finalize
    # (investigations.complete_rootfs_upload), before any System provisions (ADR-0441 §3), so
    # provision only opens billing and audits the ready transition.
    await open_billing_interval(conn, system.allocation_id)
    await audit_transition(
        conn,
        job,
        project=system.project,
        object_id=system.id,
        transition="provisioning->ready",
        tool="systems.provision",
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
    devices_replaced: bool = False,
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
        job: Provision or teardown job whose authorization is audited.
        system_id: System to transition to ``failed``.
        project: Owning project written to the audit record.
        transition: Audit transition name for the failed operation.
        tool: Agent-facing tool name that initiated the operation.
        operation: Human-readable operation name used in fallback logs.
        category: The provider error's category — the System's own verdict, independent of
            whatever the job row later comes to say.
        devices_replaced: The failed operation already freed the System's hot-plugged device
            backing storage (reprovision), so its ``attached`` rows move to ``lost`` in the same
            transaction (ADR-0823).
    """
    try:
        async with conn.transaction():
            await SYSTEMS.update_state(conn, system_id, SystemState.FAILED)
            await record_system_failure_category(conn, system_id, category)
            if devices_replaced:
                await mark_attached_devices_lost(conn, system_id)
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


async def _commit_provision_result(
    conn: AsyncConnection,
    job: Job,
    system: System,
    domain_name: str,
) -> SystemState | None:
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system.id):
        current = await _locked_system_state(conn, system.id)
        if current is SystemState.PROVISIONING:
            await conn.execute(
                "UPDATE systems SET state = %s, domain_name = %s WHERE id = %s",
                (SystemState.READY.value, domain_name, system.id),
            )
            await _finalize_provision_ready(conn, job, system)
        return current


async def _commit_reprovision_result(
    conn: AsyncConnection,
    job: Job,
    system: System,
    profile: ProvisioningProfile,
    domain_name: str,
) -> SystemState | None:
    fingerprint = profile_digest(profile)
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system.id):
        current = await _locked_system_state(conn, system.id)
        if current is SystemState.REPROVISIONING:
            await conn.execute(
                "UPDATE systems SET state = %s, domain_name = %s, "
                "target_fingerprint = %s WHERE id = %s",
                (SystemState.READY.value, domain_name, fingerprint, system.id),
            )
            # The recreated qcow2 destroys the old libvirt snapshots; drop their ledger rows in
            # the same commit so a restore of a stale name is refused, not silently mismatched.
            await delete_snapshots_for_system(conn, system.id)
            await delete_devices_for_system(conn, system.id)
            await audit_transition(
                conn,
                job,
                project=system.project,
                object_id=system.id,
                transition="reprovisioning->ready",
                tool="systems.reprovision",
            )
        return current


async def _provider_lifecycle_call(
    provider_call: _ProviderLifecycleCall,
    system_id: UUID,
    profile: ProvisioningProfile,
    *,
    customizers: tuple[Callable[[str], None], ...],
    pubkey: str,
    job_id: UUID,
) -> str:
    """Run the provider's (re)provision off the event loop, naming the job that owns it.

    ``job_id`` is threaded rather than left to a contextvar (ADR-0522, #1740). It is not diagnostic
    context: local-libvirt writes it to a ``rootfs_fetch_leases`` row whose liveness the reclaim
    then tests, so a caller that fails to supply it silently unfences a multi-GiB download. An
    argument the type checker requires is the only form of that obligation a future call site
    cannot forget.
    """
    return await asyncio.to_thread(
        functools.partial(
            provider_call,
            system_id,
            profile,
            overlay_customizers=customizers,
            bootstrap_pubkey=pubkey,
            job_id=job_id,
        )
    )


async def _execute_system_lifecycle_call(
    conn: AsyncConnection,
    job: Job,
    system: System,
    runtime: ProviderRuntime,
    *,
    secret_registry: SecretRegistry,
    provider_call: _ProviderLifecycleCall,
    commit_result: Callable[
        [AsyncConnection, Job, System, ProvisioningProfile, str],
        Awaitable[SystemState | None],
    ],
    failure_transition: str,
    tool: str,
    operation: str,
    binding_kind: ResourceKind,
    devices_replaced: bool = False,
) -> str:
    profile = ProvisioningProfile.parse(system.provisioning_profile)
    customizers, pubkey = await _bootstrap_key_material(conn, system.id, runtime, secret_registry)
    try:
        domain_name = await _provider_lifecycle_call(
            provider_call,
            system.id,
            profile,
            customizers=customizers,
            pubkey=pubkey,
            job_id=job.id,
        )
    except CategorizedError as exc:
        await _record_system_failure(
            conn,
            job,
            system_id=system.id,
            project=system.project,
            transition=failure_transition,
            tool=tool,
            operation=operation,
            category=exc.category,
            devices_replaced=devices_replaced,
        )
        # The System is now terminally `failed`; dead-letter at once so a retry cannot mask it.
        exc.terminal = True
        raise
    current = await commit_result(conn, job, system, profile, domain_name)
    if current in PROVISION_SUPERSEDED_SYSTEM_STATES:
        await require_free(conn, system.id)
        await asyncio.to_thread(runtime.provisioner.teardown, domain_name)
        _log.info("%s of system %s superseded by teardown; domain reaped", operation, system.id)
    else:
        await _persist_local_resolved_cpu(conn, system, runtime, binding_kind)
    return str(system.id)


async def _persist_local_resolved_cpu(
    conn: AsyncConnection, system: System, runtime: ProviderRuntime, binding_kind: ResourceKind
) -> None:
    """Persist the local domain's live-verified resolved CPU at the READY boundary (ADR-0369).

    Local-libvirt only (remote keeps the ADR-0368 mint snapshot; fault-inject has no domain). Gated
    on the binding kind — not an ``isinstance`` on the concrete provisioner, which would cross the
    provider boundary (``read_resolved_cpu`` is on the ``Provisioner`` port; remote/fault return
    ``None``, so an unconditional write would clobber the remote snapshot with NULL). The read is
    best-effort (``read_resolved_cpu`` never raises) and runs off the event loop (a blocking libvirt
    call would starve the worker, cf. #583). The write is state-guarded to ``{PROVISIONING,
    READY}``, so a System that crashed / was reaped between the READY transition and this write
    takes a no-op rather than a stale value.
    """
    if binding_kind is not ResourceKind.LOCAL_LIBVIRT:
        return
    resolved = await asyncio.to_thread(runtime.provisioner.read_resolved_cpu, system.id)
    async with conn.transaction():
        await SYSTEMS.set_json_column(
            conn,
            system.id,
            "resolved_cpu",
            resolved,
            allowed_states=frozenset({SystemState.PROVISIONING, SystemState.READY}),
        )


async def provision_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
    secret_registry: SecretRegistry | None = None,
) -> str | None:
    """Define+start the tagged domain and drive the System ``provisioning -> ready``."""
    system_id = UUID(load_payload(job, SystemPayload).system_id)
    system = await SYSTEMS.get(conn, system_id)
    if system is None:
        raise CategorizedError(
            "provision target system is gone",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"system_id": str(system_id)},
        )
    await require_free(conn, system_id)
    binding = await resolver.binding_for_system(
        conn, system_id, invocation=invocation_from_job(job)
    )
    set_provider_kind(binding.kind.value)
    runtime = binding.runtime
    provisioner = runtime.provisioner
    if system.state is not SystemState.PROVISIONING:
        if system.state in PROVISION_SUPERSEDED_SYSTEM_STATES:
            await asyncio.to_thread(
                provisioner.teardown, runtime.system_handle(system.id, system.domain_name)
            )
        return str(system_id)
    secret_registry = secret_registry or SecretRegistry()

    async def _commit(
        conn: AsyncConnection,
        job: Job,
        system: System,
        _profile: ProvisioningProfile,
        domain_name: str,
    ) -> SystemState | None:
        return await _commit_provision_result(conn, job, system, domain_name)

    return await _execute_system_lifecycle_call(
        conn,
        job,
        system,
        runtime,
        secret_registry=secret_registry,
        provider_call=provisioner.provision,
        commit_result=_commit,
        failure_transition="provisioning->failed",
        tool="systems.provision",
        operation="provision",
        binding_kind=binding.kind,
    )


async def reprovision_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
    secret_registry: SecretRegistry | None = None,
) -> str | None:
    """Apply the new profile in place and drive ``reprovisioning -> ready`` or failed."""
    system_id = UUID(load_payload(job, ReprovisionPayload).system_id)
    system = await SYSTEMS.get(conn, system_id)
    if system is None:
        raise CategorizedError(
            "reprovision target system is gone",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"system_id": str(system_id)},
        )
    await require_free(conn, system_id)
    binding = await resolver.binding_for_system(
        conn, system_id, invocation=invocation_from_job(job)
    )
    set_provider_kind(binding.kind.value)
    runtime = binding.runtime
    provisioner = runtime.provisioner
    if system.state is not SystemState.REPROVISIONING:
        return str(system_id)
    secret_registry = secret_registry or SecretRegistry()
    # The recreated domain has none of the hot-plugged devices; free their backing storage first.
    if runtime.device_hotplug is not None:
        await _best_effort_release_all(
            runtime.device_hotplug.release_all,
            system_id,
            runtime.system_handle(system.id, system.domain_name),
            "device",
        )
    return await _execute_system_lifecycle_call(
        conn,
        job,
        system,
        runtime,
        secret_registry=secret_registry,
        provider_call=provisioner.reprovision,
        commit_result=_commit_reprovision_result,
        failure_transition="reprovisioning->failed",
        tool="systems.reprovision",
        operation="reprovision",
        binding_kind=binding.kind,
        devices_replaced=True,
    )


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


async def restore_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
) -> str | None:
    """Revert the domain and drive ``restoring -> ready|paused`` (or ``failed`` on error)."""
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
    snapshotter, system_handle = await _snapshot_ports(
        conn, resolver, system_id, invocation=invocation_from_job(job)
    )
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
    release_all: Callable[[str], None] | None, system_id: UUID, domain_name: str, what: str
) -> None:
    """Run a provider ``release_all`` off the loop; a provider fault never blocks the caller."""
    if release_all is None:
        return
    try:
        await asyncio.to_thread(release_all, domain_name)
    except CategorizedError:
        _log.warning(
            "best-effort %s release_all for system %s failed; continuing",
            what,
            system_id,
            exc_info=True,
        )


async def _reclaim_snapshots(
    conn: AsyncConnection, snapshotter: Snapshotter | None, system_id: UUID, domain_name: str
) -> None:
    """Free a System's snapshots at teardown: provider data, then ledger rows (ADR-0378).

    ``delete_all`` is best-effort — the ``undefine`` metadata flag already lets a snapshotted
    domain tear down, and the internal snapshot data is freed with the overlay qcow2 this teardown
    reclaims — so a provider snapshot fault never blocks teardown. A provider that does not support
    snapshots (``snapshot is None``) skips it. The ledger rows are then deleted so a torn-down
    System reports no snapshots.
    """
    await _best_effort_release_all(
        None if snapshotter is None else snapshotter.delete_all, system_id, domain_name, "snapshot"
    )
    async with conn.transaction():
        await delete_snapshots_for_system(conn, system_id)


async def _reclaim_devices(
    conn: AsyncConnection, hotplugger: DeviceHotplugger | None, system_id: UUID, domain_name: str
) -> None:
    """Free a System's hot-plugged devices at teardown: provider devices, then ledger rows.

    ``release_all`` is best-effort: a provider fault must not strand a teardown, and teardown is
    exempt from the plug/un-plug exclusion so a stuck job cannot block reclaim (ADR-0823). The
    ledger rows go either way, so a torn-down System reports no devices.
    """
    await _best_effort_release_all(
        None if hotplugger is None else hotplugger.release_all, system_id, domain_name, "device"
    )
    async with conn.transaction():
        await delete_devices_for_system(conn, system_id)


async def _finalize_teardown(
    conn: AsyncConnection,
    job: Job,
    system_id: UUID,
) -> None:
    """Publish the terminal System state with its worker mutation discharge."""
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        current = await SYSTEMS.get(conn, system_id)
        if current is None or current.state is not SystemState.TEARING_DOWN:
            return
        obligations = RemoteModuleAttemptObligationRepository()
        await obligations.worker_discharge_system_mutation_obligations(conn, system_id)
        await SYSTEMS.update_state(conn, system_id, SystemState.TORN_DOWN)
        await audit_transition(
            conn,
            job,
            project=current.project,
            object_id=system_id,
            transition="tearing_down->torn_down",
            tool="systems.teardown",
        )


async def teardown_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
    artifact_store: RetiredKeyBatchDeleter,
) -> str | None:
    """Destroy the domain, reclaim console artifacts, and drive the System ``-> torn_down``.

    A terminal System (``torn_down`` or ``failed``) takes no state transition: its provider and
    core reclaim re-run idempotently and it keeps its state, so a teardown queued behind a
    provision that failed reclaims the leftovers instead of attempting the illegal
    ``failed -> tearing_down`` move (ADR-0435 amendment, #2908). A ``reprovisioning`` System has
    no teardown edge either, so a teardown that races a reprovision fails once as a terminal
    ``conflict`` rather than burning attempts; ``systems.teardown`` re-runs it after the
    reprovision settles (#2928). Any external-boot activation, restricting or completed, refuses
    the same way: the authority still owns the host domain, and only the authority-marked teardown
    that ``systems.teardown`` enqueues may destroy it (ADR-0620, #2966). The one exception is a
    latest activation the stranded-activation settlement ended: both owners proved the domain is
    this worker's, so the ordinary teardown reclaims it (ADR-0816 amendment, #3551).
    """
    system_id = UUID(load_payload(job, TeardownPayload).system_id)
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        system = await SYSTEMS.get(conn, system_id)
        if system is None:
            return None
        await require_free(conn, system_id)
        activation = await _EXTERNAL_BOOT_ACTIVATIONS.get_latest_for_system(conn, system_id)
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
        if system.state is SystemState.REPROVISIONING:
            raise CategorizedError(
                "teardown refused: the System is mid-reprovision and has no teardown transition; "
                "re-run systems.teardown once it is ready or failed",
                category=ErrorCategory.CONFLICT,
                details={"current_status": system.state.value},
                terminal=True,
            )
        if system.state not in {SystemState.TEARING_DOWN, *TERMINAL_SYSTEM_STATES}:
            await SYSTEMS.update_state(conn, system_id, SystemState.TEARING_DOWN)
    binding = await resolver.binding_for_system(
        conn, system_id, invocation=invocation_from_job(job)
    )
    set_provider_kind(binding.kind.value)
    provisioner = binding.runtime.provisioner
    domain_name = binding.runtime.system_handle(system.id, system.domain_name)
    await _reclaim_snapshots(conn, binding.runtime.snapshot, system_id, domain_name)
    await _reclaim_devices(conn, binding.runtime.device_hotplug, system_id, domain_name)
    await asyncio.to_thread(provisioner.teardown, domain_name)
    await _finalize_teardown(conn, job, system_id)
    # Provider teardown and the terminal/discharge transaction completed, so a cancellation or
    # failure during core cleanup cannot expose a terminal System with retained mutations.
    # The investigation-scoped uploaded rootfs (ADR-0441) is a SHARED, investigation-owned base
    # reused across Systems, so teardown no longer reclaims it — the object + staged file + row are
    # reclaimed by the close-driven/TTL reconciler sweeps under the overlay-absence liveness gate
    # (sweep_investigation_rootfs_reclaim / sweep_expired_investigation_rootfs_reclaim), which
    # enqueue the reclaim_investigation_rootfs job that performs the reclaim (ADR-0442). A
    # per-System teardown delete would drop a base a sibling System still boots.
    # Host-filesystem reclaim (ADR-0385): capture_traffic pcaps are written to local disk by QEMU
    # under pcap_dir(system_id), not the object store, so they are removed here rather than through
    # the object-store _reclaim_* helpers. rmtree ignore_errors makes it best-effort on its own, so
    # an object-store reclaim failure below cannot skip it (and vice versa).
    await reclaim_system_core_after_provider_teardown(
        conn,
        artifact_store,
        system_id,
        reclaim_snapshot_ledger=False,
        reclaim_device_ledger=False,
        discharge_mutation_obligations=False,
    )
    return str(system_id)


def register_handlers(
    registry: HandlerRegistry,
    *,
    resolver: ProviderResolver,
    secret_registry: SecretRegistry,
    artifact_store: RetiredKeyBatchDeleter,
    external_boot: ExternalBootOperations,
    authority_system: AuthoritySystemWorkerPorts | None = None,
) -> None:
    """Bind the provision/teardown/reprovision/authorize_ssh_key/check_ssh_reachable handlers.

    ``external_boot`` is required rather than defaulted: a call site that omitted it would send an
    authority-marked job to ``teardown_handler``, which tears a System down. Making it required
    means that mistake is a ``TypeError`` at registration instead of a wrong operation against a
    live System.
    """

    async def provision(conn: AsyncConnection, job: Job) -> str | None | AuthoritySystemResponseV1:
        if "authority_system_v1" in job.payload:
            if authority_system is None:
                raise CategorizedError(
                    "authority System route is not configured",
                    category=ErrorCategory.CONFIGURATION_ERROR,
                    terminal=True,
                )
            return await execute_authority_system_job(conn, job, ports=authority_system)
        return await provision_handler(
            conn, job, resolver=resolver, secret_registry=secret_registry
        )

    async def teardown(conn: AsyncConnection, job: Job) -> str | None | AuthoritySystemResponseV1:
        if "authority_system_v1" in job.payload:
            if authority_system is None:
                raise CategorizedError(
                    "authority System route is not configured",
                    category=ErrorCategory.CONFIGURATION_ERROR,
                    terminal=True,
                )
            return await execute_authority_system_job(conn, job, ports=authority_system)
        return await teardown_handler(conn, job, resolver=resolver, artifact_store=artifact_store)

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
            conn, job, resolver=resolver, secret_registry=secret_registry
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
            conn, job, resolver=resolver, secret_registry=secret_registry
        ),
    )
    registry.register(
        JobKind.CHECK_SSH_REACHABLE,
        lambda conn, job: check_ssh_reachable_handler(
            conn, job, resolver=resolver, secret_registry=secret_registry
        ),
    )
