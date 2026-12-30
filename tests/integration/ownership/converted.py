"""Run a recorded change with real workers, whose calls the test ends when it chooses (#3940)."""

from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any, cast
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.db.remote_module_attempt_obligations import (
    ModuleAttempt,
    RemoteModuleAttemptObligationRepository,
)
from kdive.db.repositories import JOBS
from kdive.domain.capacity.state import RunState
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.operations.jobs import Job, JobKind, PowerAction
from kdive.domain.operations.sysrq import SysRqCommand
from kdive.jobs import queue
from kdive.jobs.handlers import systems
from kdive.jobs.handlers.artifacts import vmcore
from kdive.jobs.handlers.control import control, diagnostic_sysrq
from kdive.jobs.handlers.external_boot.operations import ExternalBootOperations
from kdive.jobs.handlers.runs import registrar as runs
from kdive.jobs.models import HandlerRegistry
from kdive.jobs.payloads import (
    Authorizing,
    ReprovisionPayload,
    SystemPayload,
    TeardownPayload,
)
from kdive.jobs.worker import DEFAULT_WORKER_CONFIG, Worker, WorkerConfig
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools import jobs as jobs_tools
from kdive.mcp.tools.lifecycle.control.registrar import (
    diagnostic_sysrq_system,
    force_crash_system,
    power_system,
)
from kdive.mcp.tools.lifecycle.runs.steps import install_run
from kdive.mcp.tools.lifecycle.systems import admin, ssh_access
from kdive.mcp.tools.lifecycle.vmcore.handlers import VmcoreHandlers
from kdive.mcp.tools.ops.security import breakglass
from kdive.profiles.provisioning import ProvisioningProfile, profile_digest
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.guest import BootScript, FakeGuest
from kdive.providers.fault_inject.inventory import FaultInjectInventory, FaultInjectReaper
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.fault_inject.work import FaultInjectWork
from kdive.reconciler.loop import reconcile_once
from kdive.security.authz.rbac import PlatformRole, Role
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.security.secrets.system_bootstrap_key import ensure_system_bootstrap_key
from kdive.services.effects import EffectOperation
from kdive.store.assembly import UNCONFIGURED_OBJECT_STORE
from kdive.store.objectstore import ObjectStore
from tests.integration.conftest import open_pool, request_context
from tests.integration.ownership.resources import seed_system
from tests.integration.ownership.workers import SPAWN
from tests.mcp.lifecycle.runs_support import seed_investigation_build
from tests.reconcile_helpers import make_reconcile_config
from tests.reconciler.conftest import seed_run
from tests.support.effects import (
    add_incarnation,
    end_incarnation,
    local_binding,
    save_crash_request,
)
from tests.support.object_store import CreateOnlyStore
from tests.support.worker_fence import incarnation_credential, register_worker

AUTH = Authorizing(principal="user-1", agent_session="s", project="proj")
AGENT_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5 agent@host"
# The changes of the test's job, without the crash that a capture scene starts from.
_CHANGES = "SELECT result, closed_at FROM effects WHERE id IS DISTINCT FROM %s ORDER BY begun_at"
SHORT_LEASE = WorkerConfig(
    lease=timedelta(seconds=2), heartbeat_interval=timedelta(milliseconds=100)
)


class _Endpoint:
    """Disclose the SSH endpoint of the test's guests, which the fake provider does not have."""

    def __init__(self, port: int) -> None:
        self._port = port

    def recorded_ssh_endpoint(self, _system: str, **_kwargs: Any) -> tuple[str, int]:
        return "127.0.0.1", self._port


def _shared_inventory(domains: Any, guests: Any) -> FaultInjectInventory:
    inventory = FaultInjectInventory()
    inventory._domains, inventory._guests = domains, guests
    return inventory


