"""Each of the six operations, driven end to end against a real Postgres and the fault-inject port.

Charter criteria 5, 6 and 7. Every operation asserts the same four things:

1. the port method the specification's §7 table names was called, with the **persisted** recovery
   point — compared against the row read back out of the database, not against the object the test
   handed the seeder, so a handler that used its own copy would fail;
2. the returned result passes ``kdive.jobs.worker._authority_binding_matches`` against the payload
   marker, driven through that function rather than a re-implementation of its nine comparisons;
3. committing through ``queue.complete_external_boot`` returns a ``Job`` and leaves the activation
   row in the state the §7 table records;
4. the ``jobs`` row afterwards is ``succeeded``.
"""

from __future__ import annotations

import asyncio
import json
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import SecretStr, TypeAdapter

import kdive.jobs.handlers.external_boot.lifecycle as lifecycle_module  # noqa: F401
from kdive.db.remote_module_attempt_obligations import (
    ModuleAttempt,
    RemoteModuleAttemptObligationRepository,
)
from kdive.domain.capacity.state import ExternalBootActivationState, SystemState
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.external_boot_activation import (
    ExternalBootReleaseEvidenceV1,
    ExternalBootTeardownEvidenceV1,
)
from kdive.domain.external_boot_values import (
    OpaqueProviderRef,
    RecoveryPoint,
    RunningKernelObservation,
)
from kdive.domain.operations.jobs import Job, JobKind
from kdive.domain.remote_module_attempt_preparation import ModuleAttemptPreparationRequestV1
from kdive.jobs import queue
from kdive.jobs.external_boot_models import (
    ActivateResult,
    ExternalBootAuthorityConflictV1,
    ExternalBootAuthorityFailure,
    ExternalBootAuthorityFailureV1,
    ExternalBootAuthorityMarkerV1,
    ExternalBootAuthorityResultV1,
    ExternalBootAuthoritySuccessV1,
    ExternalBootDerivedTeardownCompletion,
    RecoveryAttemptResult,
    TeardownResult,
    _FailureResult,
)
from kdive.jobs.handlers.external_boot.operations import ExternalBootOperations
from kdive.jobs.handlers.external_boot.ports import ExternalBootHandlerPorts
from kdive.jobs.handlers.external_boot.registrar import build_operations
from kdive.jobs.worker import _authority_binding_matches
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.lifecycle.systems.admin import teardown_system
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.external_boot_authority.protocol import (
    AuthorityAcknowledgementV1,
    AuthorityConflictResolutionRequestV1,
    AuthorityMutationRequestV1,
    AuthorityObservationV1,
    AuthorityOperation,
    AuthorityTakeoverRequestV1,
    AuthorityTeardownMutationRequestV1,
    AuthorityTeardownProofV1,
    AuthorityTeardownResponseV1,
    canonical_teardown_proof_bytes,
    teardown_proof_digest,
)
from kdive.providers.ports.authority import AuthorityCapability
from kdive.security.authz.rbac import Role
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.db.remote_module_attempt_obligations_support import _attempt as _module_attempt
from tests.db.remote_module_attempt_obligations_support import _evidence as _module_evidence
from tests.jobs.handlers.external_boot.conftest import resolver_for, role_connection
from tests.jobs.handlers.external_boot.seeding import (
    SEEDED_READINESS_DEADLINE,
    RecordingAcknowledger,
    SeededCase,
    held,
    release_evidence,
    seed_case,
)
from tests.jobs.handlers.external_boot.support import CASES, build_job
from tests.jobs.handlers.external_boot.vehicle import Vehicle, build_vehicle
from tests.mcp import systems_support
from tests.mcp.systems_support import ctx, granted_allocation, provider_resolver, seed_system
from tests.services.external_boot.conftest import seed_activation
from tests.support.object_store import INERT_OBJECT_STORE


def _job(case: SeededCase) -> Job:
    kind = JobKind.TEARDOWN if case.purpose == "teardown" else JobKind.BOOT
    key = "system_id" if kind is JobKind.TEARDOWN else "run_id"
    value = case.vehicle.system_id if kind is JobKind.TEARDOWN else case.vehicle.run_id
    return build_job(kind, {key: str(value), "external_boot_authority_v1": case.marker}).model_copy(
        update=held(case)
    )


async def _persisted_recovery_point(conn: AsyncConnection, activation_id: Any) -> RecoveryPoint:
    """Read the recovery point back out of Postgres, so the comparison is against the row."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT recovery_point FROM external_boot_activations WHERE id = %s", (activation_id,)
        )
        row = await cur.fetchone()
    assert row is not None
    return RecoveryPoint.model_validate(row["recovery_point"])


async def _activation_row(conn: AsyncConnection, activation_id: Any) -> dict[str, Any]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT state, cleanup_complete FROM external_boot_activations WHERE id = %s",
            (activation_id,),
        )
        row = await cur.fetchone()
    assert row is not None
    return dict(row)


async def _one(conn: AsyncConnection, sql: LiteralString, args: tuple[Any, ...]) -> dict[str, Any]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql, args)
        row = await cur.fetchone()
    assert row is not None
    return dict(row)


async def _job_state(conn: AsyncConnection, job_id: Any) -> str:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT state FROM jobs WHERE id = %s", (job_id,))
        row = await cur.fetchone()
    assert row is not None
    return str(row["state"])


async def _system_state(conn: AsyncConnection, system_id: Any) -> str:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT state FROM systems WHERE id = %s", (system_id,))
        row = await cur.fetchone()
    assert row is not None
    return str(row["state"])


async def _seed_core_owned_teardown_rows(conn: AsyncConnection, case: SeededCase) -> None:
    await conn.execute(
        "INSERT INTO snapshots (system_id,name,include_memory,state,principal,project) "
        "VALUES (%s,'before-teardown',false,'available','p','proj')",
        (case.vehicle.system_id,),
    )
    await conn.execute(
        "INSERT INTO system_bootstrap_keys (system_id,private_key,public_key) "
        "VALUES (%s,'private-test-key','public-test-key')",  # pragma: allowlist secret
        (case.vehicle.system_id,),
    )


async def _core_owned_teardown_row_counts(
    conn: AsyncConnection, case: SeededCase
) -> tuple[int, int]:
    snapshots = await _one(
        conn,
        "SELECT count(*) AS count FROM snapshots WHERE system_id = %s",
        (case.vehicle.system_id,),
    )
    keys = await _one(
        conn,
        "SELECT count(*) AS count FROM system_bootstrap_keys WHERE system_id = %s",
        (case.vehicle.system_id,),
    )
    return int(snapshots["count"]), int(keys["count"])


class _VehicleExecutor:
    def __init__(self, vehicle: Vehicle) -> None:
        self.vehicle = vehicle

    async def execute(self, request: AuthorityMutationRequestV1) -> AuthorityObservationV1:
        authority = OpaqueProviderRef(
            ref=f"authority/{request.authority_id}/{request.generation}/{request.attempt_id}"
        )
        operation = request.operation.value
        if operation == "activate":
            self.vehicle.port.activate(self.vehicle.recovery_point, authority)
            self.vehicle.port.observe(self.vehicle.recovery_point, authority)
            category = "target"
        elif operation in {"recover", "resolve-conflict"}:
            self.vehicle.port.recover(self.vehicle.recovery_point, authority)
            self.vehicle.port.observe(self.vehicle.recovery_point, authority)
            category = "source"
        elif operation == "release":
            self.vehicle.port.observe(self.vehicle.recovery_point, authority)
            category = "source"
        else:
            self.vehicle.port.cleanup(self.vehicle.recovery_point, authority)
            category = "absent"
        category = getattr(self.vehicle.port, "authority_category", category)
        return AuthorityObservationV1(
            observation_id=uuid4(), category=category, composite_state="sha256:" + "8" * 64
        )

    async def observe(self, request: AuthorityMutationRequestV1) -> AuthorityObservationV1:
        return AuthorityObservationV1(
            observation_id=uuid4(),
            category="source",
            composite_state=getattr(self.vehicle.port, "observed_composite", "sha256:" + "8" * 64),
        )

    async def execute_conflict_resolution(
        self, request: AuthorityConflictResolutionRequestV1
    ) -> AuthorityObservationV1:
        return await self.execute(request)


class _ReceiptExecutor(_VehicleExecutor):
    """Model the authority journal's terminal-observation replay at the handler boundary."""

    def __init__(self, vehicle: Vehicle) -> None:
        super().__init__(vehicle)
        self.observations: dict[str, AuthorityObservationV1] = {}
        self.mutations = 0

    async def execute(self, request: AuthorityMutationRequestV1) -> AuthorityObservationV1:
        recorded = self.observations.get(request.operation_identity)
        if recorded is not None:
            return recorded
        if request.operation.value != "release":
            self.mutations += 1
        observation = await super().execute(request)
        self.observations[request.operation_identity] = observation
        return observation


