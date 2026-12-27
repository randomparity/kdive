"""Real abandoned claims and handler dispatch, without changing durable retry policy."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any, cast
from unittest.mock import patch
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.catalog.registration import register_artifact_row
from kdive.artifacts.storage import ArtifactWriteRequest
from kdive.db.repositories import ARTIFACTS
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import Job, JobKind, PowerAction
from kdive.domain.operations.sysrq import SysRqCommand
from kdive.jobs import queue
from kdive.jobs.context import invocation_from_job
from kdive.jobs.handlers import systems
from kdive.jobs.handlers.artifacts import vmcore
from kdive.jobs.handlers.control import control, diagnostic_sysrq
from kdive.jobs.handlers.runs import boot, install
from kdive.jobs.models import HandlerRegistry
from kdive.jobs.payloads import (
    BootPayload,
    CaptureVmcorePayload,
    InstallPayload,
    PowerPayload,
    ReprovisionPayload,
    SysRqPayload,
    SystemPayload,
)
from kdive.jobs.worker import Worker, WorkerConfig
from kdive.profiles.provisioning import ProvisioningProfile, profile_digest
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import ConsoleCapabilities, ProviderRuntime
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.faulting.engine import FaultDecision, FaultEngine, FaultPlane
from kdive.providers.fault_inject.lifecycle import faulted
from kdive.providers.fault_inject.lifecycle.install import FaultInjectInstall
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.fault_inject.profile_policy import FaultInjectProfilePolicy
from kdive.providers.ports.console import ConsoleSnapshot, ConsoleWindowRead
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.store.objectstore import ObjectStore
from tests.integration.conftest import open_pool
from tests.integration.ownership.cases import AUTH
from tests.integration.ownership.faults import METHODS, DelegateLog, MutationLog, _expected_decision
from tests.integration.ownership.resources import Bucket, seed_system
from tests.mcp._seed import seed_run_on_system
from tests.support.effects import save_install
from tests.support.worker_fence import register_worker

QUEUED = (
    "provision",
    "reprovision",
    "install",
    "boot",
    "gdbstub",
    "power",
    "diagnostic_sysrq",
    "force_crash",
    "capture",
)
_LEASE = timedelta(seconds=1)
_LATENCY = 3.0


def _provider_method(method: str) -> str:
    """Return the provider method that draws the fault; a reprovision ends with a provision."""
    return "provision" if method == "reprovision" else method


class ProvisionedStubPolicy(FaultInjectProfilePolicy):
    """Test-owned provisioned-stub prerequisite, never advertised by the fake product."""

    def gdbstub_provisioned(self, profile: ProvisioningProfile) -> bool:
        return True


@dataclass
class PumpedConsole:
    store: ObjectStore
    delegates: DelegateLog

    async def mark_boot_window(self, system_id: UUID) -> int:
        return 0

    async def read_window(
        self, conn: AsyncConnection, system_id: UUID, start_index: int = 0
    ) -> ConsoleWindowRead:
        injected = any(name == "diagnostic_sysrq" for name, _ in self.delegates.calls)
        return ConsoleWindowRead(b"sysrq: Show State\nworker R\n" if injected else b"", 0, True)

    async def snapshot(
        self, conn: AsyncConnection, system_id: UUID, run_id: UUID, start_index: int = 0
    ) -> ConsoleSnapshot:
        data = b"Kernel panic - not syncing: invocation proof\n"
        stored = self.store.put_artifact(
            ArtifactWriteRequest(
                tenant="fault-inject",
                owner_kind="runs",
                owner_id=str(run_id),
                name=f"console-{uuid4()}",
                data=data,
                sensitivity=Sensitivity.REDACTED,
                retention_class="console",
            )
        )
        row = await ARTIFACTS.insert(
            conn, register_artifact_row(stored, owner_kind="runs", owner_id=run_id)
        )
        return ConsoleSnapshot(row.id, stored.key, data)


@dataclass
class Probe:
    method: str
    store: ObjectStore
    controlled: bool = True
    delegates: DelegateLog = field(default_factory=DelegateLog)
    bindings: list[tuple[ProviderInvocation, ProviderInvocation]] = field(default_factory=list)
    draws: list[tuple[UUID, FaultPlane, int, int, FaultDecision]] = field(default_factory=list)
    slept: list[tuple[ProviderInvocation, float]] = field(default_factory=list)
    errors: list[ErrorCategory] = field(default_factory=list)

    def bind(self, runtime: ProviderRuntime, invocation: ProviderInvocation) -> ProviderRuntime:
        # Observe the actual operation wrapper independently of the caller's argument.
        for port in (
            runtime.provisioner,
            runtime.installer,
            runtime.connector,
            runtime.controller,
            runtime.retriever,
        ):
            actual = cast(Any, port)._invocation
            self.bindings.append((invocation, actual))
            cast(Any, port)._sleep_s = lambda delay, value=actual: self.sleep(value, delay)
        if self.controlled and self.method in {"diagnostic_sysrq", "gdbstub"}:
            console = PumpedConsole(self.store, self.delegates)
            runtime = replace(
                runtime,
                console=ConsoleCapabilities(snapshotter=console, reader_factory=lambda: console),
            )
        if self.controlled and self.method == "diagnostic_sysrq":
            runtime = replace(
                runtime, support=replace(runtime.support, supports_diagnostic_sysrq=True)
            )
        if self.controlled and self.method == "gdbstub":
            runtime = replace(runtime, profile_policy=ProvisionedStubPolicy())
        return runtime

    def sleep(self, invocation: ProviderInvocation, delay: float) -> None:
        target = "open_transport" if self.method == "gdbstub" else _provider_method(self.method)
        assert not any(name == target for name, _ in self.delegates.calls), "effect before delay"
        self.slept.append((invocation, delay))

    def watch(self, stack: ExitStack) -> None:
        original_bind = ProviderRuntime.for_resource
        original_decide = FaultEngine.decide
        original_apply = faulted._apply

        def bind(runtime: ProviderRuntime, name: str, capabilities=None, *, invocation):
            return self.bind(
                original_bind(runtime, name, capabilities, invocation=invocation), invocation
            )

        def decide(engine: FaultEngine, *, system_id: UUID, plane: FaultPlane, attempt: int):
            result = original_decide(engine, system_id=system_id, plane=plane, attempt=attempt)
            self.draws.append((system_id, plane, attempt, engine.seed, result))
            return result

        def apply(decision, sleeper):
            try:
                return original_apply(decision, sleeper)
            except CategorizedError as exc:
                self.errors.append(exc.category)
                raise

        stack.enter_context(patch.object(ProviderRuntime, "for_resource", bind))
        stack.enter_context(patch.object(FaultEngine, "decide", decide))
        stack.enter_context(patch.object(faulted, "_apply", apply))
        self.delegates.watch_all(stack)
        if self.controlled and self.method == "gdbstub":
            original_boot = FaultInjectInstall.boot

            def not_ready(provider, system_id, *, accel=None):
                original_boot(provider, system_id, accel=accel)
                raise CategorizedError(
                    "test guest halted", category=ErrorCategory.READINESS_FAILURE
                )

            stack.enter_context(patch.object(FaultInjectInstall, "boot", not_ready))


@dataclass(frozen=True)
class Scenario:
    system: UUID
    run: UUID
    job: Job


async def seed(pool: AsyncConnectionPool, method: str, *, fault: bool) -> Scenario:
    system = await seed_system(pool)
    run = UUID(await seed_run_on_system(pool, str(system), debuginfo_ref=None, build_id=None))
    plane, _ = METHODS[_provider_method(method)]
    caps = {
        "seed": 73,
        "fault_rate": {plane.value: float(fault)},
        "max_latency_s": {plane.value: _LATENCY},
    }
    state = {
        "provision": "provisioning",
        "reprovision": "reprovisioning",
        "capture": "crashed",
    }.get(method, "ready")
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE resources SET capabilities=capabilities || %s WHERE name='ownership'",
            (Jsonb(caps),),
        )
        await conn.execute("UPDATE systems SET state=%s WHERE id=%s", (state, system))
        await conn.execute(
            "UPDATE investigations SET state='open' WHERE id=(SELECT investigation_id "
            "FROM runs WHERE id=%s)",
            (run,),
        )
        await conn.execute(
            "UPDATE runs SET target_kind='fault-inject',kernel_ref='kernel' WHERE id=%s", (run,)
        )
        profile = await (
            await conn.execute("SELECT provisioning_profile FROM systems WHERE id=%s", (system,))
        ).fetchone()
        assert profile
        if method == "force_crash":
            profile[0]["provider"]["fault-inject"]["destructive_ops"] = ["force_crash"]
            assert FaultInjectProfilePolicy().destructive_opt_in(
                ProvisioningProfile.parse(profile[0]), JobKind.FORCE_CRASH
            ), "force-crash retry profile lacks explicit opt-in"
            await conn.execute(
                "UPDATE systems SET provisioning_profile=%s WHERE id=%s",
                (Jsonb(profile[0]), system),
            )
        operations = {
            "provision": (JobKind.PROVISION, SystemPayload(system_id=str(system))),
            "reprovision": (
                JobKind.REPROVISION,
                ReprovisionPayload(
                    system_id=str(system),
                    profile_digest=profile_digest(ProvisioningProfile.parse(profile[0])),
                ),
            ),
            "install": (JobKind.INSTALL, InstallPayload(run_id=str(run))),
            "boot": (JobKind.BOOT, BootPayload(run_id=str(run))),
            "gdbstub": (JobKind.BOOT, BootPayload(run_id=str(run))),
            "power": (JobKind.POWER, PowerPayload(system_id=str(system), action=PowerAction.OFF)),
            "diagnostic_sysrq": (
                JobKind.DIAGNOSTIC_SYSRQ,
                SysRqPayload(system_id=str(system), command=SysRqCommand.SHOW_TASK_STATES),
            ),
            "force_crash": (JobKind.FORCE_CRASH, SystemPayload(system_id=str(system))),
            "capture": (
                JobKind.CAPTURE_VMCORE,
                CaptureVmcorePayload(run_id=str(run), method=CaptureMethod.KDUMP),
            ),
        }
        kind, payload = operations[method]
        if kind is JobKind.BOOT:
            await save_install(conn, run)
        job = await queue.enqueue(conn, kind, payload, AUTH, f"{run}:invocation")
    return Scenario(system, run, job)


async def abandon_claim(url: str, case: Scenario, resolver: ProviderResolver, probe: Probe) -> Job:
    """Claim, bind, leave undispatched and close the first claimant's pool."""
    async with open_pool(url) as pool:
        async with pool.connection() as conn:
            worker = f"first-{uuid4()}"
            credential = await register_worker(conn, worker)
            claimed = await queue.dequeue(
                conn,
                worker,
                incarnation_credential=credential,
                lease=_LEASE,
                accepted_lanes=(case.job.dispatch_lane,),
            )
        assert claimed and (claimed.id, claimed.attempt, claimed.worker_id) == (
            case.job.id,
            1,
            worker,
        )
        async with pool.connection() as conn:
            await resolver.binding_for_system(
                conn, case.system, invocation=invocation_from_job(claimed)
            )
            assert all(
                (actual.identity, actual.attempt, actual.origin) == (claimed.id, 1, "queued")
                for _, actual in probe.bindings
            ), "wrong first-claim invocation identity"
            row = await (
                await conn.execute(
                    "SELECT state,worker_id,attempt,lease_expires_at,"
                    "clock_timestamp() FROM jobs WHERE id=%s",
                    (claimed.id,),
                )
            ).fetchone()
            assert row and row[:3] == ("running", worker, 1) and row[3] > row[4], (
                "missed first live lease"
            )
            assert not probe.draws and not probe.delegates.calls and not probe.slept
            assert probe.store.list_prefix("") == []
            steps = await (
                await conn.execute("SELECT step FROM run_steps WHERE run_id=%s", (case.run,))
            ).fetchall()
            assert steps == ([("install",)] if case.job.kind is JobKind.BOOT else []), (
                "undispatched claim wrote an operation marker"
            )
            executions = await (
                await conn.execute(
                    "SELECT id FROM vmcore_capture_executions WHERE run_id=%s", (case.run,)
                )
            ).fetchall()
            assert executions == [], "undispatched claim journaled a capture"
    async with open_pool(url) as pool, pool.connection() as conn, asyncio.timeout(5):
        await conn.execute(
            "SELECT pg_sleep(GREATEST(0,EXTRACT(EPOCH FROM (%s-clock_timestamp()))))", (row[3],)
        )
        expired = await (
            await conn.execute(
                "SELECT worker_id,attempt,lease_expires_at,clock_timestamp() FROM jobs WHERE id=%s",
                (claimed.id,),
            )
        ).fetchone()
        assert expired and expired[:3] == (worker, 1, row[3]) and expired[2] <= expired[3]
    return claimed