def _resolver(
    domains: Any,
    guests: Any,
    accepted: Any,
    *,
    delayed: bool,
    stalls: bool = False,
    ssh_port: int | None = None,
    store: ObjectStore = UNCONFIGURED_OBJECT_STORE,
) -> ProviderResolver:
    inventory = _shared_inventory(domains, guests)
    work = FaultInjectWork(
        inventory, accepted=accepted, delayed=delayed, stalls=stalls, store=store
    )
    runtime = build_runtime(
        inventory=inventory, work=work, invocation=ProviderInvocation.synchronous()
    )
    if ssh_port is not None:
        runtime = replace(runtime, connector=cast(Any, _Endpoint(ssh_port)), binding=None)
    # A test may give the resource the kind that has a rule of its own.
    kinds = (ResourceKind.FAULT_INJECT, ResourceKind.LOCAL_LIBVIRT)
    return ProviderResolver(dict.fromkeys(kinds, runtime))


async def run_worker(
    dsn: str,
    name: str,
    lane: str,
    resolver: ProviderResolver,
    config: WorkerConfig,
    store: ObjectStore,
) -> Job | None:
    """Run one registered worker, as its own database role, for one job."""
    registry, secrets, credential = (
        HandlerRegistry(),
        SecretRegistry(),
        incarnation_credential(name),
    )
    systems.register_handlers(
        registry,
        resolver=resolver,
        secret_registry=secrets,
        artifact_store=store,
        external_boot=ExternalBootOperations(),
        incarnation_credential=credential,
    )
    runs.register_handlers(
        registry,
        ports=runs.RunHandlerPorts(
            resolver=resolver,
            incarnation_credential=credential,
            secret_registry=secrets,
            artifact_store=store,
        ),
        external_boot=ExternalBootOperations(),
    )
    control.register_handlers(
        registry, resolver=resolver, secret_registry=secrets, incarnation_credential=credential
    )
    diagnostic_sysrq.register_handlers(
        registry,
        resolver=resolver,
        secret_registry=secrets,
        artifact_store=store,
        incarnation_credential=credential,
    )
    vmcore.register_handlers(
        registry,
        resolver=resolver,
        artifact_store=store,
        secret_registry=secrets,
        incarnation_credential=credential,
    )
    async with AsyncConnectionPool(
        dsn, min_size=0, max_size=8, open=False, check=AsyncConnectionPool.check_connection
    ) as pool:
        worker = Worker(
            pool,
            registry,
            worker_id=name,
            incarnation_credential=credential,
            secret_registry=secrets,
            config=config,
        )
        return await worker.run_once(lane)


def _child(
    dsn: str,
    name: str,
    lane: str,
    domains: Any,
    guests: Any,
    accepted: Any,
    ssh_port: int | None,
) -> None:
    os.setsid()  # as its service does, so that a kill ends the programs that it started too
    resolver = _resolver(domains, guests, accepted, delayed=True, ssh_port=ssh_port)
    asyncio.run(run_worker(dsn, name, lane, resolver, SHORT_LEASE, CreateOnlyStore().port()))