class _TeardownExecutor:
    def __init__(self, conn: AsyncConnection, *, retained_quarantine: bool = False) -> None:
        self._conn = conn
        self._retained_quarantine = retained_quarantine

    async def execute_teardown(
        self, request: AuthorityTeardownMutationRequestV1
    ) -> AuthorityTeardownResponseV1:
        release = None
        if not self._retained_quarantine:
            async with self._conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    "SELECT release_identity FROM external_boot_reservation_releases "
                    "WHERE activation_id = %s",
                    (request.activation_id,),
                )
                release = await cursor.fetchone()
                if release is not None:
                    await cursor.execute(
                        "UPDATE external_boot_activations SET state = 'recovered', "
                        "cleanup_complete = true, cleanup_evidence = %s::jsonb WHERE id = %s",
                        (
                            json.dumps(
                                {
                                    "schema": "external-boot-cleanup-evidence-v1",
                                    "activation_id": str(request.activation_id),
                                    "system_id": str(request.system_id),
                                    "release_identity": release["release_identity"],
                                    "mode": "ordinary",
                                    "completed_at": "2026-09-06T00:00:00Z",
                                }
                            ),
                            request.activation_id,
                        ),
                    )
                else:
                    await cursor.execute(
                        "SELECT store_identity, owner_key, reserved_bytes "
                        "FROM external_boot_reservations WHERE activation_id = %s",
                        (request.activation_id,),
                    )
                    reservation = await cursor.fetchone()
                    assert reservation is not None
        proof_value: dict[str, Any]
        if self._retained_quarantine:
            proof_value = {"disposition": "retained_quarantine"}
        elif release is not None:
            proof_value = {
                "disposition": "complete_released",
                "teardown_evidence": {
                    "schema": "external-boot-teardown-evidence-v1",
                    "system_id": str(request.system_id),
                    "system_state": "torn_down",
                    "observed_at": "2026-09-06T00:00:00Z",
                },
            }
        else:
            teardown = {
                "schema": "external-boot-teardown-evidence-v1",
                "system_id": str(request.system_id),
                "system_state": "torn_down",
                "observed_at": "2026-09-06T00:00:00Z",
            }
            release_value = {
                "schema": "external-boot-release-evidence-v1",
                "activation_id": str(request.activation_id),
                "system_id": str(request.system_id),
                "store_identity": {"ref": reservation["store_identity"]},
                "owner_key": {"ref": reservation["owner_key"]},
                "reserved_bytes": reservation["reserved_bytes"],
                "enumeration_complete": True,
                "objects": [],
                "verified_at": "2026-08-29T00:00:00Z",
            }
            release_identity = ExternalBootReleaseEvidenceV1.model_validate(release_value).identity
            teardown_identity = ExternalBootTeardownEvidenceV1.model_validate(teardown).identity
            proof_value = {
                "disposition": "complete_ready",
                "teardown_evidence": teardown,
                "release_evidence": release_value,
                "release_identity": release_identity,
                "cleanup_evidence": {
                    "schema": "external-boot-cleanup-evidence-v1",
                    "activation_id": str(request.activation_id),
                    "system_id": str(request.system_id),
                    "release_identity": release_identity,
                    "mode": "system_teardown",
                    "teardown_identity": teardown_identity,
                    "completed_at": "2026-09-06T00:00:00Z",
                },
            }
        proof = TypeAdapter(AuthorityTeardownProofV1).validate_python(proof_value)
        response = AuthorityTeardownResponseV1(
            observation=AuthorityObservationV1(
                observation_id=uuid4(),
                category="conflict" if self._retained_quarantine else "absent",
                composite_state=teardown_proof_digest(proof),
            ),
            proof=proof,
            journal_sequence=2,
            journal_digest="sha256:" + "8" * 64,
        )
        await self._conn.execute(
            "INSERT INTO external_boot_authority_journal_heads "
            "(authority_instance,system_id,sequence,digest,phase,authority_id,generation,"
            "operation_identity,head_record) VALUES (%s,%s,%s,%s,'terminal',%s,%s,%s,%s) "
            "ON CONFLICT (authority_instance,system_id) DO UPDATE SET sequence=excluded.sequence,"
            "digest=excluded.digest,phase=excluded.phase,authority_id=excluded.authority_id,"
            "generation=excluded.generation,operation_identity=excluded.operation_identity,"
            "head_record=excluded.head_record",
            (
                request.authority_instance,
                request.system_id,
                response.journal_sequence,
                response.journal_digest,
                request.authority_id,
                request.generation,
                request.operation_identity,
                Jsonb({"observation": response.observation.model_dump(mode="json", by_alias=True)}),
            ),
        )
        return response


class _DisconnectedTeardownExecutor:
    async def execute_teardown(
        self, _request: AuthorityTeardownMutationRequestV1
    ) -> AuthorityTeardownResponseV1:
        raise OSError("authority transport disconnected")


def _ports(
    case: SeededCase, vehicle: Vehicle, dsns: Callable[[str], str]
) -> ExternalBootHandlerPorts:
    return ExternalBootHandlerPorts(
        resolver=resolver_for(vehicle),
        incarnation_credential=SecretStr(case.credential),
        secret_registry=SecretRegistry(),
        acknowledger=RecordingAcknowledger(dsns("kdive_provider_authority")),
        authority_executor=_VehicleExecutor(vehicle),
        artifact_store=INERT_OBJECT_STORE,
    )


async def _durable_rows(conn: AsyncConnection, activation_id: Any) -> tuple[Any, Any]:
    activation = await _one(
        conn,
        "SELECT to_jsonb(a) - 'updated_at' AS value "
        "FROM external_boot_activations AS a WHERE id = %s",
        (activation_id,),
    )
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT to_jsonb(r) - 'updated_at' AS value "
            "FROM external_boot_recovery_attempts AS r WHERE activation_id = %s "
            "ORDER BY attempt_id",
            (activation_id,),
        )
        attempts = [row["value"] for row in await cur.fetchall()]
    return activation["value"], attempts


@pytest.mark.parametrize("operation", ["activate", "recover", "cleanup"])
def test_post_provider_interruption_replays_without_a_second_mutation(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    operation: str,
) -> None:
    """A lost core finalizer converges from the authority receipt exactly once."""
    spec = CASES[operation]

    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        executor = _ReceiptExecutor(case.vehicle)
        ports = ExternalBootHandlerPorts(
            resolver=resolver_for(case.vehicle),
            incarnation_credential=SecretStr(case.credential),
            secret_registry=SecretRegistry(),
            acknowledger=RecordingAcknowledger(authority_role_dsns("kdive_provider_authority")),
            authority_executor=executor,
        )
        handler = build_operations(ports).get(operation)
        assert handler is not None
        marker = ExternalBootAuthorityMarkerV1.model_validate(case.marker)
        job = _job(case)

        async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
            # The first worker disappears after the provider authority returns.
            await handler(worker, job, marker)
            replayed = await handler(worker, job, marker)
            expected_mutations = 0 if operation == "release" else 1
            assert executor.mutations == expected_mutations
            assert len(executor.observations) == 1
            readiness_reads = ["observe", "observe"] if operation == "activate" else []
            assert case.vehicle.port.calls == [*spec["port_calls"], *readiness_reads]

            assert isinstance(replayed, ExternalBootAuthoritySuccessV1)
            committed = await queue.complete_external_boot(
                worker,
                job,
                replayed,
                incarnation_credential=SecretStr(case.credential),
            )
            assert isinstance(committed, queue.ExternalBootCommitOutcome)
            before = await _durable_rows(seed, case.vehicle.activation_id)

            # Exact finalizer replay must not duplicate durable effects or leak a transition.
            await queue.complete_external_boot(
                worker,
                job,
                replayed,
                incarnation_credential=SecretStr(case.credential),
            )
            after = await _durable_rows(seed, case.vehicle.activation_id)

        assert before == after
        assert executor.mutations == expected_mutations
        assert before[0]["state"] == spec["after"]
        if operation == "release":
            row = await _one(
                seed,
                "SELECT count(*) AS count FROM external_boot_reservation_releases "
                "WHERE activation_id = %s",
                (case.vehicle.activation_id,),
            )
            assert row["count"] == 1

    _drive(migrated_url, authority_role_dsns, operation, body)