async def dispatch(
    pool: AsyncConnectionPool, case: Scenario, resolver: ProviderResolver, store: ObjectStore
) -> Job:
    worker_id = f"second-{uuid4()}"
    async with pool.connection() as conn:
        credential = await register_worker(conn, worker_id)
    registry = HandlerRegistry()
    secrets = SecretRegistry()
    registry.register(
        JobKind.PROVISION,
        lambda conn, job: systems.provision_handler(
            conn, job, resolver=resolver, secret_registry=secrets, credential=credential
        ),
    )
    registry.register(
        JobKind.REPROVISION,
        lambda conn, job: systems.reprovision_handler(
            conn, job, resolver=resolver, secret_registry=secrets, credential=credential
        ),
    )
    control.register_handlers(registry, resolver=resolver)
    diagnostic_sysrq.register_handlers(
        registry, resolver=resolver, secret_registry=secrets, artifact_store=store
    )
    vmcore.register_handlers(registry, resolver=resolver, artifact_store=store)
    registry.register(
        JobKind.INSTALL,
        lambda conn, job: install.install_handler(
            conn,
            job,
            resolver=resolver,
            secret_registry=secrets,
            incarnation_credential=credential,
        ),
    )
    registry.register(
        JobKind.BOOT, lambda conn, job: boot.boot_handler(conn, job, resolver=resolver)
    )
    actual = registry.get(case.job.kind)
    assert actual is not None
    observed: list[tuple[object, ...]] = []

    async def invoke(conn, job):
        row = await (
            await conn.execute(
                "SELECT worker_id,attempt,lease_expires_at>clock_timestamp() FROM jobs WHERE id=%s",
                (job.id,),
            )
        ).fetchone()
        assert row
        observed.append(row)
        return await actual(conn, job)

    dispatch_registry = HandlerRegistry()
    dispatch_registry.register(case.job.kind, invoke)
    worker = Worker(
        pool,
        dispatch_registry,
        worker_id=worker_id,
        incarnation_credential=credential,
        secret_registry=secrets,
        config=WorkerConfig(
            lease=timedelta(seconds=10),
            heartbeat_interval=timedelta(milliseconds=100),
        ),
    )
    async with asyncio.timeout(15):
        claimed = await worker.run_once(case.job.dispatch_lane)
    assert observed == [(worker_id, 2, True)], "dispatch did not own a live durable second claim"
    assert claimed and (claimed.id, claimed.attempt, claimed.worker_id) == (
        case.job.id,
        2,
        worker_id,
    )
    async with pool.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT worker_id,attempt,state FROM jobs WHERE id=%s", (claimed.id,)
            )
        ).fetchone()
    assert row and row[1] == 2, "second attempt was not durable"
    return claimed