@dataclass
class Scene:
    """One System with one queued job, and the calls that the provider accepted for it."""

    operation: JobKind
    owner: psycopg.AsyncConnection
    pool: AsyncConnectionPool
    dsn: Callable[[str], str]
    system: UUID
    job: Job
    domains: Any
    guests: Any
    accepted: Any
    duty: ModuleAttempt | None
    ssh_port: int | None = None
    seeded: UUID | None = None  # the crash change that a capture scene starts from
    names: list[str] = field(default_factory=list)
    store: CreateOnlyStore = field(default_factory=CreateOnlyStore)
    bucket: ObjectStore | None = None

    def object_store(self) -> ObjectStore:
        """Return the store of the workers: ``bucket``, which the reconciler cleans too, if set."""
        return self.store.port() if self.bucket is None else self.bucket

    def resolver(self, *, delayed: bool = False) -> ProviderResolver:
        return _resolver(
            self.domains,
            self.guests,
            self.accepted,
            delayed=delayed,
            ssh_port=self.ssh_port,
            store=self.object_store(),
        )

    def script_boot(self, script: BootScript) -> None:
        """Say what the later boots of the guest do."""
        inventory = _shared_inventory(self.domains, self.guests)
        inventory.script_boot(domain_name(self.system), script)

    async def register(self) -> str:
        name = f"worker-{len(self.names)}-{uuid4()}"
        await register_worker(self.owner, name)
        self.names.append(name)
        return name

    async def work(
        self, *, delayed: bool = False, renew: bool = True, lane: str | None = None
    ) -> Job | None:
        """Run a new worker for one job of this System; return what it claimed."""
        resolver = self.resolver(delayed=delayed)
        args = (
            self.dsn("kdive_worker"),
            await self.register(),
            lane or self.job.dispatch_lane,
            resolver,
        )
        if renew:
            return await run_worker(*args, DEFAULT_WORKER_CONFIG, self.object_store())

        async def lost(*_args: Any, **_kwargs: Any) -> bool:
            return False

        with patch.object(queue, "heartbeat", lost):
            return await run_worker(*args, SHORT_LEASE, self.object_store())

    async def called(self) -> None:
        """Wait until the provider has accepted a call that is still running."""
        async with asyncio.timeout(30):
            while not any(work.found is None for work in self.accepted.values()):
                await asyncio.sleep(0.01)

    async def reached(self, call: EffectOperation) -> None:
        """Wait until a reprovision is making ``call``, ending the call before it."""
        await self.called()
        if call is EffectOperation.PROVISION:
            self.end_call()
            await self.called()

    async def kill_worker_during_the_call(self, call: EffectOperation | None = None) -> str:
        name = await self.register()
        with worker_process(self, name) as child:
            await (self.called() if call is None else self.reached(call))
            kill_service(child)
        return name

    def end_call(self, *, steps: int | None = None, lost: bool = False) -> None:
        inventory = _shared_inventory(self.domains, self.guests)
        (change,) = [work.change for work in self.accepted.values() if work.found is None]
        work = FaultInjectWork(inventory, accepted=self.accepted, store=self.object_store())
        work.finish(change, steps=steps, lost=lost)

    async def request_key(self, principal: str = "user-1", *, key: str = AGENT_KEY) -> Job:
        """Ask for a key change, by default the first one again; return its job."""
        return await _request_key(self.pool, self.system, self.resolver(), principal, key)

    async def ask_for_key(self, key: str) -> ToolResponse:
        return await _ask_for_key(self.pool, self.system, self.resolver(), "user-1", key)

    async def request_teardown(self, *, force: bool = False) -> str:
        """Ask for the teardown as an administrator does; return its job."""
        if force:
            response = await breakglass.force_teardown(
                self.pool,
                replace(request_context(), platform_roles=frozenset({PlatformRole.PLATFORM_ADMIN})),
                system_id=str(self.system),
                reason="stuck",
                resolver=ProviderResolver({}),
            )
        else:
            response = await admin.teardown_system(
                self.pool,
                request_context(Role.ADMIN),
                str(self.system),
                resolver=ProviderResolver({}),
            )
        assert response.status == "queued", response
        return response.object_id

    async def restart_teardown(self, *, force: bool = False) -> None:
        assert await self.request_teardown(force=force) == str(self.job.id)

    async def witness_end(self, name: str) -> None:
        await end_incarnation(self.owner, name)

    async def reboot(self) -> None:
        boot = f"boot-{uuid4()}"
        await add_incarnation(self.owner, f"after-{boot}", local_binding(boot_id=boot))

    async def lose_call(self) -> None:
        """End the job's next call so that nobody can tell what it did."""
        killed = await self.kill_worker_during_the_call()
        self.end_call(steps=0)
        self.accepted.clear()  # the provider kept no record
        await self.witness_end(killed)
        await self.reboot()
        await self.reconcile()
        change = (await self.rows("SELECT result FROM effects ORDER BY begun_at"))[-1]
        assert change["result"] == "unknown"

    async def lease_expired(self) -> None:
        await self.owner.execute(
            "SELECT pg_sleep(GREATEST(0, EXTRACT(EPOCH FROM lease_expires_at - "
            "clock_timestamp()) + 0.01)) FROM jobs WHERE id = %s",
            (self.job.id,),
        )

    async def reconcile(self, seen: Callable[[FaultInjectInventory], None] | None = None) -> None:
        """Run one whole reconciler pass, as its own database role.

        ``seen`` may change what the hosts report before they are asked; the pass then also stores
        their IDs, as the periodic one does.
        """
        resolver = self.resolver()
        inventory = _shared_inventory(self.domains, self.guests)
        inventory.place(domain_name(self.system), "ownership")
        if seen is not None:
            seen(inventory)
        stores = {} if self.bucket is None else {"upload_store": self.bucket}
        async with AsyncConnectionPool(self.dsn("kdive_reconciler"), min_size=1) as pool:
            report = await reconcile_once(
                pool,
                FaultInjectReaper(inventory),
                config=make_reconcile_config(
                    provider_resolver=resolver, records_host_ids=seen is not None, **stores
                ),
            )
        assert report.failures == ()
        # A pass also queues this host-wide sweep, which concerns no System here.
        await self.owner.execute(
            "DELETE FROM jobs WHERE kind = %s", (JobKind.REMOTE_MODULE_VOLUME_REAP.value,)
        )

    async def rows(self, query: Any, *params: Any) -> list[dict[str, Any]]:
        async with self.owner.cursor(row_factory=dict_row) as cur:
            await cur.execute(query, params)
            return await cur.fetchall()

    async def block_host(self, block: str, *, accepted: bool = True) -> None:
        """Close the System's host because of its KDIVE host ID."""
        await self.owner.execute(
            "UPDATE resources SET host_block = %s, "
            "accepted_host_id = CASE WHEN %s THEN accepted_host_id END WHERE name = 'ownership'",
            (block, accepted),
        )

    async def expect(
        self, *, job: str, system: str, results: list[str | None], calls: int, domain: bool
    ) -> None:
        """Compare the saved state with what the provider itself did."""
        (row,) = await self.rows(
            "SELECT j.state AS job, s.state AS system, a.active_started_at IS NOT NULL AS billed "
            "FROM jobs j, systems s JOIN allocations a ON a.id = s.allocation_id "
            "WHERE j.id = %s AND s.id = %s",
            self.job.id,
            self.system,
        )
        effects = await self.rows(_CHANGES, self.seeded)
        assert (row["job"], row["system"]) == (job, system)
        assert [effect["result"] for effect in effects] == results
        assert len(self.accepted) == calls, "a call was repeated or never made"
        name = domain_name(self.system)
        assert dict(self.domains) == ({name: self.system} if domain else {})
        if self.operation is not JobKind.TEARDOWN:
            published = self.operation is JobKind.PROVISION and system == "ready"
            assert row["billed"] == published, "only a provision starts billing"
        if self.duty is not None:
            (left,) = await self.rows(
                "SELECT count(*) AS n FROM remote_module_attempt_obligations "
                "WHERE mutation_discharged_at IS NULL"
            )
            assert left["n"] == (system != "torn_down"), "cleanup duty ended at the wrong time"

    async def held(self, *, job: str = "running") -> None:
        """Expect one unfinished call that keeps every other worker away."""
        waiting = {
            JobKind.PROVISION: "provisioning",
            JobKind.TEARDOWN: "tearing_down",
            JobKind.REPROVISION: "reprovisioning",
            JobKind.AUTHORIZE_SSH_KEY: "ready",
            JobKind.INSTALL: "ready",
            JobKind.BOOT: "ready",
            JobKind.POWER: "ready",
            JobKind.FORCE_CRASH: "crashing",
            JobKind.DIAGNOSTIC_SYSRQ: "ready",
            JobKind.CAPTURE_VMCORE: "crashed",
        }[self.operation]
        effects = await self.rows(_CHANGES, self.seeded)
        assert [effect["closed_at"] is None for effect in effects].count(True) == 1
        assert effects[-1]["closed_at"] is None
        await self.expect(
            job=job,
            system=waiting,
            results=[effect["result"] for effect in effects],
            calls=len(self.accepted),
            domain=domain_name(self.system) in self.domains,
        )
        assert await self.work() is None, "a held System's job was claimed"