async def _run_operation(
    dsns: Callable[[str], str],
    seed: AsyncConnection,
    case: SeededCase,
    operation: str,
    *,
    registry: SecretRegistry | None = None,
) -> ExternalBootAuthoritySuccessV1:
    result = await _run_to_terminal(dsns, seed, case, operation, registry=registry)
    assert isinstance(result, ExternalBootAuthoritySuccessV1)
    return result


async def _run_to_terminal(
    dsns: Callable[[str], str],
    seed: AsyncConnection,
    case: SeededCase,
    operation: str,
    *,
    registry: SecretRegistry | None = None,
) -> ExternalBootAuthoritySuccessV1 | ExternalBootAuthorityConflictV1:
    ports = _ports(case, case.vehicle, dsns)
    if operation == "teardown":
        ports = replace(ports, teardown_executor=_TeardownExecutor(seed))
    if registry is not None:
        ports = replace(
            ports,
            secret_registry=registry,
            clock=lambda: datetime(2026, 9, 4, tzinfo=UTC),
        )
    operations = build_operations(ports)
    handler = operations.get(operation)
    assert handler is not None
    async with await role_connection(dsns("kdive_worker")) as worker:
        result = await handler(
            worker, _job(case), ExternalBootAuthorityMarkerV1.model_validate(case.marker)
        )
        if result.result.operation == "recovery-attempt":
            assert isinstance(result, ExternalBootAuthoritySuccessV1)
            committed = await queue.complete_external_boot(
                worker,
                _job(case),
                result,
                incarnation_credential=SecretStr(case.credential),
            )
            assert isinstance(committed, queue.ExternalBootCommitOutcome)
            assert committed.continue_claim is True
            result = await handler(
                worker, _job(case), ExternalBootAuthorityMarkerV1.model_validate(case.marker)
            )
        return result
    del seed


def _drive(
    migrated_url: str,
    dsns: Callable[[str], str],
    operation: str,
    body: Callable[[AsyncConnection, SeededCase], Awaitable[None]],
) -> None:
    spec = CASES[operation]

    async def _main() -> None:
        vehicle = build_vehicle()
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as seed:
            case = await seed_case(
                seed,
                vehicle,
                purpose=spec["purpose"],
                operation=operation,
                activation_state=spec["activation_state"],
                **spec["seed"],
            )
            await body(seed, case)

    asyncio.run(_main())


@pytest.mark.parametrize("operation", [operation for operation in CASES if operation != "release"])
def test_operation_calls_its_port_commits_and_leaves_the_job_succeeded(
    migrated_url: str, authority_role_dsns: Callable[[str], str], operation: str
) -> None:
    spec = CASES[operation]

    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        persisted = await _persisted_recovery_point(seed, case.vehicle.activation_id)

        result = await _run_operation(authority_role_dsns, seed, case, operation)

        # 1. the §7 port call, against the row's recovery point rather than the test's object
        readiness_reads = ["observe"] if operation == "activate" else []
        if operation == "teardown":
            assert case.vehicle.port.calls == []
        else:
            assert case.vehicle.port.calls == [*spec["port_calls"], *readiness_reads]
            assert case.vehicle.port.recoveries[0] == persisted

        # 2. criterion 7, through the worker's own gate
        marker = ExternalBootAuthorityMarkerV1.model_validate(case.marker)
        assert _authority_binding_matches(marker, result) is True

        # 3. criterion 5. The result is passed to the commit **as the handler returned it**, not
        # re-validated into the success subclass first: `_commit_external_result` dispatches on
        # isinstance, and a bare ExternalBootAuthorityResultV1 is logged as an "untyped result
        # variant" and written nowhere. Converting here would make this test more permissive than
        # the worker and hide exactly that — which it did, until the end-to-end test caught it.
        assert isinstance(result, ExternalBootAuthoritySuccessV1)
        if operation != "teardown":
            async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
                committed = await queue.complete_external_boot(
                    worker,
                    _job(case),
                    result,
                    incarnation_credential=SecretStr(case.credential),
                )
            assert isinstance(committed, queue.ExternalBootCommitOutcome)
        row = await _activation_row(seed, case.vehicle.activation_id)
        assert row["state"] == ("torn_down" if operation == "teardown" else spec["after"])
        if operation == "resolve-conflict":
            observed = await _one(
                seed,
                "SELECT observed_composite_state FROM external_boot_recovery_attempts "
                "WHERE activation_id = %s ORDER BY attempt_number DESC LIMIT 1",
                (case.vehicle.activation_id,),
            )
            assert observed["observed_composite_state"] == "sha256:" + "8" * 64

        # 4. criterion 6, applied half
        assert await _job_state(seed, case.job_id) == "succeeded"

    _drive(migrated_url, authority_role_dsns, operation, body)