def exercise_retry(url: str, bucket: Bucket, method: str, *, fault: bool) -> None:
    store = bucket.open()
    inventory = MutationLog()
    resolver = ProviderResolver(
        {
            ResourceKind.FAULT_INJECT: build_runtime(
                store=store, inventory=inventory, invocation=ProviderInvocation.synchronous()
            )
        }
    )
    probe = Probe(method, store)

    async def drive() -> tuple[Scenario, Job]:
        async with open_pool(url) as pool:
            case = await seed(pool, method, fault=fault)
            if method != "provision":
                inventory.record(case.system, domain_name(case.system))
            inventory.changes.clear()
        await abandon_claim(url, case, resolver, probe)
        assert inventory.changes == [], "first claim delegated a provider effect"
        async with AsyncConnectionPool(url, min_size=2, max_size=6, open=False) as pool:
            claimed = await dispatch(pool, case, resolver, store)
            if not fault:
                async with pool.connection() as conn:
                    row = await (
                        await conn.execute(
                            "SELECT j.state,s.state,s.result->>'boot_outcome' FROM jobs j "
                            "LEFT JOIN run_steps s ON s.run_id=%s AND s.step='boot' WHERE j.id=%s",
                            (case.run, claimed.id),
                        )
                    ).fetchone()
                assert row and row[0] == "succeeded", "fault-disabled retry did not succeed"
                if method == "gdbstub":
                    assert row[1:] == ("succeeded", "crashed_halted_live"), (
                        "wrong completed gdbstub outcome"
                    )
        return case, claimed

    with ExitStack() as stack:
        probe.watch(stack)
        case, claimed = asyncio.run(drive())
    # The oracle uses observed durable identity, independently of the production Job adapter.
    expected_invocation = ProviderInvocation(
        identity=claimed.id,
        attempt=claimed.attempt,
        claim_number=claimed.claim_number,
        origin="queued",
    )
    assert len(probe.bindings) == 10
    assert all(argument == actual for argument, actual in probe.bindings), (
        "wrong bound invocation identity"
    )
    assert all(actual == expected_invocation for _, actual in probe.bindings[5:]), (
        "wrong queued identity"
    )
    plane, _ = METHODS[_provider_method(method)]
    expected = _expected_decision(case.system, plane, attempt=2, fault=fault, latency_s=_LATENCY)
    target_draws = [row for row in probe.draws if row[1] is plane]
    assert target_draws == [(case.system, plane, 2, 73, expected)], "wrong durable retry draw"
    assert probe.slept == [(expected_invocation, expected.latency_s)], (
        "wrong requested retry latency"
    )
    _verify_effects(case, probe, inventory, fault=fault, expected=expected)