def kill_service(child: Any) -> None:
    """Kill the worker and what it started, as the end of its service does."""
    os.killpg(child.pid, signal.SIGKILL)
    child.join(10)
    assert not child.is_alive(), "the worker survived"


@contextmanager
def worker_process(scene: Scene, name: str) -> Generator[Any]:
    child = SPAWN.Process(
        target=_child,
        args=(
            scene.dsn("kdive_worker"),
            name,
            scene.job.dispatch_lane,
            scene.domains,
            scene.guests,
            scene.accepted,
            scene.ssh_port,
        ),
    )
    child.start()
    try:
        yield child
    finally:
        if child.is_alive():
            child.kill()
        child.join(10)
        child.close()


async def _ask_for_key(
    pool: AsyncConnectionPool, system: UUID, resolver: ProviderResolver, principal: str, key: str
) -> ToolResponse:
    """Ask for a key change as a contributor does."""
    ctx = request_context(Role.CONTRIBUTOR, principal=principal)
    return await ssh_access.authorize_ssh_key(pool, ctx, str(system), key, resolver=resolver)


async def _request_key(
    pool: AsyncConnectionPool,
    system: UUID,
    resolver: ProviderResolver,
    principal: str = "user-1",
    key: str = AGENT_KEY,
) -> Job:
    response = await _ask_for_key(pool, system, resolver, principal, key)
    assert response.error_category is None, response
    async with pool.connection() as conn:
        job = await JOBS.get(conn, UUID(response.object_id))
    assert job is not None
    return job