def test_resolve_conflict_refuses_changed_observation_before_provider_mutation(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        case.vehicle.port.__dict__["observed_composite"] = "sha256:" + "9" * 64

        with pytest.raises(ExternalBootAuthorityFailure) as raised:
            await _run_operation(authority_role_dsns, seed, case, "resolve-conflict")

        failure = raised.value.result.result
        assert isinstance(failure, _FailureResult)
        assert failure.error_category == "stale_handle"
        assert case.vehicle.port.calls == []
        row = await _activation_row(seed, case.vehicle.activation_id)
        assert row["state"] == "recovery_conflict"

    _drive(migrated_url, authority_role_dsns, "resolve-conflict", body)


def test_activate_reuses_the_persisted_readiness_deadline(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    """Retries carry forward the row's absolute deadline instead of extending it."""

    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        result = await _run_operation(authority_role_dsns, seed, case, "activate")

        payload = result.result
        assert isinstance(payload, ActivateResult)
        assert payload.activation_readiness_deadline == SEEDED_READINESS_DEADLINE

    _drive(migrated_url, authority_role_dsns, "activate", body)


def test_cleanup_marks_the_activation_cleanup_complete(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        result = await _run_operation(authority_role_dsns, seed, case, "cleanup")
        async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
            await queue.complete_external_boot(
                worker,
                _job(case),
                result,
                incarnation_credential=SecretStr(case.credential),
            )

        assert (await _activation_row(seed, case.vehicle.activation_id))["cleanup_complete"] is True

    _drive(migrated_url, authority_role_dsns, "cleanup", body)


def _teardown_evidence(system_id: UUID) -> dict[str, Any]:
    return {
        "schema": "external-boot-teardown-evidence-v1",
        "system_id": str(system_id),
        "system_state": "torn_down",
        "observed_at": "2026-09-06T00:00:00Z",
    }


def _drive_system_teardown_cleanup(
    migrated_url: str,
    body: Callable[[AsyncConnection, SeededCase], Awaitable[None]],
    *,
    with_teardown_evidence: bool,
) -> None:
    """A failed recovery whose System teardown already recorded its release (#3321)."""

    async def _main() -> None:
        vehicle = build_vehicle()
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as seed:
            case = await seed_case(
                seed,
                vehicle,
                purpose="release",
                operation="cleanup",
                activation_state="recovery_failed",
                attempt_state="failed",
            )
            release = release_evidence(vehicle)
            await seed.execute(
                "INSERT INTO external_boot_reservation_releases "
                "(activation_id, store_identity, owner_key, reserved_bytes, release_identity, "
                "release_evidence, teardown_evidence) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    vehicle.activation_id,
                    release["store_identity"]["ref"],
                    release["owner_key"]["ref"],
                    release["reserved_bytes"],
                    ExternalBootReleaseEvidenceV1.model_validate(release).identity,
                    Jsonb(release),
                    Jsonb(_teardown_evidence(vehicle.system_id))
                    if with_teardown_evidence
                    else None,
                ),
            )
            if with_teardown_evidence:
                await seed.execute(
                    "UPDATE external_boot_activations SET teardown_evidence = %s WHERE id = %s",
                    (Jsonb(_teardown_evidence(vehicle.system_id)), vehicle.activation_id),
                )
            await seed.execute(
                "UPDATE systems SET state = 'torn_down' WHERE id = %s", (vehicle.system_id,)
            )
            await body(seed, case)

    asyncio.run(_main())


def test_system_teardown_cleanup_names_the_persisted_teardown_evidence(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    """The commit accepts only the recorded teardown evidence's canonical identity."""

    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        result = await _run_operation(authority_role_dsns, seed, case, "cleanup")
        evidence = cast(Any, result.result).evidence
        assert evidence.mode == "system_teardown"
        assert evidence.teardown_identity == (
            ExternalBootTeardownEvidenceV1.model_validate(
                _teardown_evidence(case.vehicle.system_id)
            ).identity
        )
        async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
            await queue.complete_external_boot(
                worker,
                _job(case),
                result,
                incarnation_credential=SecretStr(case.credential),
            )

        assert (await _activation_row(seed, case.vehicle.activation_id))["cleanup_complete"] is True

    _drive_system_teardown_cleanup(migrated_url, body, with_teardown_evidence=True)


def test_system_teardown_cleanup_without_teardown_evidence_refuses_before_the_port(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        with pytest.raises(CategorizedError, match="requires recorded teardown evidence"):
            await _run_operation(authority_role_dsns, seed, case, "cleanup")

        assert case.vehicle.port.calls == []

    _drive_system_teardown_cleanup(migrated_url, body, with_teardown_evidence=False)


@pytest.mark.parametrize(
    "field", ["activation_id", "run_id", "system_id", "plan_identity", "operation_identity"]
)
def test_a_mismatched_result_is_rejected_before_the_commit(
    migrated_url: str, authority_role_dsns: Callable[[str], str], field: str
) -> None:
    """Criterion 7's second half: the worker's gate refuses, so the commit is never attempted."""

    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        result = await _run_operation(authority_role_dsns, seed, case, "activate")
        marker = ExternalBootAuthorityMarkerV1.model_validate(case.marker)
        mutated = result.model_copy(update={field: _other(field, result)})

        assert _authority_binding_matches(marker, result) is True
        assert _authority_binding_matches(marker, mutated) is False

    _drive(migrated_url, authority_role_dsns, "activate", body)


def _other(field: str, result: ExternalBootAuthorityResultV1) -> Any:
    from uuid import uuid4

    if field == "plan_identity":
        return "sha256:" + "9" * 64
    if field == "operation_identity":
        return f"not-{result.operation_identity}"
    return uuid4()


class _DisagreeingObserver:
    """Delegates everything but returns a kernel observation the materialization does not record."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.calls = inner.calls
        self.recoveries = inner.recoveries

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def observe(self, recovery: Any, authority: Any) -> RunningKernelObservation:
        self.calls.append("observe")
        self.recoveries.append(recovery)
        real = self._inner._inner.observe(recovery, authority)
        return real.model_copy(
            update={"identity": real.identity.model_copy(update={"release": "6.9.0-imposter"})}
        )


class _CmdlineObserver(_DisagreeingObserver):
    def __init__(self, inner: Any, observed: bytes, expected: bytes = b"abc") -> None:
        super().__init__(inner)
        self._observed = observed
        self._expected = expected

    def observe(self, recovery: Any, authority: Any) -> RunningKernelObservation:
        real = self._inner._inner.observe(recovery, authority)
        return real.model_copy(
            update={"cmdline": self._observed, "expected_cmdline": self._expected}
        )


@pytest.mark.parametrize("observed", [b"abc", b"ab", b"acb", b"abcd"])
def test_core_compares_exact_command_line_bytes(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    observed: bytes,
) -> None:
    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        observer = _CmdlineObserver(case.vehicle.port, observed)
        case.vehicle.port.__dict__["observe"] = observer.observe
        if observed == b"abc":
            await _run_operation(authority_role_dsns, seed, case, "activate")
            return
        with pytest.raises(ExternalBootAuthorityFailure) as caught:
            await _run_operation(authority_role_dsns, seed, case, "activate")
        result = caught.value.result.result
        assert isinstance(result, _FailureResult)
        assert result.error_category.value == "readiness_failure"
        assert result.terminal is True
        assert result.failure_context.cmdline_mismatch is not None

    _drive(migrated_url, authority_role_dsns, "activate", body)


_SECRET_PREFIX = b"mist veil\\key west-privatevalue wxyz wvwvw \x00\x01\xff\\ \xc3\xa9 "
_REDACTED_PREFIX = "[REDACTED] " * 5 + "\\x00\\x01\\xFF\\\\ é "


@pytest.mark.parametrize(
    ("expected", "observed", "rendered_expected", "rendered_observed", "offset"),
    [
        (_SECRET_PREFIX + b"ab", _SECRET_PREFIX + b"a", "ab", "a", len(_SECRET_PREFIX) + 1),
        (_SECRET_PREFIX + b"a", _SECRET_PREFIX + b"ab", "a", "ab", len(_SECRET_PREFIX) + 1),
        (
            _SECRET_PREFIX + b"a=1 b=2",
            _SECRET_PREFIX + b"b=2 a=1",
            "a=1 b=2",
            "b=2 a=1",
            len(_SECRET_PREFIX),
        ),
        (
            _SECRET_PREFIX + "é".encode(),
            _SECRET_PREFIX + "ê".encode(),
            "é",
            "ê",
            len(_SECRET_PREFIX) + 1,
        ),
        (
            b"A " + b"Q" * 818 + b"\xff" + "é€🙂tail".encode(),
            b"B " + b"Q" * 818 + b"\xff" + "é€🙂tail".encode(),
            "A " + "[REDACTED]" * 818 + "\\xFFé€",
            "B " + "[REDACTED]" * 818 + "\\xFFé€",
            0,
        ),
    ],
    ids=["truncated", "appended", "reordered", "utf8-byte-offset", "utf8-render-bound"],
)
def test_cmdline_failure_redacts_before_authority_persistence(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    expected: bytes,
    observed: bytes,
    rendered_expected: str,
    rendered_observed: str,
    offset: int,
) -> None:
    if expected.startswith(_SECRET_PREFIX):
        rendered_expected = _REDACTED_PREFIX + rendered_expected
        rendered_observed = _REDACTED_PREFIX + rendered_observed
    context = {
        "phase": "commit",
        "cmdline_mismatch": {
            "schema": "external-boot-cmdline-mismatch-v1",
            "expected_cmdline": rendered_expected,
            "observed_cmdline": rendered_observed,
            "first_differing_byte": offset,
        },
    }

    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        registry = SecretRegistry()
        for secret in ("mist", "veil\\key", "Q", "west-", "west-privatevalue", "wxy", "xyz", "wvw"):
            registry.register(secret, scope=None)
        observer = _CmdlineObserver(case.vehicle.port, observed, expected)
        case.vehicle.port.__dict__["observe"] = observer.observe
        with pytest.raises(ExternalBootAuthorityFailure) as caught:
            await _run_operation(authority_role_dsns, seed, case, "activate", registry=registry)
        carrier = caught.value.result
        assert carrier.result.model_dump(mode="json", by_alias=True, exclude_none=True) == {
            "schema": "external-boot-authority-result-v1",
            "operation": "fail",
            "error_category": "readiness_failure",
            "failure_context": context,
            "terminal": True,
            "recovery_readiness_deadline": "2026-09-04T00:05:00Z",
        }
        assert _authority_binding_matches(
            ExternalBootAuthorityMarkerV1.model_validate(case.marker), carrier
        )
        assert caught.value.__cause__ is None
        assert caught.value.__suppress_context__ is True
        exception_text = "".join(traceback.format_exception_only(caught.value))
        for secret in registry.snapshot():
            assert secret not in exception_text
            assert secret not in carrier.model_dump_json(by_alias=True)
        for text in (rendered_expected, rendered_observed):
            assert len(text.encode()) <= 8192
            assert not any(ord(character) < 0x20 for character in text)
        if offset == 0:
            assert len(rendered_expected.encode()) == len(rendered_observed.encode()) == 8191
        async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
            committed = await queue.fail_external_boot(
                worker, _job(case), carrier, incarnation_credential=SecretStr(case.credential)
            )
        assert isinstance(committed, Job)
        assert ToolResponse.from_job(committed).data == {"kind": "boot", **context}
        row = await _one(
            seed, "SELECT state, failure_context FROM jobs WHERE id = %s", (case.job_id,)
        )
        assert row == {"state": "failed", "failure_context": context}
        activation = await _one(
            seed,
            "SELECT state, current_attempt_id FROM external_boot_activations WHERE id = %s",
            (case.vehicle.activation_id,),
        )
        assert activation == {"state": "recovering", "current_attempt_id": carrier.authority_id}
        attempt = await _one(
            seed,
            "SELECT count(*) AS count, min(state) AS state, "
            "min(recovery_readiness_deadline) AS deadline "
            "FROM external_boot_recovery_attempts WHERE activation_id = %s",
            (case.vehicle.activation_id,),
        )
        assert attempt == {
            "count": 1,
            "state": "recovering",
            "deadline": datetime(2026, 9, 4, 0, 5, tzinfo=UTC),
        }
        async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
            await queue.fail_external_boot(
                worker, _job(case), carrier, incarnation_credential=SecretStr(case.credential)
            )
        repeated = await _one(
            seed,
            "SELECT count(*) AS count FROM external_boot_recovery_attempts "
            "WHERE activation_id = %s",
            (case.vehicle.activation_id,),
        )
        assert repeated["count"] == 1

    _drive(migrated_url, authority_role_dsns, "activate", body)


@pytest.mark.parametrize("operation", ["activate", "recover", "resolve-conflict"])
def test_a_disagreeing_kernel_observation_refuses_to_emit_terminal_evidence(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    operation: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A non-terminal authority category cannot be promoted to lifecycle evidence."""
    spec = CASES[operation]

    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        case.vehicle.port.__dict__["authority_category"] = "unreadable"

        with pytest.raises(ExternalBootAuthorityFailure) as excinfo:
            await _run_operation(authority_role_dsns, seed, case, operation)

        payload = excinfo.value.result.result
        assert isinstance(payload, _FailureResult)
        assert payload.failure_context.phase == "commit"
        assert payload.failure_context.model_dump(exclude_none=True) == {"phase": "commit"}
        warnings = [
            record
            for record in caplog.records
            if record.name == "kdive.jobs.handlers.external_boot.runner"
        ]
        assert len(warnings) == 1
        warning = warnings[0].getMessage()
        assert str(case.job_id) in warning
        assert str(case.vehicle.activation_id) in warning
        assert "phase=commit" in warning
        assert "exception=CategorizedError" in warning
        assert f"authority observed 'unreadable' for {operation!r}" in warning
        assert "authority observed" not in excinfo.value.result.model_dump_json(by_alias=True)
        # The mutation happened; what is refused is *recording* it as a good terminal state.
        row = await _activation_row(seed, case.vehicle.activation_id)
        expected_state = (
            "recovering" if operation == "resolve-conflict" else spec["activation_state"]
        )
        assert row["state"] == expected_state

    _drive(migrated_url, authority_role_dsns, operation, body)


@pytest.mark.parametrize("category", ["conflict", "mixed"])
@pytest.mark.parametrize("operation", ["activate", "recover", "resolve-conflict"])
def test_a_conflict_observation_is_carried_to_the_conflict_commit(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    operation: str,
    category: str,
) -> None:
    """ADR-0805: a conflict is carried as the authority observed it, never as terminal evidence."""
    spec = CASES[operation]

    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        case.vehicle.port.__dict__["authority_category"] = category

        result = await _run_to_terminal(authority_role_dsns, seed, case, operation)

        assert isinstance(result, ExternalBootAuthorityConflictV1)
        evidence = result.result.model_dump(mode="json", by_alias=True)["evidence"]
        assert evidence["composite_state"] == "sha256:" + "8" * 64
        assert evidence["activation_id"] == str(case.vehicle.activation_id)
        assert result.admitted_operation == operation
        row = await _activation_row(seed, case.vehicle.activation_id)
        expected_state = (
            "recovering" if operation == "resolve-conflict" else spec["activation_state"]
        )
        assert row["state"] == expected_state

    _drive(migrated_url, authority_role_dsns, operation, body)


def test_a_terminal_failure_result_leaves_the_job_failed(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    """Criterion 6's not-applied half. Neither arm leaves the ``jobs`` row ``running``."""

    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        result = await _run_operation(authority_role_dsns, seed, case, "activate")
        # `admitted_operation` stays the admission the job was claimed under, not the commit point:
        # the commit re-checks it against both the authority row's `operation` and the payload
        # marker's, and `_authority_binding_matches` compares it to `marker.operation`. Only the
        # nested result payload's `operation` becomes `fail`.
        failure = ExternalBootAuthorityFailureV1.model_validate(
            result.model_dump(by_alias=True)
            | {
                "result": {
                    "schema": "external-boot-authority-result-v1",
                    "operation": "fail",
                    "error_category": "infrastructure_failure",
                    "failure_context": {"phase": "provider-call"},
                    "terminal": True,
                },
            }
        )

        async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
            committed = await queue.fail_external_boot(
                worker,
                _job(case),
                failure,
                incarnation_credential=SecretStr(case.credential),
            )

        assert committed is not None
        assert await _job_state(seed, case.job_id) == "failed"

    _drive(migrated_url, authority_role_dsns, "activate", body)


def test_an_authority_superseded_commit_terminalizes_once_in_the_classifying_transaction(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    """Authority loss is classified and finalized without replaying the same stale carrier."""

    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        result = await _run_operation(authority_role_dsns, seed, case, "activate")
        # A generation the authority row does not hold makes the commit's binding re-check fail.
        stale = ExternalBootAuthoritySuccessV1.model_validate(
            result.model_dump(by_alias=True) | {"generation": result.generation + 1}
        )

        async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
            committed = await queue.complete_external_boot(
                worker, _job(case), stale, incarnation_credential=SecretStr(case.credential)
            )

        assert isinstance(committed, queue.ExternalBootCommitOutcome)
        assert committed.job.state.value == "failed"
        assert committed.continue_claim is False
        assert committed.job.error_category == "stale_handle"
        assert await _job_state(seed, case.job_id) == "failed"
        async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
            replay = await queue.complete_external_boot(
                worker, _job(case), stale, incarnation_credential=SecretStr(case.credential)
            )
        assert replay is queue.ExternalBootCommitStatus.SUPERSEDED

    _drive(migrated_url, authority_role_dsns, "activate", body)


def test_observed_identity_stale_terminalizes_once_in_the_classifying_transaction(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        result = await _run_operation(authority_role_dsns, seed, case, "activate")
        stale = ExternalBootAuthoritySuccessV1.model_validate(
            result.model_dump(by_alias=True) | {"plan_identity": "sha256:" + "f" * 64}
        )

        async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
            committed = await queue.complete_external_boot(
                worker, _job(case), stale, incarnation_credential=SecretStr(case.credential)
            )

        assert isinstance(committed, queue.ExternalBootCommitOutcome)
        assert committed.job.state.value == "failed"
        assert committed.continue_claim is False
        assert committed.job.error_category == "stale_handle"
        assert await _job_state(seed, case.job_id) == "failed"
        async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
            replay = await queue.complete_external_boot(
                worker, _job(case), stale, incarnation_credential=SecretStr(case.credential)
            )
        assert replay is queue.ExternalBootCommitStatus.SUPERSEDED

    _drive(migrated_url, authority_role_dsns, "activate", body)


def test_teardown_consumes_the_typed_authority_response_and_terminal_head(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    """The handler persists the exact typed proof accepted by the authenticated terminal head."""

    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        await _seed_core_owned_teardown_rows(seed, case)
        result = await _run_operation(authority_role_dsns, seed, case, "teardown")
        assert isinstance(result, ExternalBootDerivedTeardownCompletion)
        assert result.result.operation == "teardown"
        response = result.result.response

        receipt = await _one(
            seed,
            "SELECT proof_bytes, proof_digest, disposition, consumed "
            "FROM external_boot_teardown_receipts WHERE root_authority_id = %s",
            (result.authority_id,),
        )
        head = await _one(
            seed,
            "SELECT sequence, digest, head_record FROM external_boot_authority_journal_heads "
            "WHERE authority_instance = %s AND system_id = %s",
            (result.authority_instance, result.system_id),
        )
        assert receipt == {
            "proof_bytes": canonical_teardown_proof_bytes(response.proof),
            "proof_digest": response.observation.composite_state,
            "disposition": "complete_released",
            "consumed": True,
        }
        assert (head["sequence"], head["digest"]) == (
            response.journal_sequence,
            response.journal_digest,
        )
        assert (result.journal_sequence, result.journal_digest) == (
            response.journal_sequence,
            response.journal_digest,
        )
        assert head["head_record"]["observation"] == response.observation.model_dump(
            mode="json", by_alias=True
        )
        assert await _system_state(seed, case.vehicle.system_id) == "torn_down"
        assert await _job_state(seed, case.job_id) == "succeeded"
        assert await _core_owned_teardown_row_counts(seed, case) == (0, 0)
        assert case.vehicle.port.calls == []

    _drive(migrated_url, authority_role_dsns, "teardown", body)


def test_teardown_quarantine_retains_core_owned_state(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        await _seed_core_owned_teardown_rows(seed, case)
        ports = replace(
            _ports(case, case.vehicle, authority_role_dsns),
            teardown_executor=_TeardownExecutor(seed, retained_quarantine=True),
        )
        handler = build_operations(ports).get("teardown")
        assert handler is not None
        async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
            result = await handler(
                worker,
                _job(case),
                ExternalBootAuthorityMarkerV1.model_validate(case.marker),
            )
        assert cast(TeardownResult, result.result).response.proof.disposition == (
            "retained_quarantine"
        )
        assert await _core_owned_teardown_row_counts(seed, case) == (1, 1)
        assert await _system_state(seed, case.vehicle.system_id) == "failed"
        assert await _job_state(seed, case.job_id) == "queued"

    _drive(migrated_url, authority_role_dsns, "teardown", body)


async def _teardown_credit_counts(
    conn: AsyncConnection, case: SeededCase
) -> tuple[int, int, int, int]:
    """Ready reservations, release credits, teardown receipts and authority rows for the case."""
    row = await _one(
        conn,
        "SELECT "
        "(SELECT count(*) FROM external_boot_reservations WHERE activation_id = %s) AS ready, "
        "(SELECT count(*) FROM external_boot_reservation_releases WHERE activation_id = %s) "
        "AS credits, "
        "(SELECT count(*) FROM external_boot_teardown_receipts WHERE job_id = %s) AS receipts, "
        "(SELECT count(*) FROM external_boot_authorities WHERE activation_id = %s) AS authorities",
        (
            case.vehicle.activation_id,
            case.vehicle.activation_id,
            case.job_id,
            case.vehicle.activation_id,
        ),
    )
    return row["ready"], row["credits"], row["receipts"], row["authorities"]


def _drive_ready_reservation_teardown(
    migrated_url: str, body: Callable[[AsyncConnection, SeededCase], Awaitable[None]]
) -> None:
    """Seed the retained-fixture shape: an activating activation holding a ready reservation."""

    async def _main() -> None:
        vehicle = build_vehicle()
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as seed:
            case = await seed_case(
                seed,
                vehicle,
                purpose="teardown",
                operation="teardown",
                activation_state="activating",
                with_reservation=True,
            )
            assert await _teardown_credit_counts(seed, case) == (1, 0, 0, 0)
            await body(seed, case)

    asyncio.run(_main())


def test_factory_only_teardown_uses_the_per_call_executor(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    """Production assembly wires only a client factory; teardown must use the per-call client."""

    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        acknowledger = RecordingAcknowledger(authority_role_dsns("kdive_provider_authority"))
        executor = _TeardownExecutor(seed)
        requests: list[AuthorityTeardownMutationRequestV1] = []

        class Client:
            async def acknowledge(
                self, request: AuthorityTakeoverRequestV1
            ) -> AuthorityAcknowledgementV1:
                return await acknowledger.acknowledge(request)

            async def execute_teardown(
                self, request: AuthorityTeardownMutationRequestV1
            ) -> AuthorityTeardownResponseV1:
                requests.append(request)
                return await executor.execute_teardown(request)

        ports = ExternalBootHandlerPorts(
            resolver=resolver_for(case.vehicle),
            incarnation_credential=SecretStr(case.credential),
            secret_registry=SecretRegistry(),
            artifact_store=INERT_OBJECT_STORE,
            authority_client_factory=cast(Any, lambda _binding, _marker, _deadline: Client()),
        )
        handler = build_operations(ports).get("teardown")
        assert handler is not None
        marker = ExternalBootAuthorityMarkerV1.model_validate(case.marker)
        async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
            result = await handler(worker, _job(case), marker)
            assert result.result.operation == "teardown"
            # A retry of the finished job is refused before admission, so it cannot credit again.
            with pytest.raises(CategorizedError) as retried:
                await handler(worker, _job(case), marker)
        assert retried.value.category is ErrorCategory.CONFIGURATION_ERROR

        assert len(requests) == 1
        assert await _system_state(seed, case.vehicle.system_id) == "torn_down"
        assert await _job_state(seed, case.job_id) == "succeeded"
        assert await _teardown_credit_counts(seed, case) == (0, 1, 1, 1)

    _drive_ready_reservation_teardown(migrated_url, body)


def test_teardown_without_factory_or_executor_fails_closed(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    """Missing teardown wiring refuses before any authority teardown request or credit."""

    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        handler = build_operations(_ports(case, case.vehicle, authority_role_dsns)).get("teardown")
        assert handler is not None
        async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
            with pytest.raises(CategorizedError) as caught:
                await handler(
                    worker, _job(case), ExternalBootAuthorityMarkerV1.model_validate(case.marker)
                )

        # Refused before allocation: a bound ExternalBootAuthorityFailure would mean an authority
        # generation was consumed and acknowledged for a teardown that could never run.
        assert not isinstance(caught.value, ExternalBootAuthorityFailure)
        assert caught.value.category is ErrorCategory.CONFIGURATION_ERROR
        assert caught.value.terminal is True
        assert await _system_state(seed, case.vehicle.system_id) == "failed"
        assert await _teardown_credit_counts(seed, case) == (1, 0, 0, 0)

    _drive_ready_reservation_teardown(migrated_url, body)


def test_teardown_runs_for_ready_system_with_active_activation(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def _run() -> None:
        vehicle = build_vehicle()
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as seed:
            case = await seed_case(
                seed,
                vehicle,
                purpose="teardown",
                operation="teardown",
                activation_state="active",
                system_state="ready",
                run_state="succeeded",
                with_reservation=True,
            )
            await _run_operation(authority_role_dsns, seed, case, "teardown")
            assert await _system_state(seed, vehicle.system_id) == "torn_down"
            assert await _job_state(seed, case.job_id) == "succeeded"

    asyncio.run(_run())


def test_public_ready_active_teardown_claims_and_completes_marked_handler(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def _run() -> None:
        credential = SecretStr(f"worker-credential-{uuid4()}")
        worker_id = f"docker:connected-teardown-{uuid4()}"
        vehicle = build_vehicle()
        async with systems_support.pool(migrated_url) as pool:
            allocation_id = await granted_allocation(pool)
            system_id = await seed_system(pool, allocation_id, SystemState.READY)
            investigation_id, run_id = uuid4(), uuid4()
            async with pool.connection() as seed:
                await seed.execute(
                    "UPDATE allocations SET state = 'active' WHERE id = %s",
                    (allocation_id,),
                )
                await seed.execute(
                    "INSERT INTO investigations (id,principal,project,title,state) "
                    "VALUES (%s,'p','proj','connected teardown','active')",
                    (investigation_id,),
                )
                await seed.execute(
                    "INSERT INTO runs (id,investigation_id,system_id,target_kind,state,"
                    "build_profile,principal,project) "
                    "VALUES (%s,%s,%s,'local-libvirt','succeeded','{}'::jsonb,'p','proj')",
                    (run_id, investigation_id, system_id),
                )
                seeded = await seed_activation(
                    seed,
                    state=ExternalBootActivationState.ACTIVE,
                    ready_reservation=True,
                    system_id=UUID(system_id),
                    run_id=run_id,
                )
                prior_job_id = uuid4()
                prior_worker = f"docker:prior-authority-{uuid4()}"
                await seed.execute(
                    "INSERT INTO jobs (id,kind,payload,state,max_attempts,authorizing,dedup_key) "
                    "VALUES (%s,'boot',%s,'succeeded',3,%s,%s)",
                    (
                        prior_job_id,
                        Jsonb({"run_id": str(run_id)}),
                        Jsonb({"principal": "p", "agent_session": None, "project": "proj"}),
                        f"prior-authority-{prior_job_id}",
                    ),
                )
                await seed.execute(
                    "INSERT INTO worker_incarnations "
                    "(incarnation,authority_kind,authority_binding,credential_hash,fence_protocol) "
                    "VALUES (%s,'docker','{}'::jsonb,%s,4)",
                    (prior_worker, b"p" * 32),
                )
                await seed.execute(
                    "INSERT INTO external_boot_authorities "
                    "(system_id,allocation_id,activation_id,run_id,plan_identity,job_id,"
                    "job_attempt,purpose,provider_kind,authority_instance,worker_incarnation,"
                    "operation,operation_identity,operation_digest,generation,state,"
                    "acknowledged_at,retired_at) VALUES "
                    "(%s,%s,%s,%s,%s,%s,1,'activate','local-libvirt','authority-vehicle',%s,"
                    "'activate','prior-activate',%s,1,'retired',now(),now())",
                    (
                        system_id,
                        allocation_id,
                        seeded.activation.id,
                        run_id,
                        seeded.activation.plan_identity,
                        prior_job_id,
                        prior_worker,
                        "sha256:" + "2" * 64,
                    ),
                )
                await seed.execute(
                    "INSERT INTO external_boot_authority_counters (system_id,last_generation) "
                    "VALUES (%s,1)",
                    (system_id,),
                )
                await seed.execute(
                    "INSERT INTO worker_incarnations "
                    "(incarnation,authority_kind,authority_binding,credential_hash,fence_protocol) "
                    "VALUES (%s,'docker','{}'::jsonb,sha256(convert_to(%s,'UTF8')),4)",
                    (worker_id, credential.get_secret_value()),
                )
            response = await teardown_system(
                pool,
                ctx(Role.ADMIN),
                system_id,
                resolver=provider_resolver(external_boot=ExternalBootOperations()),
            )
            assert response.status == "queued"
            async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
                job = await queue.dequeue(
                    worker,
                    worker_id,
                    incarnation_credential=credential,
                )
                assert job is not None and str(job.id) == response.object_id
                async with await psycopg.AsyncConnection.connect(
                    migrated_url, autocommit=True
                ) as seed:
                    ports = ExternalBootHandlerPorts(
                        resolver=resolver_for(vehicle),
                        incarnation_credential=credential,
                        secret_registry=SecretRegistry(),
                        acknowledger=RecordingAcknowledger(
                            authority_role_dsns("kdive_provider_authority")
                        ),
                        teardown_executor=_TeardownExecutor(seed),
                        artifact_store=INERT_OBJECT_STORE,
                    )
                    handler = build_operations(ports).get("teardown")
                    assert handler is not None
                    await handler(
                        worker,
                        job,
                        ExternalBootAuthorityMarkerV1.model_validate(
                            job.payload["external_boot_authority_v1"]
                        ),
                    )
            async with pool.connection() as conn:
                assert await _system_state(conn, system_id) == "torn_down"
                assert await _job_state(conn, response.object_id) == "succeeded"
                audit = await _one(
                    conn,
                    "SELECT count(*) AS count FROM audit_log "
                    "WHERE tool='systems.teardown' AND object_id=%s",
                    (system_id,),
                )
                assert audit["count"] == 1

    asyncio.run(_run())


def test_teardown_transport_failure_is_a_bound_nonterminal_authority_failure(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    """A sender disconnect keeps the admitted acknowledgement available to the worker commit."""

    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        ports = replace(
            _ports(case, case.vehicle, authority_role_dsns),
            teardown_executor=_DisconnectedTeardownExecutor(),
        )
        handler = build_operations(ports).get("teardown")
        assert handler is not None

        async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
            with pytest.raises(ExternalBootAuthorityFailure) as caught:
                await handler(
                    worker,
                    _job(case),
                    ExternalBootAuthorityMarkerV1.model_validate(case.marker),
                )

        result = caught.value.result
        assert _authority_binding_matches(
            ExternalBootAuthorityMarkerV1.model_validate(case.marker), result
        )
        failure = result.result
        assert isinstance(failure, _FailureResult)
        assert failure.error_category.value == "infrastructure_failure"
        assert failure.terminal is False
        assert failure.failure_context.phase == "commit"

    _drive(migrated_url, authority_role_dsns, "teardown", body)


_MODULE_ATTEMPTS = RemoteModuleAttemptObligationRepository()


async def _seed_open_reap_obligation(
    seed: AsyncConnection, case: SeededCase, nonce: str = "0" * 32
) -> ModuleAttempt:
    """A module attempt whose terminal evidence is stored and whose reap obligation is open."""
    attempt = _module_attempt(case.vehicle.system_id, case.vehicle.run_id, nonce)
    await _MODULE_ATTEMPTS.open_mutation_obligation(seed, attempt)
    await _MODULE_ATTEMPTS.record_terminal_evidence(seed, attempt, _module_evidence(attempt))
    await _MODULE_ATTEMPTS.open_reap_obligation(seed, attempt)
    return attempt


def _receipt(attempt: ModuleAttempt) -> dict[str, Any]:
    return ModuleAttemptPreparationRequestV1.model_validate(
        {
            "module_attempt_obligation": {
                "system_id": attempt.system_id,
                "run_id": attempt.run_id,
                "operation_nonce": attempt.operation_nonce,
            }
        }
    ).model_dump(mode="json", by_alias=True)


async def _carry_receipt_in_the_job_row(
    seed: AsyncConnection, case: SeededCase, attempt: ModuleAttempt
) -> None:
    await seed.execute(
        "UPDATE jobs SET payload = payload || "
        "jsonb_build_object('remote_module_attempt_v1', %s::jsonb) WHERE id = %s",
        (Jsonb(_receipt(attempt)), case.job_id),
    )


async def _run_teardown_with_receipt(
    seed: AsyncConnection,
    case: SeededCase,
    dsns: Callable[[str], str],
    receipt: dict[str, Any] | None,
    *,
    retained_quarantine: bool = False,
) -> None:
    job = _job(case)
    if receipt is not None:
        job = job.model_copy(
            update={"payload": {**job.payload, "remote_module_attempt_v1": receipt}}
        )
    ports = replace(
        _ports(case, case.vehicle, dsns),
        teardown_executor=_TeardownExecutor(seed, retained_quarantine=retained_quarantine),
    )
    handler = build_operations(ports).get("teardown")
    assert handler is not None
    async with await role_connection(dsns("kdive_worker")) as worker:
        await handler(worker, job, ExternalBootAuthorityMarkerV1.model_validate(case.marker))


async def _reap_discharged(seed: AsyncConnection, attempt: ModuleAttempt) -> bool:
    row = await _one(
        seed,
        "SELECT reap_discharged_at IS NOT NULL AS discharged "
        "FROM remote_module_attempt_obligations WHERE system_id = %s AND run_id = %s",
        (attempt.system_id, attempt.run_id),
    )
    return bool(row["discharged"])


def test_system_teardown_discharges_the_module_reap_obligation(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        await _seed_core_owned_teardown_rows(seed, case)
        attempt = await _seed_open_reap_obligation(seed, case)
        await _carry_receipt_in_the_job_row(seed, case, attempt)

        await _run_teardown_with_receipt(seed, case, authority_role_dsns, _receipt(attempt))

        assert await _reap_discharged(seed, attempt)
        assert await _system_state(seed, case.vehicle.system_id) == "torn_down"

    _drive(migrated_url, authority_role_dsns, "teardown", body)


def test_system_teardown_without_a_receipt_leaves_the_reap_obligation_open(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        await _seed_core_owned_teardown_rows(seed, case)
        attempt = await _seed_open_reap_obligation(seed, case)

        await _run_teardown_with_receipt(seed, case, authority_role_dsns, None)

        assert not await _reap_discharged(seed, attempt)

    _drive(migrated_url, authority_role_dsns, "teardown", body)


def test_a_retained_quarantine_teardown_does_not_discharge_the_reap_obligation(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        await _seed_core_owned_teardown_rows(seed, case)
        attempt = await _seed_open_reap_obligation(seed, case)
        await _carry_receipt_in_the_job_row(seed, case, attempt)

        await _run_teardown_with_receipt(
            seed, case, authority_role_dsns, _receipt(attempt), retained_quarantine=True
        )

        assert not await _reap_discharged(seed, attempt)

    _drive(migrated_url, authority_role_dsns, "teardown", body)


def test_a_receipt_that_differs_from_the_job_row_is_refused_as_stale(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        await _seed_core_owned_teardown_rows(seed, case)
        attempt = await _seed_open_reap_obligation(seed, case)
        await _carry_receipt_in_the_job_row(seed, case, attempt)
        foreign = _module_attempt(attempt.system_id, attempt.run_id, "1" * 32)

        with pytest.raises(CategorizedError) as refused:
            await _run_teardown_with_receipt(seed, case, authority_role_dsns, _receipt(foreign))

        assert refused.value.category is ErrorCategory.STALE_HANDLE
        assert not await _reap_discharged(seed, attempt)

    _drive(migrated_url, authority_role_dsns, "teardown", body)


def test_a_cleanup_job_parses_a_plain_json_receipt_for_the_module_lifecycle(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The job payload's receipt is a dict of string UUIDs, which the strict model must accept."""
    seen: list[Any] = []

    async def record(**values: Any) -> None:
        seen.append(values["preparation"])

    monkeypatch.setattr(
        lifecycle_module, "execute_remote_module_lifecycle_on_authority_host", record
    )

    async def body(seed: AsyncConnection, case: SeededCase) -> None:
        attempt = _module_attempt(case.vehicle.system_id, case.vehicle.run_id)
        local = resolver_for(case.vehicle).resolve(ResourceKind.LOCAL_LIBVIRT)
        modules = AuthorityCapability(
            authority_instance=case.marker["authority_instance"], modules=cast(Any, object())
        )
        ports = replace(
            _ports(case, case.vehicle, authority_role_dsns),
            resolver=ProviderResolver(
                {ResourceKind.LOCAL_LIBVIRT: replace(local, authority=modules)}
            ),
            module_authority=modules.modules,
        )
        job = _job(case)
        job = job.model_copy(
            update={"payload": {**job.payload, "remote_module_attempt_v1": _receipt(attempt)}}
        )
        handler = build_operations(ports).get("cleanup")
        assert handler is not None
        async with await role_connection(authority_role_dsns("kdive_worker")) as worker:
            await handler(worker, job, ExternalBootAuthorityMarkerV1.model_validate(case.marker))

        assert [item.module_attempt_obligation.operation_nonce for item in seen] == [
            attempt.operation_nonce
        ]

    _drive(migrated_url, authority_role_dsns, "cleanup", body)


def test_teardown_without_a_module_receipt_discharges_nothing() -> None:
    """#3406: a teardown admitted after a completed release has no reap obligation to discharge."""
    from types import SimpleNamespace

    context = SimpleNamespace(job=SimpleNamespace(payload={}))
    asyncio.run(lifecycle_module._discharge_module_reap_after_teardown(cast(Any, context)))


@pytest.mark.parametrize(
    ("operation", "expected"),
    [
        (AuthorityOperation.RECOVER, ["restore"]),
        (AuthorityOperation.RESOLVE_CONFLICT, ["restore"]),
        (AuthorityOperation.CLEANUP, ["reap"]),
    ],
)
def test_remote_module_lifecycle_steps_per_operation(
    monkeypatch: pytest.MonkeyPatch, operation: AuthorityOperation, expected: list[str]
) -> None:
    """#3414: a resolve-conflict restores only; the later release CLEANUP reaps the volumes."""
    from types import SimpleNamespace

    actions: list[tuple[str, AuthorityOperation]] = []
    modules = object()
    bound_client = object()

    async def record(**values: Any) -> None:
        assert values["sender"] is bound_client
        actions.append((values["action"], values["authority"].operation))

    monkeypatch.setattr(
        lifecycle_module, "execute_remote_module_lifecycle_on_authority_host", record
    )
    attempt = _module_attempt(uuid4(), uuid4())
    context = SimpleNamespace(
        binding=SimpleNamespace(
            runtime=SimpleNamespace(authority=SimpleNamespace(modules=modules))
        ),
        module_authority=bound_client,
        job=SimpleNamespace(
            id=uuid4(), attempt=1, payload={"remote_module_attempt_v1": _receipt(attempt)}
        ),
        connection=object(),
        incarnation_credential=SecretStr("worker-credential"),
    )
    request = SimpleNamespace(operation=operation)

    asyncio.run(
        lifecycle_module._execute_remote_module_lifecycle(cast(Any, context), cast(Any, request))
    )

    assert actions == [(action, operation) for action in expected]


@pytest.mark.parametrize("guard", ["no-authority", "no-modules", "unsupported-operation"])
def test_remote_module_lifecycle_skips_without_supported_capability(
    guard: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    async def unexpected(**values: Any) -> None:
        pytest.fail("a missing or unsupported module capability must not dispatch")

    monkeypatch.setattr(
        lifecycle_module, "execute_remote_module_lifecycle_on_authority_host", unexpected
    )
    authority = (
        None
        if guard == "no-authority"
        else SimpleNamespace(modules=None if guard == "no-modules" else object())
    )
    context = SimpleNamespace(binding=SimpleNamespace(runtime=SimpleNamespace(authority=authority)))
    request = SimpleNamespace(
        operation=AuthorityOperation.ACTIVATE
        if guard == "unsupported-operation"
        else AuthorityOperation.RECOVER
    )
    asyncio.run(
        lifecycle_module._execute_remote_module_lifecycle(cast(Any, context), cast(Any, request))
    )


def test_remote_module_lifecycle_refuses_missing_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    async def unexpected(**values: Any) -> None:
        pytest.fail("module lifecycle must refuse before dispatch without its receipt")

    monkeypatch.setattr(
        lifecycle_module, "execute_remote_module_lifecycle_on_authority_host", unexpected
    )
    context = SimpleNamespace(
        binding=SimpleNamespace(
            runtime=SimpleNamespace(authority=SimpleNamespace(modules=object()))
        ),
        job=SimpleNamespace(payload={}),
    )
    request = SimpleNamespace(operation=AuthorityOperation.RECOVER)
    with pytest.raises(CategorizedError, match="authority inputs are incomplete"):
        asyncio.run(
            lifecycle_module._execute_remote_module_lifecycle(
                cast(Any, context), cast(Any, request)
            )
        )


# Recover / resolve-conflict re-entry takes a fresh deadline (#3465)
_REENTRY_NOW = datetime(2026, 11, 1, tzinfo=UTC)
_REENTRY_TIMEOUT = timedelta(seconds=120)
_REENTRY_EXPIRED = _REENTRY_NOW - timedelta(minutes=10)
# The recover case is seeded mid-recovery; the pre-check only runs from ``active``.
_REENTRY_FIRST_STATE = {"recover": "active"}


def _run_reentry(
    migrated_url: str, dsns: Callable[[str], str], operation: str, job_attempt: int
) -> ExternalBootAuthoritySuccessV1 | ExternalBootAuthorityConflictV1:
    async def main() -> ExternalBootAuthoritySuccessV1 | ExternalBootAuthorityConflictV1:
        spec = CASES[operation]
        vehicle = build_vehicle()
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as seed:
            case = await seed_case(
                seed,
                vehicle,
                purpose=spec["purpose"],
                operation=operation,
                activation_state=_REENTRY_FIRST_STATE.get(operation, spec["activation_state"]),
                **spec["seed"],
            )
            await seed.execute(
                "UPDATE jobs SET attempt = %s, claim_number = %s WHERE id = %s",
                (job_attempt, job_attempt, case.job_id),
            )
            ports = ExternalBootHandlerPorts(
                resolver=resolver_for(vehicle),
                incarnation_credential=SecretStr(case.credential),
                secret_registry=SecretRegistry(),
                acknowledger=RecordingAcknowledger(dsns("kdive_provider_authority")),
                authority_executor=_VehicleExecutor(vehicle),
                clock=lambda: _REENTRY_NOW,
                recovery_readiness_timeout=_REENTRY_TIMEOUT,
            )
            handler = build_operations(ports).get(operation)
            assert handler is not None
            job = build_job(
                JobKind.BOOT,
                {
                    "run_id": str(vehicle.run_id),
                    "external_boot_authority_v1": case.marker,
                    "recovery_request_v1": {
                        "request_identity": "sha256:" + "1" * 64,
                        "readiness_deadline": _REENTRY_EXPIRED.isoformat(),
                    },
                },
            ).model_copy(
                update={"id": case.job_id, "attempt": job_attempt, "claim_number": job_attempt}
            )
            async with await role_connection(dsns("kdive_worker")) as worker:
                return await handler(
                    worker, job, ExternalBootAuthorityMarkerV1.model_validate(case.marker)
                )

    return asyncio.run(main())


@pytest.mark.parametrize("operation", ["recover", "resolve-conflict"])
def test_reentry_gets_a_fresh_deadline_not_a_refusal(
    migrated_url: str, authority_role_dsns: Callable[[str], str], operation: str
) -> None:
    result = _run_reentry(migrated_url, authority_role_dsns, operation, job_attempt=2)

    assert isinstance(result, ExternalBootAuthoritySuccessV1)
    assert isinstance(result.result, RecoveryAttemptResult)
    assert result.result.deadline == _REENTRY_NOW + _REENTRY_TIMEOUT


@pytest.mark.parametrize("operation", ["recover", "resolve-conflict"])
def test_first_entry_still_refuses_an_expired_deadline(
    migrated_url: str, authority_role_dsns: Callable[[str], str], operation: str
) -> None:
    with pytest.raises(ExternalBootAuthorityFailure) as raised:
        _run_reentry(migrated_url, authority_role_dsns, operation, job_attempt=1)

    failure = raised.value.result.result
    assert isinstance(failure, _FailureResult)
    assert failure.error_category == ErrorCategory.READINESS_FAILURE.value
