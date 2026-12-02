"""Real authority service, role-scoped SQL, worker and public teardown/release for #3806."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import asynccontextmanager, closing, contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from uuid import uuid4

import psycopg
import pytest
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from kdive.db.external_boot_authority_journal import list_journal_heads
from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.domain.capacity.state import ExternalBootActivationState
from kdive.domain.errors import ErrorCategory
from kdive.domain.external_boot_values import (
    ExternalBootPreparationObservation,
    ExternalBootPreparationRequest,
)
from kdive.jobs import queue
from kdive.jobs.external_boot_models import (
    ExternalBootAuthorityFailure,
    ExternalBootAuthorityMarkerV1,
)
from kdive.jobs.handlers.external_boot.authority import allocate_authority
from kdive.jobs.handlers.external_boot.registrar import build_operations
from kdive.mcp.tools.lifecycle.allocations.lifecycle import release_allocation
from kdive.mcp.tools.lifecycle.systems.admin import teardown_system
from kdive.mcp.tools.ops.security.breakglass import force_teardown
from kdive.providers.external_boot_authority.host import (
    HostReadinessError,
    restore_journal_inventory,
)
from kdive.providers.external_boot_authority.journal import FileAuthorityJournal
from kdive.providers.external_boot_authority.protocol import (
    AuthenticatedPeer,
    AuthorityOperation,
    AuthorityServiceError,
    AuthorityTakeoverRequestV1,
    JournalPhase,
)
from kdive.providers.external_boot_authority.repository import DatabaseAuthorityRepository
from kdive.providers.external_boot_authority.service import ExternalBootAuthorityService
from kdive.providers.external_boot_authority.service_teardown import (
    verified_materialization_receipt,
)
from kdive.providers.external_boot_authority.teardown import AuthoritySystemTeardownFacts
from kdive.providers.fault_inject.lifecycle.external_boot import FaultInjectExternalBoot
from kdive.providers.local_libvirt.external_boot_authority import LocalExternalBootAuthorityAdapter
from kdive.security.authz.rbac import PlatformRole, Role
from tests.jobs.handlers.external_boot.conftest import resolver_for
from tests.jobs.handlers.external_boot.runner_support import _drive, _job, _ports, _run
from tests.jobs.handlers.external_boot.seeding import seed_case
from tests.jobs.handlers.external_boot.vehicle import build_vehicle
from tests.mcp.systems_support import ctx, pool, provider_resolver
from tests.providers.external_boot_authority.host_support import _config
from tests.support.object_store import INERT_OBJECT_STORE


@pytest.mark.parametrize(
    "signature",
    [
        "public.resolve_exhausted_external_boot_system_teardown_dispatch_binding(uuid)",
        "public.resolve_pending_activate_teardown_dispatch_binding(uuid)",
    ],
)
def test_admin_dispatch_lookup_is_server_only(migrated_url: str, signature: str) -> None:
    with psycopg.connect(migrated_url) as conn:
        rows = conn.execute(
            "SELECT rolname, has_function_privilege(oid,%s,'EXECUTE') FROM pg_roles "
            "WHERE rolname = ANY(%s) ORDER BY rolname",
            (
                signature,
                [
                    "kdive_server",
                    "kdive_worker",
                    "kdive_reconciler",
                    "kdive_provider_authority",
                    "kdive_lifecycle_witness",
                ],
            ),
        ).fetchall()
    assert dict(rows) == {
        "kdive_server": True,
        "kdive_worker": False,
        "kdive_reconciler": False,
        "kdive_provider_authority": False,
        "kdive_lifecycle_witness": False,
    }


class _AnchoredCrash(RuntimeError):
    pass


class _InterruptedRepository(DatabaseAuthorityRepository):
    """Cut only after the real journal checkpoint has committed."""

    cut_at: JournalPhase | None = None

    async def advance(self, binding, expected_sequence, expected_digest, record):
        status = await super().advance(binding, expected_sequence, expected_digest, record)
        if status == "advanced" and binding.purpose == "teardown" and record.phase is self.cut_at:
            self.cut_at = None
            raise _AnchoredCrash
        return status


class _StoppedGuest(FaultInjectExternalBoot):
    """Model only provider I/O. Materialize commits, prepare stops before its receipt."""

    def __init__(self) -> None:
        super().__init__()
        self.materialized: ExternalBootPreparationObservation | None = None
        self.domains = {"sibling"}
        self.intent = None
        self.reclaimed = False

    def execute_preparation(
        self, request: ExternalBootPreparationRequest
    ) -> ExternalBootPreparationObservation:
        if request.phase == "prepare":
            raise OSError("interrupted before the prepare receipt")
        self.materialized = super().execute_preparation(request)
        self.domains.add(request.binding.system_id)
        return self.materialized

    def adopt_preparation(self, request, predecessor, predecessor_receipt_identity):
        receipt = super().adopt_preparation(request, predecessor, predecessor_receipt_identity)
        if request.phase == "materialize":
            self.materialized = receipt
        return receipt

    def begin_system_teardown(self, intent, authority):
        self.intent = intent
        return self._facts()

    def system_teardown_recovery_is_absent(self, intent, authority):
        return self.reclaimed

    def system_teardown_recovery_point(self, intent, authority):
        return None

    def abort_system_teardown_preparation(self, intent, authority, *, materialization_receipt):
        assert self.materialized is not None
        assert materialization_receipt == self.materialized.identity
        assert self.materialized.binding == intent.binding
        assert self.materialized.authority != authority
        self.reclaimed = True
        return "removed"

    def teardown_system(self, intent, authority):
        assert self.reclaimed
        self.domains.remove(intent.binding.system_id)
        return self._facts()

    def observe_system_teardown(self, anchor, authority):
        assert self.intent is not None and self.intent.matches_anchor(anchor)
        return self._facts()

    def _facts(self) -> AuthoritySystemTeardownFacts:
        assert self.intent is not None
        absent = self.intent.binding.system_id not in self.domains
        return AuthoritySystemTeardownFacts(
            intent_identity=self.intent.identity,
            domain_absent=absent,
            overlay_absent=absent,
            baseline_absent=absent,
            recovery_absent=self.reclaimed,
            quarantine_retained=not absent,
            completed_at=datetime(2026, 12, 1, tzinfo=UTC) if absent else None,
            reservation=self.intent.reservation,
        )


class _Client:
    def __init__(self, service, peer, worker):
        self.service, self.peer, self.worker = service, peer, worker
        self.before_teardown = None
        self.before_reclaim = None
        self.drop_next_prepare = False

    async def acknowledge(self, request):
        if request.purpose == "teardown" and self.before_teardown is not None:
            await self.before_teardown(request)
        return await self.service.acknowledge_takeover(self.peer, request)

    async def execute_preparation(self, request):
        if self.drop_next_prepare and request.operation is AuthorityOperation.PREPARE:
            self.drop_next_prepare = False
            raise AuthorityServiceError("provider_conflict")
        async with (
            self.worker.transaction(),
            advisory_xact_lock(self.worker, LockScope.SYSTEM, request.system_id),
        ):
            return await self.service.execute_preparation(self.peer, request)

    async def execute_teardown(self, request):
        if self.before_reclaim is not None:
            await self.before_reclaim()
        return await self.service.execute_teardown(self.peer, request)


async def _reject_corrupt_chain(repository, client, request, config):
    binding = await repository.resolve_allocating(client.peer, request)
    assert binding is not None and binding.materialization_commit is not None
    proof = binding.materialization_commit
    with closing(FileAuthorityJournal(config.journal_dir, f"{request.system_id}.jsonl")) as journal:
        records = list(journal.load())
    prepare = next(
        record for record in reversed(records) if record.operation is AuthorityOperation.PREPARE
    )
    adopted = next(
        record
        for record in reversed(records)
        if record.operation is AuthorityOperation.MATERIALIZE
        and record.phase is JournalPhase.TERMINAL
    )
    assert adopted.authority_id == prepare.authority_id != proof.authority_id
    assert adopted.observation is not None
    assert (
        verified_materialization_receipt(binding, prepare, records)
        == adopted.observation.composite_state
    )
    for changes in (
        {"digest": "sha256:" + "c" * 64},
        {"sequence": adopted.sequence},
        {"prepare_owner": uuid4()},
        {"operation_identity": "different"},
        {"owners": {proof.generation: proof.authority_id}},
        {
            "materialization": proof.materialization.model_copy(
                update={"extracted_vmlinuz_sha256": "sha256:" + "b" * 64}
            )
        },
    ):
        altered = replace(binding, materialization_commit=proof.model_copy(update=changes))
        with pytest.raises(AuthorityServiceError, match="journal_conflict"):
            verified_materialization_receipt(altered, prepare, records)
    for changes in (
        {"attempt_id": uuid4()},
        {"operation_identity": "different"},
        {"generation": proof.generation},
    ):
        changed_records = list(records)
        changed_records[adopted.sequence - 1] = adopted.model_copy(update=changes)
        with pytest.raises(AuthorityServiceError, match="journal_conflict"):
            verified_materialization_receipt(binding, prepare, changed_records)


async def _check_watermark_retry(seed, connection, case, request, client, restart, plan):
    async def write_plan(value):
        await seed.execute(
            "UPDATE jobs SET payload=jsonb_set(payload,'{external_boot_plan_v1}',%s) WHERE id=%s",
            (Jsonb(value), case.job_id),
        )

    async def resolve(peer=None, generation=None):
        async with connection() as authority:
            cursor = await authority.execute(
                "SELECT resolve_allocating_external_boot_preparation_plan(%s,%s,%s)",
                (
                    peer or case.worker_incarnation,
                    request.authority_id,
                    generation or request.generation,
                ),
            )
            return (await cursor.fetchone())[0]

    await write_plan(None)
    with pytest.raises(AuthorityServiceError) as denied:
        await client.service.acknowledge_takeover(client.peer, request)
    assert (denied.value.category, denied.value.reason) == (
        "journal_conflict",
        "preparation_plan_missing",
    )
    head = await seed.execute(
        "SELECT phase,suspended_operation FROM external_boot_authority_journal_heads "
        "WHERE system_id=%s",
        (request.system_id,),
    )
    phase, suspended = await head.fetchone()
    assert (phase, suspended["phase"], suspended["operation"]) == (
        "watermark-installed",
        "mutation-started",
        "prepare",
    )
    assert await resolve() is None
    for field in ("system_id", "run_id"):
        await write_plan(plan | {"ownership": plan["ownership"] | {field: str(uuid4())}})
        assert await resolve() is None
    await write_plan(plan | {"cmdline": "different"})
    assert await resolve() is None
    await write_plan(plan)
    assert await resolve(peer="unknown-worker") is None
    assert await resolve(generation=request.generation + 1) is None
    assert (await resolve())["plan"] == plan

    async def set_suspended(value):
        await seed.execute(
            "UPDATE external_boot_authority_journal_heads SET suspended_operation=%s "
            "WHERE system_id=%s",
            (Jsonb(value), request.system_id),
        )

    for field, value in (
        ("generation", request.generation),
        ("operation", "materialize"),
        ("system_id", str(uuid4())),
        ("run_id", str(uuid4())),
        ("request_digest", "sha256:" + "c" * 64),
    ):
        await set_suspended(suspended | {field: value})
        assert await resolve() is None
    await set_suspended(suspended | {"attempt_id": str(uuid4())})
    await client.service.close()
    client.service = restart()
    with pytest.raises(AuthorityServiceError) as mismatch:
        await client.service.acknowledge_takeover(client.peer, request)
    assert mismatch.value.reason == "suspended_state_mismatch"
    await set_suspended(suspended)
    await client.service.close()
    client.service = restart()


@asynccontextmanager
async def _authority_connection(role_dsns):
    async with await AsyncConnection.connect(
        role_dsns("kdive_provider_authority"), autocommit=True
    ) as connection:
        yield connection


def _journal_records(config, case):
    with closing(
        FileAuthorityJournal(config.journal_dir, f"{case.vehicle.system_id}.jsonl")
    ) as journal:
        return journal.load()


async def _case_with_authority(seed, worker, connection, directory):
    vehicle = build_vehicle()
    case = await seed_case(
        seed,
        vehicle,
        purpose="activate",
        activation_state="preparing",
        with_materialization=False,
        with_recovery_point=False,
    )
    plan = vehicle.plan.model_dump(mode="json", by_alias=True)
    await seed.execute(
        "UPDATE jobs SET payload=payload || %s WHERE id=%s",
        (Jsonb({"external_boot_plan_v1": plan}), case.job_id),
    )
    provider = _StoppedGuest()
    repository = _InterruptedRepository(connection)
    config = replace(_config(Path(directory)), authority_instance=case.marker["authority_instance"])

    def restart():
        return ExternalBootAuthorityService(
            repository=repository,
            journal_factory=lambda system: FileAuthorityJournal(
                config.journal_dir, f"{system}.jsonl"
            ),
            adapter=LocalExternalBootAuthorityAdapter(cast(Any, provider)),
        )

    client = _Client(restart(), AuthenticatedPeer(case.worker_incarnation), worker)
    ports = replace(
        _ports(case, resolver=resolver_for(vehicle), acknowledger=client),
        preparation_executor=client,
        teardown_executor=client,
        artifact_store=INERT_OBJECT_STORE,
    )

    return case, repository, config, provider, restart, client, ports


@contextmanager
def _legacy_authority_writer():
    # Recreate the deployed writer at its changed entry points, including its real journal and SQL.
    adapter = LocalExternalBootAuthorityAdapter
    observe = adapter._preparation_observation
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            adapter,
            "_preparation_observation",
            staticmethod(
                lambda receipt: observe(receipt).model_copy(update={"category": "target"})
            ),
        )
        for guard in ("refuse_absent_preparation", "verify_preparation_history"):
            patch.setattr(
                f"kdive.providers.external_boot_authority.service.{guard}", lambda *_: None
            )
        yield


async def _interrupt_boot_attempts(
    seed, worker, case, client, provider, ports, restart, *, adopt, legacy=False
):
    async def interrupt_prepare(attempt_case):
        with pytest.raises(AuthorityServiceError, match="provider_conflict"):
            await _run(
                worker,
                attempt_case,
                ports=ports,
                require_activation_state=frozenset({ExternalBootActivationState.PREPARING}),
                call_port=lambda _: None,
            )
        await client.service.close()
        client.service = restart()

    # To exercise genuine materialization adoption, interrupt delivery of the first PREPARE.
    # A PREPARE already started on the host is covered by the activation retry test below.
    client.drop_next_prepare = adopt and not legacy
    await interrupt_prepare(case)
    if adopt:
        first = provider.materialized
        assert first is not None
        await seed.execute("UPDATE jobs SET attempt=attempt+1 WHERE id=%s", (case.job_id,))
        with _legacy_authority_writer() if legacy else nullcontext():
            await interrupt_prepare(replace(case, attempt=case.attempt + 1))
        adopted = provider.materialized
        assert adopted is not None and adopted.authority != first.authority
        assert adopted.materialization == first.materialization
        audit = await seed.execute(
            "SELECT job_attempt FROM external_boot_authority_audit WHERE job_id=%s "
            "AND operation='materialize' AND outcome='result_committed'",
            (case.job_id,),
        )
        assert await audit.fetchall() == [(case.attempt,)]
        await seed.execute("UPDATE jobs SET attempt=attempt+1 WHERE id=%s", (case.job_id,))
    materialized = await seed.execute(
        "SELECT materialization IS NOT NULL,recovery_point IS NULL "
        "FROM external_boot_activations WHERE id=%s",
        (case.vehicle.activation_id,),
    )
    assert await materialized.fetchone() == (True, True)
    await client.service.close()
    client.service = restart()


async def _restart_at_cut(request, *, cut, repository, client, connection, config, restart):
    assert isinstance(cut, JournalPhase)
    repository.cut_at = cut
    with pytest.raises(_AnchoredCrash):
        await client.service.acknowledge_takeover(client.peer, request)
    await client.service.close()
    async with connection() as authority:
        heads = await list_journal_heads(authority, config.authority_instance)
    assert len(heads) == 1 and heads[0].phase is cut
    restore_journal_inventory(config, heads)
    with pytest.raises(HostReadinessError):
        restore_journal_inventory(config, (replace(heads[0], generation=request.generation + 1),))
    client.service = restart()


async def _claim(worker, job, marker, case):
    allocated = await allocate_authority(
        worker, job, marker, incarnation_credential=SecretStr(case.credential)
    )
    assert allocated is not None
    return AuthorityTakeoverRequestV1.model_validate(
        marker.model_dump(exclude={"expected_observed_composite", "schema_"})
        | {
            "authority_id": allocated.authority_id,
            "generation": allocated.generation,
            "operation_digest": allocated.operation_digest,
        }
    )


async def _assert_ineligible_routes(seed, worker, system_id, job, routes):
    """All variants start at the same eligible, expired watermark."""
    assert len(await routes()) == 1
    mutations = [
        (
            "UPDATE jobs SET payload=jsonb_set(payload,"
            "'{external_boot_authority_v1,run_id}',%s) WHERE id=%s",
            (Jsonb(str(uuid4())), job.id),
        ),
        (
            "UPDATE jobs SET lease_expires_at=clock_timestamp()+interval '1 hour' WHERE id=%s",
            (job.id,),
        ),
        (
            "UPDATE external_boot_authority_counters SET"
            " last_generation=last_generation+1 WHERE system_id=%s",
            (system_id,),
        ),
        (
            "UPDATE external_boot_authority_journal_heads SET"
            " suspended_operation=NULL WHERE system_id=%s",
            (system_id,),
        ),
        (
            "UPDATE external_boot_authority_journal_heads SET suspended_operation=jsonb_set("
            "suspended_operation,'{request_digest}',%s) WHERE system_id=%s",
            (Jsonb("sha256:" + "b" * 64), system_id),
        ),
        (
            "UPDATE external_boot_authority_journal_heads SET pending_takeover=jsonb_set("
            "pending_takeover,'{watermark_digest}',%s) WHERE system_id=%s",
            (Jsonb("sha256:" + "7" * 64), system_id),
        ),
        (
            "INSERT INTO external_boot_authority_journal_heads "
            "(authority_instance,system_id,sequence,digest,phase,authority_id,"
            "generation,operation_identity,"
            "head_record,pending_takeover,suspended_operation) "
            "SELECT 'other-instance',system_id,sequence,digest,phase,authority_id,"
            "generation,operation_identity,"
            "head_record,pending_takeover,suspended_operation FROM"
            " external_boot_authority_journal_heads WHERE system_id=%s",
            (system_id,),
        ),
    ]
    for sql, arguments in mutations:
        async with seed.transaction(force_rollback=True):
            await seed.execute(sql, arguments)
            assert await routes() == []
    for namespace in (2125, 2126):
        async with worker.transaction():
            await worker.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('kdive:system:' || %s, %s))",
                (str(system_id), namespace),
            )
            assert await routes() == []
    assert len(await routes()) == 1


async def _assert_keyed_replay(public, seed, case, job, envelope, *, corrupt=False):
    async def request(identity, key="recycle-key"):
        return await teardown_system(
            public,
            identity,
            str(case.vehicle.system_id),
            resolver=resolver_for(case.vehicle),
            idempotency_key=key,
        )

    async def durable_state():
        row = await seed.execute(
            "SELECT j.xmin::text,to_jsonb(j),k.xmin::text,k.result, "
            "(SELECT count(*) FROM audit_log WHERE object_id=%s) FROM jobs j "
            "JOIN idempotency_keys k ON k.key='recycle-key' AND k.principal='user-1' "
            "WHERE j.id=%s",
            (case.vehicle.system_id, job.id),
        )
        return await row.fetchone()

    before = await durable_state()
    assert before is not None
    assert await request(ctx(Role.ADMIN)) == envelope
    assert await durable_state() == before
    if corrupt:
        assert (await request(ctx(Role.ADMIN), "unrecorded")).status == "error"
        assert (await request(replace(ctx(Role.ADMIN), principal="different"))).status == "error"
        assert (
            await request(ctx(Role.VIEWER))
        ).error_category == ErrorCategory.AUTHORIZATION_DENIED
        await seed.execute(
            "UPDATE jobs SET payload=jsonb_set(payload,'{external_boot_authority_v1,run_id}',%s) "
            "WHERE id=%s",
            (Jsonb(str(uuid4())), job.id),
        )
        assert (await request(ctx(Role.ADMIN))).status == "error"
        await seed.execute("UPDATE jobs SET payload=%s WHERE id=%s", (Jsonb(job.payload), job.id))
        change_plan = (
            "UPDATE external_boot_activations SET plan_identity=%s, "
            "materialization=jsonb_set(materialization,'{plan_identity}',%s) WHERE id=%s"
        )
        other_plan = "sha256:" + "8" * 64
        await seed.execute(change_plan, (other_plan, Jsonb(other_plan), case.vehicle.activation_id))
        assert (await request(ctx(Role.ADMIN))).status == "error"
        await seed.execute(
            change_plan,
            (
                case.vehicle.plan_identity,
                Jsonb(case.vehicle.plan_identity),
                case.vehicle.activation_id,
            ),
        )
        await seed.execute(
            "UPDATE idempotency_keys SET result=jsonb_set(result,"
            "'{teardown_reentry,allocation_id}',%s) WHERE key='recycle-key' AND principal='user-1'",
            (Jsonb(str(uuid4())),),
        )
        assert (await request(ctx(Role.ADMIN))).status == "error"
        await seed.execute(
            "UPDATE idempotency_keys SET result=%s WHERE key='recycle-key' AND principal='user-1'",
            (Jsonb(before[3]),),
        )


async def _assert_unrebuildable_route(public, seed, case, job, resolver):
    system = case.vehicle.system_id
    key = "unrebuildable-route"

    async def snapshot():
        row = await seed.execute(
            "SELECT j.xmin::text,to_jsonb(j), "
            "(SELECT jsonb_agg(to_jsonb(k)) FROM idempotency_keys k "
            " WHERE k.principal='user-1' AND k.key=%s), "
            "(SELECT count(*) FROM audit_log WHERE object_id=%s) FROM jobs j WHERE j.id=%s",
            (key, system, job.id),
        )
        return await row.fetchone()

    before = await snapshot()
    assert before is not None and before[1]["state"] == "running" and before[2] is None
    denied = await teardown_system(
        public, ctx(Role.ADMIN), str(system), resolver=resolver, idempotency_key=key
    )
    assert denied.error_category == ErrorCategory.CONFIGURATION_ERROR, denied
    assert denied.data["reason"] == "external_boot_teardown_authority_unresolved"
    assert await snapshot() == before


async def _retry_exhausted_teardown(
    public, seed, worker, case, client, restart, job, marker, plan, *, cut
):
    """Reproduce the three expired unacknowledged teardown claims on the existing job."""

    async def expire():
        await seed.execute(
            "UPDATE jobs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=%s",
            (job.id,),
        )

    async def dequeue():
        claimed = await queue.dequeue(
            worker, case.worker_incarnation, incarnation_credential=SecretStr(case.credential)
        )
        assert claimed is not None and claimed.id == job.id
        return claimed

    async def routes():
        rows = await seed.execute(
            "SELECT provider_kind,authority_instance FROM"
            " resolve_exhausted_external_boot_system_teardown_dispatch_binding(%s)",
            (case.vehicle.system_id,),
        )
        return await rows.fetchall()

    await seed.execute(
        "UPDATE jobs SET payload=jsonb_set(payload,'{external_boot_plan_v1}','null') WHERE id=%s",
        (case.job_id,),
    )
    for attempt in (2, 3):
        await expire()
        job = await dequeue()
        assert job.attempt == attempt
        request = await _claim(worker, job, marker, case)
        with pytest.raises(AuthorityServiceError) as held:
            await client.service.acknowledge_takeover(client.peer, request)
        assert held.value.reason == "preparation_plan_missing"
        await client.service.close()
        client.service = restart()
    await seed.execute(
        "UPDATE jobs SET payload=jsonb_set(payload,'{external_boot_plan_v1}',%s) WHERE id=%s",
        (Jsonb(plan), case.job_id),
    )
    assert await routes() == []
    await expire()
    if cut == "exhausted-marker-mismatch":
        assert len(await routes()) == 1
        await _assert_unrebuildable_route(public, seed, case, job, resolver_for(case.vehicle))
        return None
    if cut is JournalPhase.TERMINAL:
        assert len(await routes()) == 1
        await _assert_unrebuildable_route(public, seed, case, job, provider_resolver())
    await _assert_ineligible_routes(seed, worker, case.vehicle.system_id, job, routes)
    denied = await force_teardown(
        public,
        replace(ctx(None, projects=()), platform_roles=frozenset({PlatformRole.PLATFORM_ADMIN})),
        system_id=str(case.vehicle.system_id),
        reason="fixture",
        resolver=resolver_for(case.vehicle),
    )
    assert denied.data["reason"] == "external_boot_teardown_authority_unresolved"
    assert len(await routes()) == 1
    refused = await teardown_system(
        public, ctx(Role.VIEWER), str(case.vehicle.system_id), resolver=resolver_for(case.vehicle)
    )
    assert refused.error_category == ErrorCategory.AUTHORIZATION_DENIED
    unchanged = await seed.execute("SELECT state,attempt FROM jobs WHERE id=%s", (job.id,))
    assert await unchanged.fetchone() == ("running", 3)
    stale = await teardown_system(
        public,
        ctx(Role.ADMIN),
        str(case.vehicle.system_id),
        resolver=resolver_for(case.vehicle),
        idempotency_key="first-enqueue",
    )
    assert stale.error_category == ErrorCategory.CONFLICT
    unchanged = await seed.execute("SELECT state,attempt FROM jobs WHERE id=%s", (job.id,))
    assert await unchanged.fetchone() == ("running", 3)
    retry = await teardown_system(
        public,
        ctx(Role.ADMIN),
        str(case.vehicle.system_id),
        resolver=resolver_for(case.vehicle),
        idempotency_key="recycle-key",
    )
    assert retry.status == "queued" and retry.object_id == str(job.id), retry
    await _assert_keyed_replay(public, seed, case, job, retry, corrupt=True)
    reclaimed = await dequeue()
    assert reclaimed.attempt == 4
    await _assert_keyed_replay(public, seed, case, reclaimed, retry)
    if cut is JournalPhase.TERMINAL:
        await seed.execute(
            "UPDATE jobs SET payload=jsonb_set(payload,'{external_boot_plan_v1}','null') "
            "WHERE id=%s",
            (case.job_id,),
        )
        for attempt in range(4, reclaimed.max_attempts + 1):
            assert reclaimed.attempt == attempt
            request = await _claim(worker, reclaimed, marker, case)
            with pytest.raises(AuthorityServiceError) as held:
                await client.service.acknowledge_takeover(client.peer, request)
            assert held.value.reason == "preparation_plan_missing"
            await client.service.close()
            client.service = restart()
            await expire()
            if attempt < reclaimed.max_attempts:
                reclaimed = await dequeue()
        await seed.execute(
            "UPDATE jobs SET payload=jsonb_set(payload,'{external_boot_plan_v1}',%s) WHERE id=%s",
            (Jsonb(plan), case.job_id),
        )
        assert len(await routes()) == 1
        for key, expected in (("recycle-key", "error"), ("second-recycle", "queued")):
            response = await teardown_system(
                public,
                ctx(Role.ADMIN),
                str(case.vehicle.system_id),
                resolver=resolver_for(case.vehicle),
                idempotency_key=key,
            )
            assert response.status == expected
            if expected == "error":
                assert response.error_category == ErrorCategory.CONFLICT
                assert len(await routes()) == 1
        reclaimed = await dequeue()
    return reclaimed


async def _refuse_unlinked_watermark(claim, repository, client, restart):
    repository.cut_at = JournalPhase.TAKEOVER_SUPERSEDED
    with pytest.raises(_AnchoredCrash):
        await client.service.acknowledge_takeover(client.peer, await claim())
    await client.service.close()
    client.service = restart()
    with pytest.raises(AuthorityServiceError) as refused:
        await client.service.acknowledge_takeover(client.peer, await claim())
    assert (refused.value.category, refused.value.reason) == (
        "journal_conflict",
        "pending_predecessor_missing",
    )


async def _refuse_changed_commit(seed, case, client, handler, worker, job, marker):
    async def replace_committed_materialization():
        await seed.execute(
            "UPDATE external_boot_activations SET materialization=jsonb_set("
            "materialization,'{extracted_vmlinuz_sha256}',%s) WHERE id=%s",
            (Jsonb("sha256:" + "7" * 64), case.vehicle.activation_id),
        )

    client.before_teardown = None
    client.before_reclaim = replace_committed_materialization
    with pytest.raises(ExternalBootAuthorityFailure) as denied:
        await handler(worker, job, marker)
    underlying = denied.value.__context__
    assert isinstance(underlying, AuthorityServiceError)
    assert underlying.reason == "suspended_state_mismatch"


@pytest.mark.parametrize(
    "cut",
    [
        "newer-before-watermark",
        "corrupt-after-ack",
        "exhausted-provider-returned",
        "exhausted-observed",
        "exhausted-marker-mismatch",
        JournalPhase.TAKEOVER_SUPERSEDED,
        JournalPhase.PROVIDER_RETURNED,
        JournalPhase.OBSERVED,
        JournalPhase.TERMINAL,
    ],
)
def test_interrupted_prepare_release_requires_predecessor_and_terminal_absence(
    migrated_url: str, authority_role_dsns: Callable[[str], str], cut: JournalPhase | str
) -> None:
    connection = partial(_authority_connection, authority_role_dsns)

    async def body(seed: AsyncConnection, worker: AsyncConnection):
        case, repository, config, provider, restart, client, ports = await _case_with_authority(
            seed, worker, connection, directory
        )
        vehicle = case.vehicle
        plan = vehicle.plan.model_dump(mode="json", by_alias=True)
        await _interrupt_boot_attempts(
            seed,
            worker,
            case,
            client,
            provider,
            ports,
            restart,
            adopt=cut is not JournalPhase.OBSERVED,
            legacy=cut is JournalPhase.TERMINAL,
        )
        client.before_teardown = partial(
            _restart_at_cut,
            cut=JournalPhase.TERMINAL if cut.startswith("exhausted-") else cut,
            repository=repository,
            client=client,
            connection=connection,
            config=config,
            restart=restart,
        )
        async with pool(authority_role_dsns("kdive_server")) as public:
            early = await release_allocation(public, ctx(Role.ADMIN), str(case.allocation_id))
            assert early.error_category == ErrorCategory.CONFLICT, early
            queued = await teardown_system(
                public,
                ctx(Role.ADMIN),
                str(vehicle.system_id),
                resolver=resolver_for(vehicle),
                idempotency_key="first-enqueue",
            )
            assert queued.status == "queued"
            if cut == "exhausted-marker-mismatch":
                # All three claims agree with this fixture's stored operation. Public dispatch
                # independently derives its teardown operation identity from the activation.
                await seed.execute(
                    "UPDATE jobs SET payload=jsonb_set(payload,"
                    "'{external_boot_authority_v1,operation_identity}',%s) WHERE id=%s",
                    (Jsonb("sha256:" + "4" * 64), queued.object_id),
                )
            if cut is JournalPhase.PROVIDER_RETURNED:
                # Queue teardown first. This later boot claim never installs a watermark.
                boot = _job(replace(case, attempt=case.attempt + 2))
                unacknowledged = await allocate_authority(
                    worker,
                    boot,
                    ExternalBootAuthorityMarkerV1.model_validate(case.marker),
                    incarnation_credential=SecretStr(case.credential),
                )
                assert unacknowledged is not None
            job = await queue.dequeue(
                worker, case.worker_incarnation, incarnation_credential=SecretStr(case.credential)
            )
            assert job is not None and str(job.id) == queued.object_id
            handler = build_operations(ports).get("teardown")
            assert handler is not None
            marker = ExternalBootAuthorityMarkerV1.model_validate(
                job.payload["external_boot_authority_v1"]
            )

            claim = partial(_claim, worker, job, marker, case)
            request = await claim()
            await _check_watermark_retry(seed, connection, case, request, client, restart, plan)
            if cut is JournalPhase.TERMINAL:
                await _reject_corrupt_chain(repository, client, request, config)
            if cut in {"exhausted-observed", "exhausted-provider-returned"}:
                inherited_phase = JournalPhase(cut.removeprefix("exhausted-"))
                await _restart_at_cut(
                    request,
                    cut=inherited_phase,
                    repository=repository,
                    client=client,
                    connection=connection,
                    config=config,
                    restart=restart,
                )
            if cut is JournalPhase.TERMINAL or cut.startswith("exhausted-"):
                job = await _retry_exhausted_teardown(
                    public,
                    seed,
                    worker,
                    case,
                    client,
                    restart,
                    job,
                    marker,
                    plan,
                    cut=cut,
                )
            if cut == "exhausted-marker-mismatch":
                assert job is None and not provider.reclaimed
                assert provider.domains == {"sibling", str(vehicle.system_id)}
                retained = await release_allocation(
                    public, ctx(Role.ADMIN), str(case.allocation_id)
                )
                assert retained.error_category == ErrorCategory.CONFLICT
                await client.service.close()
                return
            if cut in {"newer-before-watermark", "corrupt-after-ack"}:
                if cut == "newer-before-watermark":
                    await _refuse_unlinked_watermark(claim, repository, client, restart)
                else:
                    await _refuse_changed_commit(seed, case, client, handler, worker, job, marker)
                    assert provider.intent is None
                assert not provider.reclaimed
                assert provider.domains == {"sibling", str(vehicle.system_id)}
                retained = await release_allocation(
                    public, ctx(Role.ADMIN), str(case.allocation_id)
                )
                assert retained.error_category == ErrorCategory.CONFLICT
                await client.service.close()
                return

            async def require_commit_only():
                current = await seed.execute(
                    "SELECT id,generation FROM external_boot_authorities "
                    "WHERE job_id=%s AND state='current'",
                    (job.id,),
                )
                authority_row = await current.fetchone()
                assert authority_row is not None
                owner, generation = authority_row
                async with connection() as authority:
                    projection = await authority.execute(
                        "SELECT resolve_allocating_external_boot_preparation_plan(%s,%s,%s)",
                        (case.worker_incarnation, owner, generation),
                    )
                    assert set((await projection.fetchone())[0]) == {"commit"}

            client.before_reclaim = require_commit_only
            await handler(worker, job, marker)
            row = await seed.execute("SELECT state FROM systems WHERE id=%s", (vehicle.system_id,))
            assert await row.fetchone() == ("torn_down",)
            assert provider.domains == {"sibling"}
            released = await release_allocation(public, ctx(Role.ADMIN), str(case.allocation_id))
            assert released.status == "released"
        await client.service.close()

    with TemporaryDirectory(prefix="kdive-suspended-", dir=Path.home()) as directory:
        _drive(migrated_url, body, authority_role_dsns("kdive_worker"))


async def _verify_pending_route_guards(seed, case, *, intermediate_generation):
    lookup = "SELECT * FROM public.resolve_pending_activate_teardown_dispatch_binding(%s)"
    system = case.vehicle.system_id
    for statement, params in [
        (
            "UPDATE jobs SET payload=payload - 'external_boot_plan_v1' WHERE id=%s",
            (case.job_id,),
        ),
        (
            "UPDATE external_boot_authority_journal_heads SET suspended_operation="
            "suspended_operation || jsonb_build_object('request_digest',%s::text) "
            "WHERE system_id=%s",
            ("sha256:" + "7" * 64, system),
        ),
        (
            "UPDATE external_boot_authority_journal_heads SET digest=%s WHERE system_id=%s",
            ("sha256:" + "8" * 64, system),
        ),
    ]:
        async with seed.transaction(force_rollback=True):
            assert (await seed.execute(statement, params)).rowcount == 1
            assert await (await seed.execute(lookup, (system,))).fetchall() == []

    if intermediate_generation:
        async with seed.transaction(force_rollback=True):
            retired = await seed.execute(
                "UPDATE external_boot_authorities SET state='retired', acknowledged_at=now(),"
                "retired_at=now() WHERE system_id=%s AND generation=2",
                (system,),
            )
            assert retired.rowcount == 1
            assert await (await seed.execute(lookup, (system,))).fetchall() == []


async def _verify_pending_job(seed, public, case):
    async def submit(role=Role.ADMIN, key=None):
        return await teardown_system(
            public,
            ctx(role),
            str(case.vehicle.system_id),
            resolver=resolver_for(case.vehicle),
            idempotency_key=key,
        )

    assert (await submit(Role.OPERATOR)).error_category == ErrorCategory.AUTHORIZATION_DENIED
    queued = await submit(key="cleanup-refused-activation")
    assert queued.status == "queued", queued
    replay = await submit()
    assert (replay.status, replay.object_id) == ("queued", queued.object_id)
    for mutation in (
        "UPDATE jobs SET kind='power' WHERE id=%s",
        "UPDATE jobs SET payload=jsonb_set(payload,'{extra}', 'true') WHERE id=%s",
        "UPDATE jobs SET state='failed' WHERE id=%s",
    ):
        await seed.execute(mutation, (queued.object_id,))
        assert (await submit()).error_category == ErrorCategory.CONFLICT
        await seed.execute(
            "UPDATE jobs SET kind='teardown',payload=payload - 'extra',state='queued' WHERE id=%s",
            (queued.object_id,),
        )
    return queued


@pytest.mark.parametrize("retry_count", [1, 2])
def test_activate_retry_keeps_incomplete_prepare_available_for_teardown(
    migrated_url: str, authority_role_dsns: Callable[[str], str], retry_count: int
) -> None:
    connection = partial(_authority_connection, authority_role_dsns)

    async def body(seed: AsyncConnection, worker: AsyncConnection):
        case, _, config, provider, restart, client, ports = await _case_with_authority(
            seed, worker, connection, directory
        )
        await _interrupt_boot_attempts(
            seed, worker, case, client, provider, ports, restart, adopt=False
        )
        first = provider.materialized
        assert first is not None
        for index in range(1, retry_count + 1):
            retry = replace(case, attempt=case.attempt + index)
            await seed.execute(
                "UPDATE jobs SET attempt=%s WHERE id=%s", (retry.attempt, case.job_id)
            )
            with pytest.raises(AuthorityServiceError) as refused:
                await _run(
                    worker,
                    retry,
                    ports=ports,
                    require_activation_state=frozenset({ExternalBootActivationState.PREPARING}),
                    call_port=lambda _: None,
                )
            assert refused.value.category == "provider_conflict"
            assert refused.value.reason == "predecessor_not_target"
            await client.service.close()
            client.service = restart()
        assert provider.materialized == first
        records = _journal_records(config, case)
        last = next(r for r in reversed(records) if r.operation is AuthorityOperation.PREPARE)
        assert last.phase is JournalPhase.OBSERVED
        assert last.observation is not None and last.observation.category == "absent"
        assert sum(r.phase is JournalPhase.TAKEOVER_ACKNOWLEDGED for r in records) == 1
        assert records[-1].phase is (
            JournalPhase.OBSERVED if retry_count == 1 else JournalPhase.WATERMARK_INSTALLED
        )
        await _verify_pending_route_guards(seed, case, intermediate_generation=retry_count == 2)
        async with pool(authority_role_dsns("kdive_server")) as public:
            retained = await release_allocation(public, ctx(Role.ADMIN), str(case.allocation_id))
            assert retained.error_category == ErrorCategory.CONFLICT
            queued = await _verify_pending_job(seed, public, case)
            job = await queue.dequeue(
                worker, case.worker_incarnation, incarnation_credential=SecretStr(case.credential)
            )
            assert job is not None and str(job.id) == queued.object_id
            marker = ExternalBootAuthorityMarkerV1.model_validate(
                job.payload["external_boot_authority_v1"]
            )
            handler = build_operations(ports).get("teardown")
            assert handler is not None
            await handler(worker, job, marker)
            assert provider.domains == {"sibling"} and provider.reclaimed
            released = await release_allocation(public, ctx(Role.ADMIN), str(case.allocation_id))
            assert released.status == "released"
        await client.service.close()

    with TemporaryDirectory(prefix="kdive-activate-", dir=Path.home()) as directory:
        _drive(migrated_url, body, authority_role_dsns("kdive_worker"))


def test_missing_first_materialization_preserves_ordinary_admin_teardown(
    migrated_url: str, authority_role_dsns: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = partial(_authority_connection, authority_role_dsns)

    def interrupt(request):
        assert request.phase == "materialize"
        raise OSError("interrupted before materialization")

    async def body(seed, worker):
        case, _, config, provider, restart, client, ports = await _case_with_authority(
            seed, worker, connection, directory
        )
        monkeypatch.setattr(provider, "execute_preparation", interrupt)
        for attempt in (case.attempt, case.attempt + 1):
            await seed.execute("UPDATE jobs SET attempt=%s WHERE id=%s", (attempt, case.job_id))
            with pytest.raises(AuthorityServiceError) as refused:
                await _run(
                    worker,
                    replace(case, attempt=attempt),
                    ports=ports,
                    require_activation_state=frozenset({ExternalBootActivationState.PREPARING}),
                    call_port=lambda _: None,
                )
            assert refused.value.category == "provider_conflict"
            if attempt != case.attempt:
                assert refused.value.reason == "predecessor_not_target"
            await client.service.close()
            client.service = restart()
        records = _journal_records(config, case)
        assert sum(r.phase is JournalPhase.TAKEOVER_ACKNOWLEDGED for r in records) == 2
        assert provider.materialized is None and provider.domains == {"sibling"}
        async with pool(authority_role_dsns("kdive_server")) as public:
            retained = await release_allocation(public, ctx(Role.ADMIN), str(case.allocation_id))
            assert retained.error_category == ErrorCategory.CONFLICT
            queued = await teardown_system(
                public,
                ctx(Role.ADMIN),
                str(case.vehicle.system_id),
                resolver=resolver_for(case.vehicle),
            )
            assert queued.status == "queued", queued
        await client.service.close()

    with TemporaryDirectory(prefix="kdive-materialize-", dir=Path.home()) as directory:
        _drive(migrated_url, body, authority_role_dsns("kdive_worker"))


def test_historical_absent_prepare_refuses_before_worker_adopts_materialization(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    connection = partial(_authority_connection, authority_role_dsns)

    async def body(seed, worker):
        case, _, config, provider, restart, client, ports = await _case_with_authority(
            seed, worker, connection, directory
        )
        await _interrupt_boot_attempts(
            seed,
            worker,
            case,
            client,
            provider,
            ports,
            restart,
            adopt=False,
        )
        first = provider.materialized
        assert first is not None
        retry = replace(case, attempt=case.attempt + 1)
        await seed.execute("UPDATE jobs SET attempt=%s WHERE id=%s", (retry.attempt, case.job_id))
        job = _job(retry)
        marker = ExternalBootAuthorityMarkerV1.model_validate(
            job.payload["external_boot_authority_v1"]
        )
        request = await _claim(worker, job, marker, case)
        with _legacy_authority_writer():
            await client.acknowledge(request)

        before = _journal_records(config, case)
        await client.service.close()
        client.service = restart()
        with pytest.raises(AuthorityServiceError) as refused:
            await _run(
                worker,
                retry,
                ports=ports,
                require_activation_state=frozenset({ExternalBootActivationState.PREPARING}),
                call_port=lambda _: None,
            )
        assert refused.value.reason == "predecessor_not_target"
        assert provider.materialized == first
        assert _journal_records(config, case) == before
        await client.service.close()

    with TemporaryDirectory(prefix="kdive-old-prepare-", dir=Path.home()) as directory:
        _drive(migrated_url, body, authority_role_dsns("kdive_worker"))