async def seed_built_run(
    pool: AsyncConnectionPool, owner: psycopg.AsyncConnection, system: UUID
) -> UUID:
    """Seed a Run on ``system`` whose reusable build is finished."""
    run = await seed_run(owner, system, run_state=RunState.SUCCEEDED)
    (row,) = await (
        await owner.execute("SELECT investigation_id FROM runs WHERE id = %s", (run,))
    ).fetchall()
    build = await seed_investigation_build(pool, str(row[0]))
    kernel = f"builds/{run}/kernel"
    await owner.execute(
        "UPDATE runs SET build_ref = %s, kernel_ref = %s WHERE id = %s", (build, kernel, run)
    )
    result = {"kernel_ref": kernel, "artifact_versions": {"kernel": "v1"}}
    await owner.execute(
        "INSERT INTO run_steps (run_id, step, state, result) VALUES (%s, 'build', 'succeeded', %s)",
        (run, Jsonb(result)),
    )
    return run


async def request_install(
    pool: AsyncConnectionPool, run: UUID, resolver: ProviderResolver, **options: Any
) -> Job:
    """Ask for an install as a contributor does."""
    ctx = request_context(Role.CONTRIBUTOR)
    response = await install_run(pool, ctx, str(run), resolver=resolver, **options)
    assert response.error_category is None, response
    async with pool.connection() as conn:
        job = await JOBS.get(conn, UUID(response.object_id))
    assert job is not None
    return job


async def request_power(
    pool: AsyncConnectionPool, system: UUID, action: PowerAction, **options: Any
) -> ToolResponse:
    """Ask for a power action as a contributor does."""
    ctx = request_context(Role.CONTRIBUTOR)
    resolver = _resolver({}, {}, {}, delayed=False)
    return await power_system(
        pool, ctx, system_id=str(system), action=action.value, resolver=resolver, **options
    )


async def request_crash(
    pool: AsyncConnectionPool, system: UUID, resolver: ProviderResolver, **options: Any
) -> ToolResponse:
    """Ask for a forced crash as an administrator does."""
    ctx = request_context(Role.ADMIN)
    return await force_crash_system(pool, ctx, system_id=str(system), resolver=resolver, **options)


async def request_sysrq(
    pool: AsyncConnectionPool,
    system: UUID,
    resolver: ProviderResolver,
    command: SysRqCommand = SysRqCommand.SHOW_MEMORY,
) -> ToolResponse:
    """Ask for the output of a diagnostic SysRq command as a contributor does."""
    ctx = request_context(Role.CONTRIBUTOR)
    return await diagnostic_sysrq_system(
        pool, ctx, system_id=str(system), command=command.value, resolver=resolver
    )