def _verify_effects(
    case: Scenario, probe: Probe, inventory: MutationLog, *, fault: bool, expected: FaultDecision
) -> None:
    method = probe.method
    target = "open_transport" if method == "gdbstub" else _provider_method(method)
    calls = [args for name, args in probe.delegates.calls if name == target]
    if fault:
        assert probe.errors == [expected.category], "wrong categorized pre-effect failure"
        assert calls == [], "fault delegated an operation"
    else:
        assert probe.errors == [] and len(calls) == 1, "successful operation did not delegate once"
    assert len(probe.delegates.results) == len(probe.delegates.calls), (
        "provider delegate did not return"
    )
    if method == "gdbstub" and not fault:
        assert calls == [(domain_name(case.system), "gdbstub", None)], "wrong queued transport"
    if method in {"provision", "reprovision"}:
        name = domain_name(case.system)
        changes: list[tuple[str, UUID | None]] = []
        if method == "reprovision":
            changes.append((name, None))
        if not fault:
            changes.append((name, case.system))
        assert inventory.changes == changes
    if method == "capture":
        assert len(probe.store.list_prefix("")) == (0 if fault else 2)


def exercise_ordinary_boundary(url: str, bucket: Bucket, method: str) -> None:
    """Refusal and absent probing are controls, never execution proof."""
    store = bucket.open()
    inventory = MutationLog()
    resolver = ProviderResolver(
        {
            ResourceKind.FAULT_INJECT: build_runtime(
                store=store, inventory=inventory, invocation=ProviderInvocation.synchronous()
            )
        }
    )
    probe = Probe(method, store, controlled=False)

    async def drive() -> None:
        async with open_pool(url) as pool:
            case = await seed(pool, method, fault=False)
        inventory.record(case.system, domain_name(case.system))
        inventory.changes.clear()
        await abandon_claim(url, case, resolver, probe)
        async with AsyncConnectionPool(url, min_size=2, max_size=6, open=False) as pool:
            await dispatch(pool, case, resolver, store)
            async with pool.connection() as conn:
                row = await (
                    await conn.execute(
                        "SELECT state,error_category FROM jobs WHERE id=%s", (case.job.id,)
                    )
                ).fetchone()
        if method == "diagnostic_sysrq":
            assert row == ("failed", "configuration_error"), row
            assert probe.draws == [] and probe.delegates.calls == []
        else:
            assert row == ("succeeded", None)
            assert [draw[1] for draw in probe.draws] == [FaultPlane.BOOT]
            assert [name for name, _ in probe.delegates.calls] == ["boot"]
        consoles = store.list_prefix(f"fault-inject/systems/{case.system}/console-{case.run}-")
        assert len(consoles) == (method == "gdbstub"), "an ordinary boot saves one console log"
        assert inventory.changes == [] and store.list_prefix("") == consoles

    with ExitStack() as stack:
        probe.watch(stack)
        asyncio.run(drive())
