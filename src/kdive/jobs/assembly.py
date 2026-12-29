"""Worker job handler registry assembly."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from opentelemetry import metrics
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

import kdive.config as config
from kdive.assembly import ProcessAssembly, build_process_assembly
from kdive.config.core_settings import BUILD_WORKSPACE
from kdive.domain.operations.jobs import JobKind
from kdive.jobs.authority_sender import AuthorityRequestSender
from kdive.jobs.capture_operations.launcher import GatedCaptureLauncher
from kdive.jobs.capture_operations.supervisor import CaptureOperationSupervisor
from kdive.jobs.external_boot_authority_client import (
    AuthoritySystemSenderFactory,
    ExternalBootClientFactory,
    authority_system_sender_factory,
    external_boot_client_factory,
)
from kdive.jobs.handlers import (
    devices,
    diagnostics,
    external_boot,
    image_build,
    module_volume_reaping,
    systems,
)
from kdive.jobs.handlers.artifacts import rootfs_reclaim, vmcore
from kdive.jobs.handlers.console import console_rotate
from kdive.jobs.handlers.console.capture_telemetry import CaptureTelemetry
from kdive.jobs.handlers.control import capture_traffic, control, diagnostic_sysrq, watch_for_crash
from kdive.jobs.handlers.external_boot import orphan, stranded
from kdive.jobs.handlers.runs import registrar as runs
from kdive.jobs.handlers.system_authority import AuthoritySystemWorkerPorts
from kdive.jobs.models import HandlerRegistry
from kdive.providers.assembly.diagnostics import diagnostic_provider_contributions
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.external_boot_authority.local_client import (
    LocalAuthorityBinding,
    _AuthorityUnixTransport,
    local_authority_binding,
)
from kdive.providers.external_boot_authority.network_client import (
    _AuthorityNetworkTransport,
    _resolve_tls_material,
)
from kdive.providers.infra.reaping import ModuleVolumeReaper
from kdive.providers.remote_libvirt.config import RemoteAuthorityBinding
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.security.secrets.secrets import SecretBackend, secret_backend_from_env
from kdive.store.assembly import ObjectStoreAssembly


@dataclass(frozen=True, slots=True)
class WorkerHandlerAssembly:
    """Provider/env ports assembled once for worker handler registration."""

    resolver: ProviderResolver
    incarnation_credential: SecretStr
    secret_registry: SecretRegistry
    object_stores: ObjectStoreAssembly
    capture_supervisor: CaptureOperationSupervisor
    worker_check_builders: diagnostics.WorkerCheckBuilders
    module_volume_reaper: ModuleVolumeReaper
    pool: AsyncConnectionPool | None = None
    external_boot_client_factory: ExternalBootClientFactory | None = None
    authority_system_sender_factory: AuthoritySystemSenderFactory | None = None


def authority_sender_factory(
    secret_backend: SecretBackend, borrow: Callable[[], SecretStr]
) -> Callable[[RemoteAuthorityBinding], AuthorityRequestSender]:
    """Capture the selected binding and existing owners; resolve no authority material."""

    def build(binding: RemoteAuthorityBinding) -> AuthorityRequestSender:
        return AuthorityRequestSender(
            lambda: _AuthorityNetworkTransport(
                binding, _resolve_tls_material(binding, secret_backend)
            ),
            borrow,
        )

    return build


def local_authority_sender_factory(
    secret_backend: SecretBackend,
    borrow: Callable[[], SecretStr],
    *,
    binding: LocalAuthorityBinding | None = None,
) -> AuthorityRequestSender | None:
    """Build the configured worker-local sender without accepting a caller route."""
    binding = binding if binding is not None else local_authority_binding()
    if binding is None:
        return None
    return AuthorityRequestSender(
        lambda: _AuthorityUnixTransport(binding, _resolve_tls_material(binding, secret_backend)),
        borrow,
    )


def build_worker_handler_assembly(
    *,
    process_assembly: ProcessAssembly,
    incarnation_credential: SecretStr,
    pool: AsyncConnectionPool | None = None,
) -> WorkerHandlerAssembly:
    """Derive worker handler ports from one completed process assembly."""
    stores = process_assembly.object_stores
    composition = process_assembly.providers
    # The closure reads the completed assembly only at request encoding, never a copied SecretStr.
    sender_factory = authority_sender_factory(
        secret_backend_from_env(registry=composition.secret_registry),
        lambda: assembly.incarnation_credential,
    )
    local_sender = local_authority_sender_factory(
        secret_backend_from_env(registry=composition.secret_registry),
        lambda: assembly.incarnation_credential,
    )
    resolver = composition.build_provider_resolver(
        authority_sender_factory=sender_factory, local_authority_sender=local_sender
    )
    supervisor = CaptureOperationSupervisor(
        launcher=GatedCaptureLauncher(
            runtime_root=Path(config.require(BUILD_WORKSPACE)) / "capture-operations"
        ),
        credential=incarnation_credential,
        pool=pool,
    )
    assembly = WorkerHandlerAssembly(
        resolver=resolver,
        incarnation_credential=incarnation_credential,
        secret_registry=composition.secret_registry,
        object_stores=stores,
        capture_supervisor=supervisor,
        worker_check_builders={
            contribution.provider: contribution.worker_checks
            for contribution in diagnostic_provider_contributions(sender_factory)
            if contribution.enabled()
        },
        module_volume_reaper=composition.build_worker_module_volume_reaper(
            authority_sender_factory=sender_factory
        ),
        pool=pool,
        external_boot_client_factory=external_boot_client_factory(),
        authority_system_sender_factory=authority_system_sender_factory(),
    )
    return assembly


def build_production_worker_handler_assembly(
    *,
    secret_registry: SecretRegistry,
    incarnation_credential: SecretStr,
    pool: AsyncConnectionPool | None = None,
) -> WorkerHandlerAssembly:
    """Build the production process graph and derive worker handler ports from it."""
    return build_worker_handler_assembly(
        process_assembly=build_process_assembly(secret_registry),
        incarnation_credential=incarnation_credential,
        pool=pool,
    )


def build_handler_registry(assembly: WorkerHandlerAssembly) -> HandlerRegistry:
    """Build the worker's registry from one completed handler assembly."""
    registry = HandlerRegistry()
    register_all_handlers(registry, assembly)
    return registry