async def request_capture(
    pool: AsyncConnectionPool,
    run: UUID,
    method: CaptureMethod = CaptureMethod.KDUMP,
    *,
    key: str | None = None,
    principal: str = "user-1",
) -> ToolResponse:
    """Ask for the vmcore of the Run's System as a contributor does."""
    handlers = VmcoreHandlers(_resolver({}, {}, {}, delayed=False), SecretRegistry())
    ctx = request_context(Role.CONTRIBUTOR, principal=principal)
    return await handlers.fetch_vmcore(
        pool, ctx, run_id=str(run), method=method, idempotency_key=key
    )


async def allow_crash(owner: psycopg.AsyncConnection, system: UUID) -> None:
    """Let the profile of the System opt in to forced crashes."""
    await owner.execute(
        "UPDATE systems SET provisioning_profile = jsonb_set(provisioning_profile, "
        "'{provider,fault-inject,destructive_ops}', '[\"force_crash\"]') WHERE id = %s",
        (system,),
    )


async def add_device(owner: psycopg.AsyncConnection, system: UUID) -> None:
    await owner.execute(
        "INSERT INTO system_devices (system_id, kind, state) VALUES (%s, 'nic', 'attached')",
        (system,),
    )


async def _obligation(owner: psycopg.AsyncConnection, system: UUID) -> ModuleAttempt:
    run = await seed_run(owner, system, run_state=RunState.CREATED)
    duty = ModuleAttempt(system, run, uuid4().hex)
    assert await RemoteModuleAttemptObligationRepository().open_mutation_obligation(owner, duty)
    return duty


async def request_replacement(owner: psycopg.AsyncConnection, system: UUID) -> ReprovisionPayload:
    """Leave the System as ``systems.reprovision`` does, with a device in the old guest."""
    await add_device(owner, system)
    cursor = await owner.execute(
        "UPDATE systems SET state = 'reprovisioning', target_fingerprint = NULL WHERE id = %s "
        "RETURNING provisioning_profile",
        (system,),
    )
    row = await cursor.fetchone()
    assert row is not None
    digest = profile_digest(ProvisioningProfile.parse(row[0]))
    return ReprovisionPayload(system_id=str(system), profile_digest=digest)


