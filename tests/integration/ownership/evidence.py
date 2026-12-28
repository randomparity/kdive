"""Compare observations independently of what the handlers report."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import psycopg
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.storage import StoredArtifact
from kdive.artifacts.vmcore_retention import vmcore_keys
from kdive.db.remote_module_attempt_obligations import ModuleAttempt
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import ErrorCategory
from kdive.mcp.responses import ToolResponse
from kdive.providers.fault_inject._common import fake_core
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.store.objectstore import ObjectStore
from tests.integration.ownership.workers import Actor, Effect


@dataclass(frozen=True)
class Outcome:
    effects: tuple[Effect, ...]
    operation: str
    system: UUID
    actors: tuple[Actor, ...]
    published_while_held: str | None

    def require_safe(self) -> None:
        if self.operation == "capture":
            assert self.published_while_held is None, "published while writer still held"
            assert len(self.effects) == len(self.actors)
        else:
            assert len(self.effects) == 1, f"missing or duplicate {self.operation}"
        for effect in self.effects:
            self.require_authority(effect)

    def require_authority(self, effect: Effect) -> None:
        assert effect.operation == self.operation
        actor = effect.actor
        assert actor in self.actors
        assert effect.owner == (actor.worker, actor.attempt, True), "unauthorized effect"
        assert effect.system == self.system, "missing or foreign domain"
        if self.operation != "capture":
            assert effect.target == domain_name(self.system)
        if self.operation == "destroy":
            assert effect.duty, "destruction without cleanup duty"


def require_held(response: ToolResponse) -> None:
    assert response.status == "error" and response.data.get("reason") == "at_capacity", (
        "early grant"
    )
    assert response.error_category == ErrorCategory.ALLOCATION_DENIED
    assert response.retryable is False
    assert response.data["cap"] == "1" and response.data["in_use"] == "1"


def require_stop(response: ToolResponse, system: UUID) -> None:
    assert response.status == "error"
    assert response.error_category == ErrorCategory.CONFLICT
    assert response.retryable is False
    assert response.data.get("system_id") == str(system)
    assert response.data.get("reason") == "authority_system_preactivation_mutation_fenced", "reason"
    assert "systems.teardown" in response.suggested_next_actions, "action"


def version(store: ObjectStore, key: str) -> str:
    batch = store.capture_exact_versions(key, 20)
    assert batch.history_complete and len(batch.targets) == 1
    return batch.targets[0].version_id


def require_object(store: ObjectStore, stored: StoredArtifact, expected: bytes) -> None:
    assert version(store, stored.key) == stored.version_id, "version drift"
    head = store.head(stored.key)
    assert head and head.version_id == stored.version_id and head.etag == stored.etag
    assert head.sensitivity == stored.sensitivity
    assert (
        store.get_artifact(stored.key, stored.etag, version_id=stored.version_id).data == expected
    )


@dataclass(frozen=True)
class ProtectedRun:
    obligation: ModuleAttempt
    stored: StoredArtifact
    artifact_id: UUID


async def protected(
    pool: AsyncConnectionPool,
    store: ObjectStore,
    saved: ProtectedRun,
    *,
    pending: bool,
) -> None:
    obligation = saved.obligation
    stored = saved.stored
    async with pool.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT mutation_discharged_at IS NULL FROM remote_module_attempt_obligations "
                "WHERE system_id=%s AND run_id=%s AND operation_nonce=%s",
                (obligation.system_id, obligation.run_id, obligation.operation_nonce),
            )
        ).fetchone()
        assert row == (pending,), "unexpected cleanup discharge"
        rows = await (
            await conn.execute(
                "SELECT id,owner_kind,owner_id,object_key,etag,sensitivity,retention_class "
                "FROM artifacts WHERE owner_id=%s OR object_key=%s",
                (obligation.run_id, stored.key),
            )
        ).fetchall()
        assert rows == [
            (
                saved.artifact_id,
                "runs",
                obligation.run_id,
                stored.key,
                stored.etag,
                stored.sensitivity,
                stored.retention_class,
            )
        ], "protected catalog changed"
    require_object(store, stored, b"protected")


def verify_pair(store: ObjectStore, run: UUID, effect: Effect, row: tuple[Any, ...]) -> None:
    execution = UUID(effect.target)
    keys = vmcore_keys("fault-inject", run, CaptureMethod.KDUMP, execution)
    assert row[:6] == (execution, effect.actor.job, effect.actor.attempt, "kdump", *keys), (
        "execution identity"
    )
    for index, (key, stored, sensitivity) in enumerate(
        zip(keys, effect.pair, (Sensitivity.SENSITIVE, Sensitivity.REDACTED), strict=True)
    ):
        assert stored.key == key and stored.sensitivity == sensitivity
        head = store.head(key)
        assert head and head.metadata["vmcore-execution"] == str(execution)
        if row[6] == "retired":
            assert head.metadata["vmcore-kind"] == "tombstone" and head.size_bytes == 0
            assert version(store, key) == row[9 + index] != stored.version_id
        else:
            assert head.metadata["vmcore-kind"] == "capture"
            assert effect.system
            require_object(store, stored, fake_core(effect.system, None))
            if row[6] == "published":
                assert row[7 + index] == stored.version_id, "published wrong version"


async def captures(
    pool: AsyncConnectionPool,
    store: ObjectStore,
    run: UUID,
    effects: tuple[Effect, ...],
    *,
    states: list[str],
) -> str | None:
    observed_keys = {stored.key for effect in effects for stored in effect.pair}
    async with pool.connection() as conn:
        executions = await (
            await conn.execute(
                "SELECT id,job_id,job_attempt,method,raw_key,redacted_key,state,raw_version_id,"
                "redacted_version_id,raw_tombstone_version_id,redacted_tombstone_version_id "
                "FROM vmcore_capture_executions WHERE run_id=%s ORDER BY job_attempt",
                (run,),
            )
        ).fetchall()
        rows = await (
            await conn.execute(
                "SELECT id,object_key,etag,sensitivity,retention_class,owner_kind,owner_id "
                "FROM artifacts WHERE owner_id=%s OR object_key=ANY(%s) "
                "ORDER BY sensitivity DESC",
                (run, list(observed_keys)),
            )
        ).fetchall()
    assert [row[6] for row in executions] == states, "wrong published attempt"
    for effect, row in zip(effects, executions, strict=True):
        verify_pair(store, run, effect, row)
    assert set(store.list_prefix("")) == observed_keys
    if "published" not in states:
        assert not rows, "published before provider return"
        return None
    winner = effects[-1]
    assert [row[1:] for row in rows] == [
        (s.key, s.etag, s.sensitivity, s.retention_class, "runs", run) for s in winner.pair
    ], "unexpected capture claims"
    return str(rows[1][0])


def settlement(url: str, actor: Actor, system: UUID) -> tuple[Any, ...]:
    with psycopg.connect(url) as conn:
        row = conn.execute(
            "SELECT j.state,j.worker_id,j.attempt,j.error_category,j.result_ref,"
            "s.state,s.domain_name,a.state,j.updated_at,s.updated_at FROM jobs j,systems s "
            "JOIN allocations a ON a.id=s.allocation_id WHERE j.id=%s AND s.id=%s",
            (actor.job, system),
        ).fetchone()
    assert row and row[:4] == ("succeeded", actor.worker, actor.attempt, None), "stale settlement"
    return row