def build_production_handler_registry(
    *,
    secret_registry: SecretRegistry,
    incarnation_credential: SecretStr,
    pool: AsyncConnectionPool | None = None,
) -> HandlerRegistry:
    """Build the production handler assembly and register it."""
    return build_handler_registry(
        build_production_worker_handler_assembly(
            secret_registry=secret_registry,
            incarnation_credential=incarnation_credential,
            pool=pool,
        )
    )


def register_all_handlers(registry: HandlerRegistry, assembly: WorkerHandlerAssembly) -> None:
    """Register every active worker handler using the process assembly ports."""
    # One operations registry, passed to both registrars. Building two would let a marked boot and
    # a marked teardown resolve to different handler sets; passing it as a required keyword means
    # a registrar that forgot it fails at registration rather than running the wrong operation.
    operations = external_boot.build_operations(
        external_boot.ExternalBootHandlerPorts(
            resolver=assembly.resolver,
            incarnation_credential=assembly.incarnation_credential,
            secret_registry=assembly.secret_registry,
            artifact_store=assembly.object_stores.store,
            pool=assembly.pool,
            authority_client_factory=assembly.external_boot_client_factory,
        )
    )
    orphan.register_handlers(
        registry,
        resolver=assembly.resolver,
    )
    stranded.register_handlers(
        registry,
        resolver=assembly.resolver,
        incarnation_credential=assembly.incarnation_credential,
    )
    systems.register_handlers(
        registry,
        resolver=assembly.resolver,
        secret_registry=assembly.secret_registry,
        artifact_store=assembly.object_stores.store,
        external_boot=operations,
        incarnation_credential=assembly.incarnation_credential,
        authority_system=AuthoritySystemWorkerPorts(
            resolver=assembly.resolver,
            incarnation_credential=assembly.incarnation_credential,
            secret_registry=assembly.secret_registry,
            sender_factory=assembly.authority_system_sender_factory,
            artifact_store=assembly.object_stores.store,
        ),
    )
    runs.register_handlers(
        registry,
        ports=runs.RunHandlerPorts(
            resolver=assembly.resolver,
            incarnation_credential=assembly.incarnation_credential,
            secret_registry=assembly.secret_registry,
            artifact_store=assembly.object_stores.store,
        ),
        external_boot=operations,
    )
    console_rotate.register_handlers(
        registry,
        incarnation_credential=assembly.incarnation_credential,
        secret_registry=assembly.secret_registry,
        artifact_store=assembly.object_stores.store,
    )
    control.register_handlers(
        registry,
        resolver=assembly.resolver,
        secret_registry=assembly.secret_registry,
        incarnation_credential=assembly.incarnation_credential,
    )

    diagnostic_sysrq.register_handlers(
        registry,
        resolver=assembly.resolver,
        secret_registry=assembly.secret_registry,
        incarnation_credential=assembly.incarnation_credential,
        artifact_store=assembly.object_stores.store,
    )

    capture_traffic.register_handlers(
        registry,
        resolver=assembly.resolver,
        artifact_store=assembly.object_stores.store,
        supervisor=assembly.capture_supervisor,
    )

    watch_for_crash.register_handlers(
        registry,
        resolver=assembly.resolver,
        secret_registry=assembly.secret_registry,
    )
    vmcore.register_handlers(
        registry,
        resolver=assembly.resolver,
        artifact_store=assembly.object_stores.store,
        secret_registry=assembly.secret_registry,
        incarnation_credential=assembly.incarnation_credential,
        telemetry=CaptureTelemetry(meter=metrics.get_meter("kdive.worker")),
    )
    image_build.register_handlers(
        registry,
        resolver=assembly.resolver,
        store=assembly.object_stores.store,
    )

    rootfs_reclaim.register_handlers(registry, artifact_store=assembly.object_stores.store)
    diagnostics.register_handlers(
        registry,
        worker_check_builders=assembly.worker_check_builders,
    )
    devices.register_handlers(
        registry,
        resolver=assembly.resolver,
        secret_registry=assembly.secret_registry,
        incarnation_credential=assembly.incarnation_credential,
    )
    registry.register(
        JobKind.REMOTE_MODULE_VOLUME_REAP,
        lambda conn, job: module_volume_reaping.remote_module_volume_reap_handler(
            conn, job, reaper=assembly.module_volume_reaper
        ),
    )