@asynccontextmanager
async def scene(
    url: str,
    dsn: Callable[[str], str],
    operation: JobKind,
    *,
    max_attempts: int = queue.DEFAULT_MAX_ATTEMPTS,
    ssh_port: int | None = None,
    power: PowerAction = PowerAction.OFF,
    capture: CaptureMethod = CaptureMethod.KDUMP,
) -> AsyncGenerator[Scene]:
    """Seed one System and enqueue its job."""
    manager = await asyncio.to_thread(SPAWN.Manager)
    try:
        async with (
            open_pool(url) as pool,
            await psycopg.AsyncConnection.connect(url, autocommit=True) as owner,
        ):
            system = await seed_system(pool)
            domains, guests, duty, job = manager.dict(), manager.dict(), None, None
            seeded: UUID | None = None
            payload = SystemPayload(system_id=str(system))
            if operation is JobKind.TEARDOWN:
                domains[domain_name(system)] = system
                duty = await _obligation(owner, system)
                payload = TeardownPayload(system_id=str(system))
            elif operation is JobKind.REPROVISION:
                domains[domain_name(system)] = system
                payload = await request_replacement(owner, system)
            elif operation is JobKind.AUTHORIZE_SSH_KEY:
                domains[domain_name(system)] = system
                await owner.execute("UPDATE systems SET state = 'ready' WHERE id = %s", (system,))
                await ensure_system_bootstrap_key(owner, system, secret_registry=SecretRegistry())
                resolver = _resolver(domains, guests, {}, delayed=False, ssh_port=ssh_port)
                job = await _request_key(pool, system, resolver)
            elif operation is JobKind.INSTALL:
                domains[domain_name(system)] = system
                await owner.execute("UPDATE systems SET state = 'ready' WHERE id = %s", (system,))
                run = await seed_built_run(pool, owner, system)
                resolver = _resolver(domains, guests, {}, delayed=False)
                job = await request_install(pool, run, resolver)
                await owner.execute(
                    "UPDATE jobs SET max_attempts = %s WHERE id = %s", (max_attempts, job.id)
                )
            elif operation is JobKind.POWER:
                domains[domain_name(system)] = system
                await owner.execute("UPDATE systems SET state = 'ready' WHERE id = %s", (system,))
                await add_device(owner, system)
                response = await request_power(pool, system, power)
                assert response.error_category is None, response
                await owner.execute(
                    "UPDATE jobs SET max_attempts = %s WHERE id = %s",
                    (max_attempts, response.object_id),
                )
                job = await JOBS.get(owner, UUID(response.object_id))
            elif operation is JobKind.DIAGNOSTIC_SYSRQ:
                domains[domain_name(system)] = system
                await owner.execute("UPDATE systems SET state = 'ready' WHERE id = %s", (system,))
                resolver = _resolver(domains, guests, {}, delayed=False)
                response = await request_sysrq(pool, system, resolver)
                assert response.error_category is None, response
                job = await JOBS.get(owner, UUID(response.object_id))
            elif operation is JobKind.FORCE_CRASH:
                domains[domain_name(system)] = system
                await owner.execute("UPDATE systems SET state = 'ready' WHERE id = %s", (system,))
                await allow_crash(owner, system)
                resolver = _resolver(domains, guests, {}, delayed=False)
                response = await request_crash(pool, system, resolver)
                assert response.error_category is None, response
                await owner.execute(
                    "UPDATE jobs SET max_attempts = %s WHERE id = %s",
                    (max_attempts, response.object_id),
                )
                job = await JOBS.get(owner, UUID(response.object_id))
            elif operation is JobKind.CAPTURE_VMCORE:
                domains[domain_name(system)] = system
                # The crash is recorded before the guest writes its core, as force_crash does it.
                seeded = await save_crash_request(owner, system, "0:0")
                await owner.execute(
                    "UPDATE guest_crashes SET seen_at = clock_timestamp() WHERE id = %s", (seeded,)
                )
                guests[domain_name(system)] = FakeGuest().crashed()
                run = await seed_run(owner, system, run_state=RunState.SUCCEEDED)
                response = await request_capture(pool, run, capture)
                assert response.error_category is None, response
                await owner.execute(
                    "UPDATE jobs SET max_attempts = %s WHERE id = %s",
                    (max_attempts, response.object_id),
                )
                job = await JOBS.get(owner, UUID(response.object_id))
            else:
                await owner.execute(
                    "UPDATE systems SET state = 'provisioning', domain_name = NULL WHERE id = %s",
                    (system,),
                )
            if job is None:
                job = await queue.enqueue(
                    owner,
                    operation,
                    payload,
                    AUTH,
                    f"{system}:{operation.value}",
                    max_attempts=max_attempts,
                )
            yield Scene(
                operation,
                owner,
                pool,
                dsn,
                system,
                job,
                domains,
                guests,
                manager.dict(),
                duty,
                ssh_port,
                seeded,
            )
    finally:
        await asyncio.to_thread(manager.shutdown)


async def cancel(world: Scene, role: Role = Role.ADMIN) -> None:
    response = await jobs_tools.cancel_job(world.pool, request_context(role), str(world.job.id))
    assert response.status == "canceled", response.data


async def recorded(world: Scene) -> list[tuple[str, str | None]]:
    rows = await world.rows("SELECT operation, result FROM effects ORDER BY begun_at")
    return [(row["operation"], row["result"]) for row in rows]


def run_scene(
    url: str,
    dsns: Callable[[str], str],
    operation: JobKind,
    drive: Callable[[Scene], Awaitable[None]],
    *,
    max_attempts: int = 3,
    ssh_port: int | None = None,
    power: PowerAction = PowerAction.OFF,
    capture: CaptureMethod = CaptureMethod.KDUMP,
) -> None:
    async def run() -> None:
        async with (
            asyncio.timeout(120),
            scene(
                url,
                dsns,
                operation,
                max_attempts=max_attempts,
                ssh_port=ssh_port,
                power=power,
                capture=capture,
            ) as world,
        ):
            await drive(world)

    asyncio.run(run())
