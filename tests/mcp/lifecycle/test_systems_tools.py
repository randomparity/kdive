"""systems.* tool + handler tests — handlers called directly with injected pool + provider."""

from __future__ import annotations

import asyncio
import re
import threading
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.components.references import (
    ArtifactComponentRef,
    CatalogComponentRef,
    ComponentRef,
    LocalComponentRef,
)
from kdive.db.locks import LockScope
from kdive.db.remote_module_attempt_obligations import (
    ModuleAttempt,
    RemoteModuleAttemptObligationRepository,
)
from kdive.db.repositories import ALLOCATIONS, INVESTIGATIONS, RUNS, SYSTEMS
from kdive.domain.capacity.state import (
    AllocationState,
    ExternalBootActivationState,
    InvestigationState,
    JobState,
    RunState,
    SystemState,
)
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import Allocation, Investigation, Run, System
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs import queue
from kdive.jobs.handlers import systems as systems_handlers
from kdive.jobs.handlers.external_boot.operations import ExternalBootOperations
from kdive.jobs.models import HandlerRegistry
from kdive.jobs.payloads import ReprovisionPayload, TeardownPayload
from kdive.mcp.auth import RequestContext
from kdive.mcp.tools.lifecycle.systems import admin as systems_admin
from kdive.mcp.tools.lifecycle.systems.admin import SystemAdminHandlers, teardown_system
from kdive.mcp.tools.lifecycle.systems.provision import SystemProvisionHandlers
from kdive.mcp.tools.lifecycle.systems.view import get_system
from kdive.mcp.tools.ops.security import breakglass
from kdive.profiles.provisioning import RootfsSource
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.fault_inject.profile_policy import FaultInjectProfilePolicy
from kdive.providers.local_libvirt.lifecycle.rootfs.materialize import (
    MaterializableRootfsRef,
    RootfsMaterializationContext,
    materialize_rootfs_base,
)
from kdive.security.audit import args_digest
from kdive.security.authz.rbac import AuthorizationError, PlatformRole, Role
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.external_boot import ExternalBootDenied
from kdive.worker_lifecycle.authority_store import CURRENT_WORKER_FENCE_PROTOCOL
from tests.mcp import systems_support
from tests.mcp.systems_support import (
    SYSTEM_ADMIN_HANDLERS,
    SYSTEM_PROVISION_HANDLERS,
    TEST_COMPONENT_SOURCES,
    TEST_DT,
    TEST_PROFILE_POLICY,
    FakeProvisioning,
    ctx,
    enqueue_provision,
    granted_allocation,
    provider_resolver,
    provisioning_profile,
    seed_system,
    stored_key_kind,
    upload_profile,
)
from tests.services.external_boot.conftest import seed_activation
from tests.support.object_store import INERT_OBJECT_STORE
from tests.support.worker_fence import claim_job, fail_claimed, run_claimed


def test_get_system_surfaces_resolved_cpu(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(
                pool,
                alloc_id,
                SystemState.READY,
                resolved_cpu={
                    "model": "Skylake-Client-IBRS",
                    "vendor": "Intel",
                    "arch": "x86_64",
                    "baseline_level": "x86-64-v3",
                },
            )
            resp = await get_system(pool, ctx(), sys_id, resolver=provider_resolver())
        assert resp.data["resolved_cpu"] == {
            "model": "Skylake-Client-IBRS",
            "vendor": "Intel",
            "arch": "x86_64",
            "baseline_level": "x86-64-v3",
        }

    asyncio.run(_run())


def test_get_system_omits_resolved_cpu_when_absent(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            resp = await get_system(pool, ctx(), sys_id, resolver=provider_resolver())
        assert "resolved_cpu" not in resp.data

    asyncio.run(_run())


def test_get_own_system_returns_state(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            resp = await get_system(pool, ctx(), sys_id, resolver=provider_resolver())
        assert resp.object_id == sys_id
        assert resp.status == "ready"

    asyncio.run(_run())


def test_get_system_requires_viewer_role(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            with pytest.raises(AuthorizationError):
                await get_system(pool, ctx(role=None), sys_id, resolver=provider_resolver())

    asyncio.run(_run())


def test_get_failed_system_renders_failure(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.FAILED)
            resp = await get_system(pool, ctx(), sys_id, resolver=provider_resolver())
        assert resp.status == "error"
        assert resp.error_category == "infrastructure_failure"
        assert resp.data["current_status"] == "failed"

    asyncio.run(_run())


def test_get_cross_project_is_not_found(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            resp = await get_system(
                pool, ctx(projects=("other",)), sys_id, resolver=provider_resolver()
            )
        assert resp.status == "error"
        assert resp.error_category == "not_found"

    asyncio.run(_run())


def test_get_platform_only_token_is_not_found_not_authorization_denied(migrated_url: str) -> None:
    # ADR-0043 §4a (issue #341): a platform-only token (a platform role, no project
    # membership) gets the project read's not-found-shaped result — tenant existence is not
    # revealed and NO distinct authorization-denied code is emitted. The getter resolves the
    # owning project, finds the caller is not a member, and returns not-found *before*
    # require_role; the held platform role (even platform_admin) is never consulted.
    #
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            platform_only = RequestContext(
                principal="ops-cli",
                agent_session="s",
                projects=(),
                roles={},
                platform_roles=frozenset({PlatformRole.PLATFORM_ADMIN}),
            )
            resp = await get_system(pool, platform_only, sys_id, resolver=provider_resolver())
        # The held platform role buys no project data, and a non-member gets the same
        # not_found envelope as an absent ID.
        assert resp.status == "error"
        assert resp.error_category != ErrorCategory.AUTHORIZATION_DENIED.value
        assert resp.error_category == "not_found"

    asyncio.run(_run())


def test_get_malformed_uuid_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            resp = await get_system(pool, ctx(), "not-a-uuid", resolver=provider_resolver())
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        # ADR-0174: actionable reason + non-null detail for the malformed-id parse failure.
        assert resp.data["reason"] == "invalid_uuid"
        assert resp.detail is not None and "not-a-uuid" in resp.detail

    asyncio.run(_run())


# --- shared fakes/helpers for provision/teardown handler + tool tests ---------------------


async def _enqueue_teardown(pool: AsyncConnectionPool, system_id: str) -> Job:
    async with pool.connection() as conn:
        return await queue.enqueue(
            conn,
            JobKind.TEARDOWN,
            TeardownPayload(system_id=system_id),
            {"principal": "system:reconciler", "agent_session": None, "project": "proj"},
            f"{system_id}:teardown",
        )


async def _claim(pool: AsyncConnectionPool, queued: Job) -> Job:
    async with pool.connection() as conn:
        return await claim_job(conn, queued)


async def _claimed_provision(pool: AsyncConnectionPool, system_id: str, alloc_id: str) -> Job:
    return await _claim(pool, await enqueue_provision(pool, system_id, alloc_id))


async def _claimed_teardown(pool: AsyncConnectionPool, system_id: str) -> Job:
    return await _claim(pool, await _enqueue_teardown(pool, system_id))


async def _provision(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    alloc_id: str,
    profile: dict[str, Any],
    *,
    idempotency_key: str | None = None,
    label: str | None = None,
):
    return await SYSTEM_PROVISION_HANDLERS.provision_system(
        pool,
        ctx,
        allocation_id=alloc_id,
        profile=profile,
        idempotency_key=idempotency_key,
        label=label,
    )


def _noop_rootfs_validator(_: RootfsSource) -> None:
    return None


def _provision_handlers(
    rootfs_validator: Callable[[RootfsSource], None] = _noop_rootfs_validator,
) -> SystemProvisionHandlers:
    return SystemProvisionHandlers(TEST_PROFILE_POLICY, TEST_COMPONENT_SOURCES, rootfs_validator)


def _admin_handlers(
    rootfs_validator: Callable[[RootfsSource], None] = _noop_rootfs_validator,
) -> SystemAdminHandlers:
    return SystemAdminHandlers(TEST_PROFILE_POLICY, TEST_COMPONENT_SOURCES, rootfs_validator)


def _artifact_rootfs_profile() -> dict[str, Any]:
    profile = provisioning_profile()
    profile["provider"]["local-libvirt"]["rootfs"] = {
        "kind": "artifact",
        "artifact_id": str(uuid4()),
    }
    return profile


def _kind_mismatched_profile() -> dict[str, Any]:
    """A fault-inject-section profile; the handlers under test carry the local-libvirt policy.

    Pre-ADR-0549 this direction failed loudly: ``LocalLibvirtProfilePolicy.validate_profile``
    dereferenced ``profile.provider.local_libvirt`` and raised a bare ``AttributeError`` that
    admission (which catches only ``CategorizedError``) let escape as an untyped tool error. The
    silently-persisted direction is the other one — see the fault-inject-policy test below.
    """
    profile = provisioning_profile()
    profile["provider"] = {"fault-inject": {"capture_method": "console"}}
    return profile


def _local_rootfs_profile(path: Path) -> dict[str, Any]:
    profile = provisioning_profile()
    profile["provider"]["local-libvirt"]["rootfs"] = {"kind": "local", "path": str(path)}
    return profile


def _rootfs_validator(allowed_root: Path) -> Callable[[RootfsSource], None]:
    def _validate(rootfs: RootfsSource) -> None:
        if isinstance(rootfs, ArtifactComponentRef):
            raise CategorizedError(
                "artifact-backed rootfs materialization is not wired yet",
                category=ErrorCategory.MISSING_DEPENDENCY,
            )
        if not isinstance(rootfs, LocalComponentRef | CatalogComponentRef):
            raise CategorizedError(
                "unsupported rootfs component reference",
                category=ErrorCategory.CONFIGURATION_ERROR,
            )
        materialize_rootfs_base(
            cast(MaterializableRootfsRef, rootfs),
            context=RootfsMaterializationContext(allowed_roots=[allowed_root]),
        )

    return _validate


def _failing_rootfs_validator(calls: list[ComponentRef]) -> Callable[[RootfsSource], None]:
    def _validate(rootfs: RootfsSource) -> None:
        calls.append(cast(ComponentRef, rootfs))
        raise AssertionError("rootfs validator must not run before authorization")

    return _validate


# --- systems.provision tool ----------------------------------------------------------------


def test_provision_mints_system_active_allocation_and_job(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            resp = await _provision(pool, ctx(), alloc_id, provisioning_profile())
            assert resp.status == "queued"
            assert resp.data["system_id"]
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state, allocation_id FROM systems")
                sys_row = await cur.fetchone()
                await cur.execute("SELECT state FROM allocations WHERE id = %s", (alloc_id,))
                alloc_row = await cur.fetchone()
                await cur.execute(
                    "SELECT count(*) AS n FROM jobs WHERE dedup_key = %s",
                    (f"{alloc_id}:provision",),
                )
                job_row = await cur.fetchone()
        assert sys_row is not None and sys_row["state"] == "provisioning"
        assert str(sys_row["allocation_id"]) == alloc_id
        assert alloc_row is not None and alloc_row["state"] == "active"
        assert job_row is not None and job_row["n"] == 1

    asyncio.run(_run())


def test_provision_with_label_persists_and_systems_get_echoes(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            resp = await _provision(
                pool, ctx(), alloc_id, provisioning_profile(), label="  edge-case A  "
            )
            assert resp.status == "queued"
            system_id = str(resp.data["system_id"])
            get_resp = await get_system(pool, ctx(), system_id, resolver=provider_resolver())
        assert get_resp.data["label"] == "edge-case A"  # stored stripped, echoed verbatim

    asyncio.run(_run())


def test_provision_without_label_echoes_null(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            resp = await _provision(pool, ctx(), alloc_id, provisioning_profile())
            get_resp = await get_system(
                pool, ctx(), str(resp.data["system_id"]), resolver=provider_resolver()
            )
        assert get_resp.data["label"] is None

    asyncio.run(_run())


def test_provision_invalid_label_rejected_no_system_or_audit(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            resp = await _provision(
                pool, ctx(), alloc_id, provisioning_profile(), label="bad\tlabel"
            )
            assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR
            assert resp.data["reason"] == "invalid_label"
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM systems")
                sys_n = await cur.fetchone()
                await cur.execute(
                    "SELECT count(*) AS n FROM audit_log WHERE tool = 'systems.provision'"
                )
                audit_n = await cur.fetchone()
        assert sys_n is not None and sys_n["n"] == 0
        assert audit_n is not None and audit_n["n"] == 0

    asyncio.run(_run())


def test_provision_retry_is_idempotent(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            first = await _provision(pool, ctx(), alloc_id, provisioning_profile())
            second = await _provision(pool, ctx(), alloc_id, provisioning_profile())
            assert first.object_id == second.object_id  # same job
            assert first.data["system_id"] == second.data["system_id"]
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM systems")
                sys_n = await cur.fetchone()
                await cur.execute(
                    "SELECT count(*) AS n FROM audit_log WHERE transition = 'granted->active'"
                )
                audit_n = await cur.fetchone()
        assert sys_n is not None and sys_n["n"] == 1  # one System
        assert audit_n is not None and audit_n["n"] == 1  # active flip audited once

    asyncio.run(_run())


def test_provision_keyed_retry_replays_one_system(migrated_url: str) -> None:
    """A keyed retry replays the identical envelope, mints one System, records one key."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            first = await _provision(
                pool, ctx(), alloc_id, provisioning_profile(), idempotency_key="k1"
            )
            second = await _provision(
                pool, ctx(), alloc_id, provisioning_profile(), idempotency_key="k1"
            )
            assert first.model_dump() == second.model_dump()
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM systems")
                sys_n = await cur.fetchone()
                await cur.execute(
                    "SELECT count(*) AS n FROM idempotency_keys WHERE kind = 'systems.provision'"
                )
                key_n = await cur.fetchone()
        assert sys_n is not None and sys_n["n"] == 1
        assert key_n is not None and key_n["n"] == 1

    asyncio.run(_run())


def test_provision_terminal_existing_system_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            await seed_system(pool, alloc_id, SystemState.TORN_DOWN)
            resp = await _provision(pool, ctx(), alloc_id, provisioning_profile())
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.data["current_status"] == "torn_down"
        # ADR-0149: a non-failed terminal state still names the recycle path so the
        # fallthrough is never a bare null-detail dead end.
        assert resp.suggested_next_actions == ["allocations.release", "allocations.request"]

    asyncio.run(_run())


async def _fail_provision_job(
    pool: AsyncConnectionPool, alloc_id: str, system_id: str, context: dict[str, str]
) -> str:
    """Seed a terminal (failed) provision job for ``alloc_id`` carrying ``context``.

    Writes the dead-letter row directly (queue.fail is worker-fenced), mirroring the
    failure_context shape the worker persists, so the retry path can read it back.
    """
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "INSERT INTO jobs (kind, payload, state, max_attempts, attempt, "
            "    error_category, failure_context, authorizing, dedup_key) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (
                JobKind.PROVISION.value,
                Jsonb({"system_id": system_id}),
                "failed",
                3,
                3,
                ErrorCategory.PROVISIONING_FAILURE.value,
                Jsonb(context),
                Jsonb({"principal": "user-1", "agent_session": "s", "project": "proj"}),
                f"{alloc_id}:provision",
            ),
        )
        row = await cur.fetchone()
    assert row is not None
    return str(row["id"])


def test_provision_retry_failed_system_surfaces_reason_and_actions(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.FAILED)
            job_id = await _fail_provision_job(
                pool,
                alloc_id,
                sys_id,
                {"failure_message": "base image volume is not staged"},
            )
            resp = await _provision(pool, ctx(), alloc_id, provisioning_profile())
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.object_id == sys_id  # no re-mint: same failed System
        assert resp.data["current_status"] == "failed"
        assert resp.data["failing_job_id"] == job_id
        # The actionable sentence AND the original redacted reason are both surfaced.
        assert resp.detail is not None
        assert "failed" in resp.detail
        assert "allocations.release" in resp.detail or "release" in resp.detail
        assert "base image volume is not staged" in resp.detail
        assert resp.suggested_next_actions == ["allocations.release", "allocations.request"]

    asyncio.run(_run())


def test_provision_retry_failed_system_is_idempotent(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.FAILED)
            await _fail_provision_job(pool, alloc_id, sys_id, {"failure_message": "boom"})
            first = await _provision(pool, ctx(), alloc_id, provisioning_profile())
            second = await _provision(pool, ctx(), alloc_id, provisioning_profile())
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM systems WHERE allocation_id = %s", (alloc_id,)
                )
                sys_n = await cur.fetchone()
        assert first.object_id == second.object_id == sys_id
        assert first.detail == second.detail
        assert first.suggested_next_actions == second.suggested_next_actions
        assert sys_n is not None and sys_n["n"] == 1  # never re-minted

    asyncio.run(_run())


def test_provision_retry_failed_system_without_job_returns_sentence(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.FAILED)
            resp = await _provision(pool, ctx(), alloc_id, provisioning_profile())
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.object_id == sys_id
        assert resp.detail is not None and resp.detail != ""  # fixed sentence, never null
        assert "failing_job_id" not in resp.data
        assert resp.suggested_next_actions == ["allocations.release", "allocations.request"]

    asyncio.run(_run())


async def _succeed_provision_job(pool: AsyncConnectionPool, alloc_id: str, system_id: str) -> None:
    """Seed a succeeded provision job for ``alloc_id`` (the reprovision-failed-System case)."""
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "INSERT INTO jobs (kind, payload, state, max_attempts, attempt, "
            "    failure_context, authorizing, dedup_key) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                JobKind.PROVISION.value,
                Jsonb({"system_id": system_id}),
                "succeeded",
                3,
                1,
                Jsonb({}),
                Jsonb({"principal": "user-1", "agent_session": "s", "project": "proj"}),
                f"{alloc_id}:provision",
            ),
        )


def test_provision_retry_failed_system_ignores_succeeded_provision_job(migrated_url: str) -> None:
    # A System can reach FAILED via reprovisioning->failed, leaving the original provision job
    # SUCCEEDED. The retry must not advertise that succeeded job as the failing one.
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.FAILED)
            await _succeed_provision_job(pool, alloc_id, sys_id)
            resp = await _provision(pool, ctx(), alloc_id, provisioning_profile())
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.object_id == sys_id
        assert "failing_job_id" not in resp.data  # the succeeded job is not surfaced
        assert resp.detail is not None and resp.detail != ""
        assert resp.suggested_next_actions == ["allocations.release", "allocations.request"]

    asyncio.run(_run())


def test_provision_retry_failed_system_copies_failure_detail_keys(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.FAILED)
            await _fail_provision_job(
                pool,
                alloc_id,
                sys_id,
                {"failure_message": "boom", "failure_detail_host": "host-7"},
            )
            resp = await _provision(pool, ctx(), alloc_id, provisioning_profile())
        assert resp.data["failure_detail_host"] == "host-7"

    asyncio.run(_run())


def test_provision_non_granted_allocation_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            async with pool.connection() as conn:
                await ALLOCATIONS.update_state(conn, UUID(alloc_id), AllocationState.RELEASING)
            resp = await _provision(pool, ctx(), alloc_id, provisioning_profile())
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.data["current_status"] == "releasing"

    asyncio.run(_run())


async def _second_granted_allocation(pool: AsyncConnectionPool) -> str:
    # A second granted allocation on the same registered resource (same project), so two
    # provisions can race the per-project system quota without a host-cap denial.
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT id FROM resources LIMIT 1")
        res_row = await cur.fetchone()
        assert res_row is not None
        alloc = await ALLOCATIONS.insert(
            conn,
            Allocation(
                id=uuid4(),
                created_at=TEST_DT,
                updated_at=TEST_DT,
                principal="user-1",
                project="proj",
                resource_id=res_row["id"],
                state=AllocationState.GRANTED,
            ),
        )
    return str(alloc.id)


def test_provision_at_system_quota_is_quota_exceeded_no_writes(migrated_url: str) -> None:
    # max_concurrent_systems=1: the first provision fills the quota; the second (a
    # distinct granted allocation, same project) is denied quota_exceeded and writes
    # neither a System nor a job, leaving the allocation granted.
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            first_alloc = await granted_allocation(pool, systems_quota=1)
            await _provision(pool, ctx(), first_alloc, provisioning_profile())
            second_alloc = await _second_granted_allocation(pool)
            resp = await _provision(pool, ctx(), second_alloc, provisioning_profile())
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM systems")
                sys_n = await cur.fetchone()
                await cur.execute("SELECT count(*) AS n FROM jobs")
                job_n = await cur.fetchone()
                await cur.execute("SELECT state FROM allocations WHERE id = %s", (second_alloc,))
                alloc_row = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == "quota_exceeded"
        assert sys_n is not None and sys_n["n"] == 1  # only the first
        assert job_n is not None and job_n["n"] == 1  # only the first
        assert alloc_row is not None and alloc_row["state"] == "granted"  # untouched

    asyncio.run(_run())


def test_provision_no_quota_row_is_quota_exceeded(migrated_url: str) -> None:
    # Fail-closed: a project with no quota row cannot provision (ADR-0007 §4).
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            async with pool.connection() as conn:
                await conn.execute("DELETE FROM quotas WHERE project = %s", ("proj",))
            resp = await _provision(pool, ctx(), alloc_id, provisioning_profile())
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM systems")
                sys_n = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == "quota_exceeded"
        assert sys_n is not None and sys_n["n"] == 0

    asyncio.run(_run())


def test_provision_quota_counts_only_non_terminal_systems(migrated_url: str) -> None:
    # A torn_down System does not occupy a quota slot; with quota=1 and one terminal
    # System already present, a fresh provision still succeeds.
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            spent_alloc = await granted_allocation(pool, systems_quota=1)
            await seed_system(pool, spent_alloc, SystemState.TORN_DOWN)
            fresh_alloc = await _second_granted_allocation(pool)
            resp = await _provision(pool, ctx(), fresh_alloc, provisioning_profile())
        assert resp.status == "queued"

    asyncio.run(_run())


def test_provision_unknown_domain_param_is_config_error_no_job(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            bad = provisioning_profile()
            bad["provider"]["local-libvirt"]["domain_xml_params"]["bogus"] = "x"
            resp = await _provision(pool, ctx(), alloc_id, bad)
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM systems")
                sys_n = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert sys_n is not None and sys_n["n"] == 0  # validated before any write

    asyncio.run(_run())


def test_provision_kind_mismatched_profile_is_config_error_no_system_or_job(
    migrated_url: str,
) -> None:
    # #1899, ADR-0549: a profile section that is not the allocated Resource's kind is rejected at
    # create with a typed envelope naming both sides — not a bare AttributeError out of the
    # policy, and not a persisted System that can never reach ready.
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            resp = await _provision(pool, ctx(), alloc_id, _kind_mismatched_profile())
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM systems")
                sys_n = await cur.fetchone()
                await cur.execute("SELECT count(*) AS n FROM jobs")
                job_n = await cur.fetchone()
                await cur.execute("SELECT state FROM allocations WHERE id = %s", (alloc_id,))
                alloc_row = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.detail is not None
        assert "fault-inject" in resp.detail and "local-libvirt" in resp.detail
        assert resp.data["profile_provider_section"] == "fault-inject"
        assert resp.data["resource_kind"] == "local-libvirt"
        assert sys_n is not None and sys_n["n"] == 0
        assert job_n is not None and job_n["n"] == 0
        assert alloc_row is not None and alloc_row["state"] == "granted"

    asyncio.run(_run())


def test_provision_libvirt_profile_under_fault_inject_policy_writes_nothing(
    migrated_url: str,
) -> None:
    # The inverse direction, and the severe half of #1899: a fault-inject Resource holding a
    # local-libvirt profile was accepted OUTRIGHT — fault-inject's rootfs_source returns None and
    # its validate_profile was a no-op — so the System was minted and the job enqueued, and the
    # fault-inject provisioner discards the profile, so it even reached `ready` before dying at
    # first use. The handlers carry the policy and nothing on this path reads the Resource kind
    # again, so the policy is what stands in for it; granted_allocation still seeds a local
    # resource row, hence "under fault-inject policy" rather than "on a fault-inject Resource".
    async def _run() -> None:
        handlers = SystemProvisionHandlers(
            FaultInjectProfilePolicy(), TEST_COMPONENT_SOURCES, _noop_rootfs_validator
        )
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            resp = await handlers.provision_system(
                pool, ctx(), allocation_id=alloc_id, profile=provisioning_profile()
            )
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM systems")
                sys_n = await cur.fetchone()
                await cur.execute("SELECT count(*) AS n FROM jobs")
                job_n = await cur.fetchone()
                await cur.execute("SELECT state FROM allocations WHERE id = %s", (alloc_id,))
                alloc_row = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.detail is not None
        assert "local-libvirt" in resp.detail and "fault-inject" in resp.detail
        assert resp.data["profile_provider_section"] == "local-libvirt"
        assert resp.data["resource_kind"] == "fault-inject"
        assert sys_n is not None and sys_n["n"] == 0  # was 1 before ADR-0549
        assert job_n is not None and job_n["n"] == 0  # was 1 before ADR-0549
        assert alloc_row is not None and alloc_row["state"] == "granted"

    asyncio.run(_run())


def test_provision_rejects_unsupported_artifact_rootfs_before_system_and_job(
    migrated_url: str,
) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            resp = await _provision(pool, ctx(), alloc_id, _artifact_rootfs_profile())
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM systems")
                sys_n = await cur.fetchone()
                await cur.execute("SELECT count(*) AS n FROM jobs")
                job_n = await cur.fetchone()
                await cur.execute("SELECT state FROM allocations WHERE id = %s", (alloc_id,))
                alloc_row = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert sys_n is not None and sys_n["n"] == 0
        assert job_n is not None and job_n["n"] == 0
        assert alloc_row is not None and alloc_row["state"] == "granted"

    asyncio.run(_run())


def test_provision_rejects_local_rootfs_outside_allowed_root_before_system_and_job(
    migrated_url: str, tmp_path: Path
) -> None:
    outside = tmp_path / "outside.qcow2"
    outside.write_bytes(b"rootfs")
    allowed_root = tmp_path / "allowed"
    allowed_root.mkdir()

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            resp = await _provision_handlers(_rootfs_validator(allowed_root)).provision_system(
                pool,
                ctx(),
                allocation_id=alloc_id,
                profile=_local_rootfs_profile(outside),
            )
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM systems")
                sys_n = await cur.fetchone()
                await cur.execute("SELECT count(*) AS n FROM jobs")
                job_n = await cur.fetchone()
                await cur.execute("SELECT state FROM allocations WHERE id = %s", (alloc_id,))
                alloc_row = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert sys_n is not None and sys_n["n"] == 0
        assert job_n is not None and job_n["n"] == 0
        assert alloc_row is not None and alloc_row["state"] == "granted"

    asyncio.run(_run())


def test_provision_without_operator_raises(migrated_url: str) -> None:
    from kdive.security.authz.rbac import AuthorizationError

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            with pytest.raises(AuthorizationError):
                await _provision(pool, ctx(Role.VIEWER), alloc_id, provisioning_profile())

    asyncio.run(_run())


def test_provision_viewer_denied_before_provider_rootfs_validation(
    migrated_url: str, tmp_path: Path
) -> None:
    calls: list[ComponentRef] = []
    outside = tmp_path / "outside.qcow2"
    outside.write_bytes(b"rootfs")

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            with pytest.raises(AuthorizationError):
                await _provision_handlers(_failing_rootfs_validator(calls)).provision_system(
                    pool,
                    ctx(Role.VIEWER),
                    allocation_id=alloc_id,
                    profile=_local_rootfs_profile(outside),
                )

    asyncio.run(_run())
    assert calls == []


def test_provision_foreign_allocation_is_not_found(migrated_url: str) -> None:
    """An Allocation outside the caller's projects is not found, never a cross-project mint."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            resp = await _provision(
                pool, ctx(projects=("other",)), alloc_id, provisioning_profile()
            )
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM systems")
                sys_n = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert sys_n is not None and sys_n["n"] == 0

    asyncio.run(_run())


def test_provision_malformed_uuid_is_invalid_uuid(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            resp = await _provision(pool, ctx(), "not-a-uuid", provisioning_profile())
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.data["reason"] == "invalid_uuid"
        assert resp.detail is not None
        assert "allocation_id" in resp.detail and "not-a-uuid" in resp.detail

    asyncio.run(_run())


# --- provision handler ---------------------------------------------------------------------


def test_provision_handler_drives_system_ready(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.PROVISIONING)
            job = await _claimed_provision(pool, sys_id, alloc_id)
            prov = FakeProvisioning()
            async with pool.connection() as conn:
                result = await run_claimed(
                    systems_handlers.provision_handler,
                    conn,
                    job,
                    resolver=provider_resolver(provisioner=prov),
                )
            assert result == sys_id
            assert prov.provisioned == [UUID(sys_id)]
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state, domain_name FROM systems WHERE id = %s", (sys_id,))
                row = await cur.fetchone()
        assert row is not None and row["state"] == "ready"
        assert row["domain_name"] == f"kdive-{sys_id}"

    asyncio.run(_run())


def test_provision_handler_stamps_active_started_at_on_ready(migrated_url: str) -> None:
    """The provisioning->ready edge stamps the allocation's active_started_at (ADR-0007 §3).

    The billing interval opens when the first System reaches ready; a null
    active_started_at would reconcile every active allocation at active_hours = 0.
    """

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            # The genuine path flips the allocation granted->active at provision time.
            async with pool.connection() as conn:
                await ALLOCATIONS.update_state(conn, UUID(alloc_id), AllocationState.ACTIVE)
            sys_id = await seed_system(pool, alloc_id, SystemState.PROVISIONING)
            job = await _claimed_provision(pool, sys_id, alloc_id)
            async with pool.connection() as conn:
                await run_claimed(
                    systems_handlers.provision_handler,
                    conn,
                    job,
                    resolver=provider_resolver(provisioner=FakeProvisioning()),
                )
                alloc = await ALLOCATIONS.get(conn, UUID(alloc_id))
            assert alloc is not None
            assert alloc.active_started_at is not None  # billing interval opened

    asyncio.run(_run())


def test_provision_handler_does_not_restamp_active_started_at(migrated_url: str) -> None:
    """A second System reaching ready (or a re-run) leaves the original interval start.

    active_started_at is first-write-wins so the interval anchors on the first ready,
    never sliding forward when another System on the same allocation provisions later.
    """

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            anchor = datetime(2026, 1, 1, 12, tzinfo=UTC)
            async with pool.connection() as conn:
                await ALLOCATIONS.update_state(conn, UUID(alloc_id), AllocationState.ACTIVE)
                await conn.execute(
                    "UPDATE allocations SET active_started_at = %s WHERE id = %s",
                    (anchor, UUID(alloc_id)),
                )
            sys_id = await seed_system(pool, alloc_id, SystemState.PROVISIONING)
            job = await _claimed_provision(pool, sys_id, alloc_id)
            async with pool.connection() as conn:
                await run_claimed(
                    systems_handlers.provision_handler,
                    conn,
                    job,
                    resolver=provider_resolver(provisioner=FakeProvisioning()),
                )
                alloc = await ALLOCATIONS.get(conn, UUID(alloc_id))
            assert alloc is not None
            assert alloc.active_started_at == anchor  # unchanged by the second ready

    asyncio.run(_run())


def test_provision_handler_retry_on_ready_is_noop(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            job = await _claimed_provision(pool, sys_id, alloc_id)
            prov = FakeProvisioning()
            async with pool.connection() as conn:
                await run_claimed(
                    systems_handlers.provision_handler,
                    conn,
                    job,
                    resolver=provider_resolver(provisioner=prov),
                )
            assert prov.provisioned == []  # already up; provider not called again

    asyncio.run(_run())


def test_provision_handler_provider_failure_sets_system_failed(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.PROVISIONING)
            job = await _claimed_provision(pool, sys_id, alloc_id)
            prov = FakeProvisioning(provision_error=True)
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError):
                    await run_claimed(
                        systems_handlers.provision_handler,
                        conn,
                        job,
                        resolver=provider_resolver(provisioner=prov),
                    )
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state, domain_name FROM systems WHERE id = %s", (sys_id,))
                row = await cur.fetchone()
        assert row is not None and row["state"] == "failed"
        assert row["domain_name"] is None

    asyncio.run(_run())


def test_provision_handler_failure_when_already_terminal_preserves_category(
    migrated_url: str,
) -> None:
    # The provider fails AND a concurrent teardown already drove the System torn_down. The
    # failed-branch transition is illegal (torn_down->failed), but the handler tolerates that
    # and re-raises the original PROVISIONING_FAILURE (not the masking IllegalTransition).
    class _FailAfterTerminal(FakeProvisioning):
        def __init__(self, url: str) -> None:
            super().__init__(provision_error=True)
            self._url = url

        def provision(
            self,
            system_id: UUID,
            profile: Any,
            *,
            overlay_customizers: tuple[Any, ...] = (),
            bootstrap_pubkey: str | None = None,
            job_id: UUID | None = None,
        ) -> str:
            with psycopg.connect(self._url, autocommit=True) as c:
                c.execute("UPDATE systems SET state = 'torn_down' WHERE id = %s", (system_id,))
            # raises PROVISIONING_FAILURE
            return super().provision(system_id, profile, overlay_customizers=overlay_customizers)

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.PROVISIONING)
            job = await _claimed_provision(pool, sys_id, alloc_id)
            prov = _FailAfterTerminal(migrated_url)
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError) as caught:
                    await run_claimed(
                        systems_handlers.provision_handler,
                        conn,
                        job,
                        resolver=provider_resolver(provisioner=prov),
                    )
            assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                row = await cur.fetchone()
        assert row is not None and row["state"] == "torn_down"  # left terminal, not failed

    asyncio.run(_run())


def test_provision_handler_terminal_system_reaps_without_provisioning(migrated_url: str) -> None:
    # A provision job whose System is already terminal on entry does not re-provision, but it
    # idempotently reaps the deterministic domain — the durable retry point for a compensation
    # that failed on an earlier run (NULL domain_name -> deterministic name).
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.TORN_DOWN)
            job = await _claimed_provision(pool, sys_id, alloc_id)
            prov = FakeProvisioning()
            async with pool.connection() as conn:
                result = await run_claimed(
                    systems_handlers.provision_handler,
                    conn,
                    job,
                    resolver=provider_resolver(provisioner=prov),
                )
        assert result == sys_id
        assert prov.provisioned == []  # not re-provisioned
        assert prov.torn_down == [f"kdive-{sys_id}"]  # but the domain is idempotently reaped

    asyncio.run(_run())


def test_provision_handler_failed_compensation_retries_reap_on_requeue(migrated_url: str) -> None:
    # provision creates the domain, a concurrent teardown drives torn_down, and the finalize
    # compensation teardown fails transiently (handler raises -> job requeues). The requeue must
    # re-attempt the reap from the terminal-entry path rather than leaking the created domain.
    class _RacingThenTeardownFails(FakeProvisioning):
        def __init__(self, url: str) -> None:
            super().__init__()
            self._url = url
            self._fail_next_teardown = True

        def provision(
            self,
            system_id: UUID,
            profile: Any,
            *,
            overlay_customizers: tuple[Any, ...] = (),
            bootstrap_pubkey: str | None = None,
            job_id: UUID | None = None,
        ) -> str:
            name = super().provision(system_id, profile, overlay_customizers=overlay_customizers)
            with psycopg.connect(self._url, autocommit=True) as c:
                c.execute("UPDATE systems SET state = 'torn_down' WHERE id = %s", (system_id,))
            return name

        def teardown(self, domain_name: str) -> None:
            if self._fail_next_teardown:
                self._fail_next_teardown = False
                raise CategorizedError("transient", category=ErrorCategory.INFRASTRUCTURE_FAILURE)
            super().teardown(domain_name)

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.PROVISIONING)
            job = await _claimed_provision(pool, sys_id, alloc_id)
            prov = _RacingThenTeardownFails(migrated_url)
            async with pool.connection() as conn:
                # finalize compensation teardown failed
                with pytest.raises(CategorizedError) as failed:
                    await run_claimed(
                        systems_handlers.provision_handler,
                        conn,
                        job,
                        resolver=provider_resolver(provisioner=prov),
                    )
            assert prov.torn_down == []  # nothing reaped yet — the domain is still leaked
            async with pool.connection() as conn:  # requeue
                job = await claim_job(conn, await fail_claimed(conn, job, failed.value))
                assert job.attempt == 2
                result = await run_claimed(
                    systems_handlers.provision_handler,
                    conn,
                    job,
                    resolver=provider_resolver(provisioner=prov),
                )
            assert result == sys_id
            assert prov.provisioned == [UUID(sys_id)]  # provider NOT re-invoked on the requeue
            assert prov.torn_down == [f"kdive-{sys_id}"]  # the created domain is finally reaped

    asyncio.run(_run())


def test_provision_handler_missing_row_is_infra_failure(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            job = await _claimed_provision(pool, str(uuid4()), alloc_id)
            prov = FakeProvisioning()
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError) as caught:
                    await run_claimed(
                        systems_handlers.provision_handler,
                        conn,
                        job,
                        resolver=provider_resolver(provisioner=prov),
                    )
        assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE

    asyncio.run(_run())


def test_provision_handler_superseded_midflight_tears_down_created_domain(
    migrated_url: str,
) -> None:
    class _RacingProvisioning(FakeProvisioning):
        """Drives the System torn_down before returning — a deterministic mid-flight race."""

        def __init__(self, url: str) -> None:
            super().__init__()
            self._url = url

        def provision(
            self,
            system_id: UUID,
            profile: Any,
            *,
            overlay_customizers: tuple[Any, ...] = (),
            bootstrap_pubkey: str | None = None,
            job_id: UUID | None = None,
        ) -> str:
            name = super().provision(system_id, profile, overlay_customizers=overlay_customizers)
            with psycopg.connect(self._url, autocommit=True) as c:
                c.execute("UPDATE systems SET state = 'torn_down' WHERE id = %s", (system_id,))
            return name

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.PROVISIONING)
            job = await _claimed_provision(pool, sys_id, alloc_id)
            prov = _RacingProvisioning(migrated_url)
            async with pool.connection() as conn:
                result = await run_claimed(
                    systems_handlers.provision_handler,
                    conn,
                    job,
                    resolver=provider_resolver(provisioner=prov),
                )
            assert result == sys_id
            assert prov.torn_down == [f"kdive-{sys_id}"]  # the created domain was cleaned up
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                row = await cur.fetchone()
        assert row is not None and row["state"] == "torn_down"  # never resurrected to ready

    asyncio.run(_run())


def test_provision_handler_concurrent_same_job_ready_does_not_tear_down(migrated_url: str) -> None:
    # A lease lapse double-run: another worker already finalized this provision to `ready`.
    # The finalize must NOT tear down the (live) domain — `ready` is not a teardown.
    class _RacingToReady(FakeProvisioning):
        def __init__(self, url: str) -> None:
            super().__init__()
            self._url = url

        def provision(
            self,
            system_id: UUID,
            profile: Any,
            *,
            overlay_customizers: tuple[Any, ...] = (),
            bootstrap_pubkey: str | None = None,
            job_id: UUID | None = None,
        ) -> str:
            name = super().provision(system_id, profile, overlay_customizers=overlay_customizers)
            with psycopg.connect(self._url, autocommit=True) as c:
                c.execute(
                    "UPDATE systems SET state = 'ready', domain_name = %s WHERE id = %s",
                    (name, system_id),
                )
            return name

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.PROVISIONING)
            job = await _claimed_provision(pool, sys_id, alloc_id)
            prov = _RacingToReady(migrated_url)
            async with pool.connection() as conn:
                result = await run_claimed(
                    systems_handlers.provision_handler,
                    conn,
                    job,
                    resolver=provider_resolver(provisioner=prov),
                )
            assert result == sys_id
            assert prov.torn_down == []  # the live domain was left alone
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                row = await cur.fetchone()
        assert row is not None and row["state"] == "ready"

    asyncio.run(_run())


async def _seed_system_with_profile(
    pool: AsyncConnectionPool, alloc_id: str, state: SystemState, profile: dict[str, Any]
) -> str:
    async with pool.connection() as conn:
        system = await SYSTEMS.insert(
            conn,
            System(
                id=uuid4(),
                created_at=TEST_DT,
                updated_at=TEST_DT,
                principal="user-1",
                project="proj",
                allocation_id=UUID(alloc_id),
                state=state,
                provisioning_profile=profile,
            ),
        )
    return str(system.id)


# --- systems.teardown tool + handler -------------------------------------------------------


async def _teardown(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    system_id: str,
    *,
    resolver: ProviderResolver | None = None,
):
    return await teardown_system(pool, ctx, system_id, resolver=resolver)


def _teardown_profile() -> dict[str, Any]:
    p = provisioning_profile()
    p["provider"]["local-libvirt"]["destructive_ops"] = ["teardown"]
    return p


async def _seed_teardown_system(
    pool: AsyncConnectionPool,
    alloc_id: str,
    state: SystemState,
    *,
    profile: dict[str, Any] | None = None,
) -> str:
    sys_id = await seed_system(pool, alloc_id, state)
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE systems SET provisioning_profile = %s WHERE id = %s",
            (Jsonb(profile or _teardown_profile()), sys_id),
        )
    return sys_id


def test_teardown_admin_enqueues_job(migrated_url: str) -> None:
    # ADR-0129: admin on the owning project may tear down; teardown runs no destructive gate.
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_teardown_system(pool, alloc_id, SystemState.READY)
            resp = await _teardown(pool, ctx(Role.ADMIN), sys_id)
            assert resp.data["system_id"] == sys_id
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM jobs WHERE dedup_key = %s", (f"{sys_id}:teardown",)
                )
                row = await cur.fetchone()
        assert row is not None and row["n"] == 1

    asyncio.run(_run())


async def _seed_retired_teardown_authority(
    conn: psycopg.AsyncConnection,
    seeded: Any,
    *,
    purpose: str = "recover",
    current: bool = False,
    provider_kind: str = "local-libvirt",
) -> None:
    """Persist the durable route that System teardown must use, not infer."""
    job_id = uuid4()
    worker = f"worker-{uuid4()}"
    await conn.execute(
        "INSERT INTO jobs (id, kind, payload, state, max_attempts, authorizing, dedup_key) "
        "VALUES (%s, 'boot', %s, 'succeeded', 3, %s, %s)",
        (
            job_id,
            Jsonb({"run_id": str(seeded.run_id)}),
            Jsonb({"principal": "p", "agent_session": None, "project": "proj"}),
            f"seed-authority-{job_id}",
        ),
    )
    await conn.execute(
        "INSERT INTO worker_incarnations "
        "(incarnation, authority_kind, authority_binding, credential_hash, fence_protocol) "
        "VALUES (%s, 'docker', '{}'::jsonb, %s, 4)",
        (worker, uuid4().bytes * 2),
    )
    row = await conn.execute(
        "SELECT s.allocation_id, e.plan_identity FROM systems AS s "
        "JOIN external_boot_activations AS e ON e.system_id = s.id "
        "WHERE s.id = %s AND e.id = %s",
        (seeded.system_id, seeded.activation.id),
    )
    authority_row = await row.fetchone()
    assert authority_row is not None
    allocation_id, plan_identity = authority_row
    await conn.execute(
        "INSERT INTO external_boot_authorities "
        "(system_id, allocation_id, activation_id, run_id, plan_identity, job_id, job_attempt, "
        "purpose, provider_kind, authority_instance, worker_incarnation, operation, "
        "operation_identity, operation_digest, generation, state, acknowledged_at, retired_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, 1, %s, %s, 'authority-a', %s, "
        "%s, 'prior-recovery', %s, 1, %s, now(), CASE WHEN %s THEN NULL ELSE now() END)",
        (
            seeded.system_id,
            allocation_id,
            seeded.activation.id,
            seeded.run_id,
            plan_identity,
            job_id,
            purpose,
            provider_kind,
            worker,
            purpose,
            "sha256:" + "2" * 64,
            "current" if current else "retired",
            current,
        ),
    )


@pytest.mark.parametrize(
    ("state", "cleanup_complete", "ready_reservation"),
    [
        (ExternalBootActivationState.ACTIVE, False, True),
        (ExternalBootActivationState.RECOVERED, True, False),
    ],
)
def test_teardown_with_external_boot_history_enqueues_authority_marker(
    migrated_url: str,
    state: ExternalBootActivationState,
    cleanup_complete: bool,
    ready_reservation: bool,
) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            system_id = await _seed_teardown_system(pool, alloc_id, SystemState.READY)
            run_id = await _seed_run(pool, system_id, RunState.SUCCEEDED)
            async with pool.connection() as conn:
                seeded = await seed_activation(
                    conn,
                    state=state,
                    cleanup_complete=cleanup_complete,
                    ready_reservation=ready_reservation,
                    system_id=UUID(system_id),
                    run_id=UUID(run_id),
                )
                await _seed_retired_teardown_authority(conn, seeded)
            response = await _teardown(
                pool,
                ctx(Role.ADMIN),
                system_id,
                resolver=provider_resolver(external_boot=ExternalBootOperations()),
            )
            assert response.status == "queued", response.model_dump()
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (system_id,))
                system = await cur.fetchone()
                await cur.execute("SELECT payload FROM jobs WHERE id = %s", (response.object_id,))
                job = await cur.fetchone()

        assert system is not None and system["state"] == "ready"
        assert job is not None
        marker = job["payload"]["external_boot_authority_v1"]
        assert marker == {
            "activation_id": str(seeded.activation.id),
            "run_id": run_id,
            "system_id": system_id,
            "plan_identity": seeded.activation.plan_identity,
            "purpose": "teardown",
            "provider_kind": "local-libvirt",
            "authority_instance": "authority-a",
            "operation": "teardown",
            "operation_identity": marker["operation_identity"],
        }
        assert marker["operation_identity"].startswith("sha256:")

    asyncio.run(_run())


@pytest.mark.parametrize("provider_kind", ["local-libvirt", "remote-libvirt"])
def test_teardown_of_preparing_activation_enqueues_authority_marker(
    migrated_url: str, provider_kind: str
) -> None:
    """#2961: a preparing activation, with its activate authority still current, is torn down.

    #3016: a remote-libvirt one that never opened its module reap obligation carries no receipt.
    """

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            system_id = await _seed_teardown_system(pool, alloc_id, SystemState.READY)
            run_id = await _seed_run(pool, system_id, RunState.RUNNING)
            async with pool.connection() as conn:
                seeded = await seed_activation(
                    conn,
                    state=ExternalBootActivationState.PREPARING,
                    system_id=UUID(system_id),
                    run_id=UUID(run_id),
                )
                await conn.execute(
                    "INSERT INTO external_boot_reservations "
                    "(activation_id, store_identity, owner_key, reserved_bytes, state) "
                    "VALUES (%s, 'stores/main', %s, 4096, 'pending')",
                    (seeded.activation.id, f"owners/{seeded.activation.id}"),
                )
                resolver = provider_resolver(external_boot=ExternalBootOperations())
                if provider_kind == "remote-libvirt":
                    await conn.execute(
                        "UPDATE resources SET kind = 'remote-libvirt' "
                        "WHERE id = (SELECT resource_id FROM allocations WHERE id = %s)",
                        (alloc_id,),
                    )
                    await conn.execute(
                        "UPDATE runs SET target_kind = 'remote-libvirt' WHERE id = %s", (run_id,)
                    )
                    local = resolver.resolve(ResourceKind.LOCAL_LIBVIRT)
                    resolver = ProviderResolver({ResourceKind.REMOTE_LIBVIRT: local})
                await _seed_retired_teardown_authority(
                    conn, seeded, purpose="activate", current=True, provider_kind=provider_kind
                )
            response = await _teardown(pool, ctx(Role.ADMIN), system_id, resolver=resolver)
            assert response.status == "queued", response.model_dump()
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT kind, payload FROM jobs WHERE id = %s", (response.object_id,)
                )
                job = await cur.fetchone()
                await cur.execute(
                    "SELECT state FROM external_boot_reservations WHERE activation_id = %s",
                    (seeded.activation.id,),
                )
                reservation = await cur.fetchone()

        assert job is not None and job["kind"] == "teardown"
        marker = job["payload"]["external_boot_authority_v1"]
        assert marker["activation_id"] == str(seeded.activation.id)
        assert (marker["purpose"], marker["operation"]) == ("teardown", "teardown")
        assert marker["provider_kind"] == provider_kind
        assert "external_boot_plan_v1" not in job["payload"]
        assert job["payload"].get("remote_module_attempt_v1") is None
        # Enqueueing credits nothing: only the authority's teardown receipt ends the reservation.
        assert reservation == {"state": "pending"}

    asyncio.run(_run())


async def _seed_authority_teardown_system(pool: AsyncConnectionPool) -> str:
    """A fresh external-boot System whose teardown must take the authority route."""
    alloc_id = await granted_allocation(pool)
    system_id = await _seed_teardown_system(pool, alloc_id, SystemState.READY)
    run_id = await _seed_run(pool, system_id, RunState.SUCCEEDED)
    async with pool.connection() as conn:
        seeded = await seed_activation(
            conn,
            state=ExternalBootActivationState.ACTIVE,
            ready_reservation=True,
            system_id=UUID(system_id),
            run_id=UUID(run_id),
        )
        await _seed_retired_teardown_authority(conn, seeded)
    return system_id


async def _authority_teardown_job(pool: AsyncConnectionPool) -> tuple[str, str]:
    """Enqueue one authority teardown for a fresh external-boot System; return System and job."""
    system_id = await _seed_authority_teardown_system(pool)
    first = await _teardown(
        pool,
        ctx(Role.ADMIN),
        system_id,
        resolver=provider_resolver(external_boot=ExternalBootOperations()),
    )
    assert first.status == "queued", first.model_dump()
    return system_id, first.object_id


_JOB_COLUMNS = "SELECT state, attempt, payload FROM jobs WHERE id = %s"


def test_teardown_recycles_failed_authority_job_with_identical_marker(migrated_url: str) -> None:
    """#2884: an exhausted authority teardown is re-run by the next public teardown."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            system_id, job_id = await _authority_teardown_job(pool)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE jobs SET state = 'failed', attempt = max_attempts, "
                    "error_category = 'conflict' WHERE id = %s",
                    (job_id,),
                )
                before = await (await conn.execute(_JOB_COLUMNS, (job_id,))).fetchone()
            response = await _teardown(
                pool,
                ctx(Role.ADMIN),
                system_id,
                resolver=provider_resolver(external_boot=ExternalBootOperations()),
            )
            async with pool.connection() as conn:
                after = await (await conn.execute(_JOB_COLUMNS, (job_id,))).fetchone()

        assert response.status == "queued", response.model_dump()
        assert response.object_id == job_id
        assert before is not None and after is not None
        assert after == ("queued", 0, before[2])

    asyncio.run(_run())


@pytest.mark.parametrize("prior", ["queued", "succeeded", "canceled", "failed-other-marker"])
def test_teardown_does_not_recycle_authority_job(migrated_url: str, prior: str) -> None:
    """Only a failed job with the identical marker is re-run; every other prior replays."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            system_id, job_id = await _authority_teardown_job(pool)
            async with pool.connection() as conn:
                if prior == "failed-other-marker":
                    await conn.execute(
                        "UPDATE jobs SET state = 'failed', attempt = max_attempts, "
                        "error_category = 'conflict', payload = jsonb_set(payload, "
                        "'{external_boot_authority_v1,operation_identity}', %s) WHERE id = %s",
                        (Jsonb("sha256:" + "0" * 64), job_id),
                    )
                elif prior != "queued":
                    await conn.execute("UPDATE jobs SET state = %s WHERE id = %s", (prior, job_id))
                before = await (await conn.execute(_JOB_COLUMNS, (job_id,))).fetchone()
            response = await _teardown(
                pool,
                ctx(Role.ADMIN),
                system_id,
                resolver=provider_resolver(external_boot=ExternalBootOperations()),
            )
            async with pool.connection() as conn:
                after = await (await conn.execute(_JOB_COLUMNS, (job_id,))).fetchone()

        assert response.object_id == job_id
        assert before is not None and after == before
        assert response.status == before[0]

    asyncio.run(_run())


_RECYCLE_AUDIT_SQL = (
    "SELECT principal FROM audit_log WHERE tool = 'systems.teardown' "
    "AND transition = 'teardown:recycled' AND object_id = %s"
)
_JOB_PRINCIPAL_SQL = "SELECT authorizing->>'principal' FROM jobs WHERE id = %s"


async def _recycle_audit_principals(pool: AsyncConnectionPool, system_id: str) -> list[str]:
    async with pool.connection() as conn:
        cur = await conn.execute(_RECYCLE_AUDIT_SQL, (UUID(system_id),))
        return [row[0] for row in await cur.fetchall()]


def test_authority_recycle_keeps_first_principal_and_audits_requester(migrated_url: str) -> None:
    """#3544, ADR-0447: the first enqueuer stays `authorizing`; the recycler gets an audit row."""

    async def _run() -> None:
        resolver = provider_resolver(external_boot=ExternalBootOperations())
        second = replace(ctx(Role.ADMIN), principal="user-2")
        async with systems_support.pool(migrated_url) as pool:
            system_id, job_id = await _authority_teardown_job(pool)
            first_rows = await _recycle_audit_principals(pool, system_id)
            replay = await _teardown(pool, second, system_id, resolver=resolver)
            replay_rows = await _recycle_audit_principals(pool, system_id)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE jobs SET state = 'failed', attempt = max_attempts, "
                    "error_category = 'conflict' WHERE id = %s",
                    (job_id,),
                )
            recycled = await _teardown(pool, second, system_id, resolver=resolver)
            async with pool.connection() as conn:
                row = await (await conn.execute(_JOB_PRINCIPAL_SQL, (job_id,))).fetchone()
            recycled_rows = await _recycle_audit_principals(pool, system_id)

        assert first_rows == [] and replay_rows == []
        assert replay.object_id == recycled.object_id == job_id
        assert row == ("user-1",)
        assert recycled_rows == ["user-2"]

    asyncio.run(_run())


def test_force_teardown_authority_recycle_writes_only_the_platform_audit_row(
    migrated_url: str,
) -> None:
    """#3544: break-glass keeps its one platform row and adds no project audit row."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            system_id, job_id = await _authority_teardown_job(pool)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE jobs SET state = 'failed', attempt = max_attempts, "
                    "error_category = 'conflict' WHERE id = %s",
                    (job_id,),
                )
            resolver = provider_resolver(external_boot=ExternalBootOperations())
            response, platform_rows = await _force_teardown(pool, system_id, resolver)
            async with pool.connection() as conn:
                row = await (await conn.execute(_JOB_PRINCIPAL_SQL, (job_id,))).fetchone()
            rows = await _recycle_audit_principals(pool, system_id)

        assert response.status == "queued", response.model_dump()
        assert row == ("user-1",)
        assert platform_rows == 1
        assert rows == []

    asyncio.run(_run())


_RUNNING_JOB_COLUMNS = (
    "SELECT state, attempt, max_attempts, worker_id, lease_expires_at, payload "
    "FROM jobs WHERE id = %s"
)


async def _run_final_attempt(pool: AsyncConnectionPool, job_id: str, *, lease: str) -> None:
    """Put ``job_id`` on its final charged attempt, held by a registered worker."""
    worker_id = f"local:final-attempt-{uuid4()}"
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO worker_incarnations (incarnation, authority_kind, authority_binding, "
            "fence_protocol, credential_hash) VALUES (%s, 'local', '{}'::jsonb, %s, "
            "sha256(convert_to(%s, 'UTF8')))",
            (worker_id, CURRENT_WORKER_FENCE_PROTOCOL, worker_id),
        )
        await conn.execute(
            "UPDATE jobs SET state = 'running', attempt = max_attempts, worker_id = %s, "
            "lease_expires_at = clock_timestamp() + %s::interval, heartbeat_at = now() "
            "WHERE id = %s",
            (worker_id, lease, job_id),
        )


def test_teardown_recycles_lapsed_final_authority_attempt(migrated_url: str) -> None:
    """#2889: a final attempt whose lease lapsed no longer pins the public teardown."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            system_id, job_id = await _authority_teardown_job(pool)
            await _run_final_attempt(pool, job_id, lease="-1 second")
            async with pool.connection() as conn:
                before = await (await conn.execute(_RUNNING_JOB_COLUMNS, (job_id,))).fetchone()
            response = await teardown_system(
                pool,
                ctx(Role.ADMIN),
                system_id,
                idempotency_key="retired-route",
                resolver=provider_resolver(external_boot=ExternalBootOperations()),
            )
            async with pool.connection() as conn:
                key = await conn.execute(
                    "SELECT result FROM idempotency_keys WHERE principal=%s AND key=%s",
                    ("user-1", "retired-route"),
                )
                recorded = await key.fetchone()
                assert recorded is not None and set(recorded[0]) == {"envelope"}
                after = await (await conn.execute(_RUNNING_JOB_COLUMNS, (job_id,))).fetchone()
            audited = await _recycle_audit_principals(pool, system_id)

        assert response.status == "queued", response.model_dump()
        assert response.object_id == job_id
        assert before is not None and after is not None
        assert after == ("queued", before[1], before[1] + before[2], None, None, before[5])
        assert audited == ["user-1"]

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("resolver_external_boot", "lease"),
    [(True, "5 minutes"), (False, "5 minutes"), (False, "-1 second")],
    ids=["live-final-attempt", "live-final-attempt-unroutable", "lapsed-unroutable"],
)
def test_teardown_replays_final_authority_attempt_unchanged(
    migrated_url: str, resolver_external_boot: bool, lease: str
) -> None:
    """#2889: a live final attempt, or one whose marker cannot be rebuilt, replays unchanged."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            system_id, job_id = await _authority_teardown_job(pool)
            await _run_final_attempt(pool, job_id, lease=lease)
            async with pool.connection() as conn:
                before = await (await conn.execute(_RUNNING_JOB_COLUMNS, (job_id,))).fetchone()
            response = await _teardown(
                pool,
                ctx(Role.ADMIN),
                system_id,
                resolver=provider_resolver(
                    external_boot=ExternalBootOperations() if resolver_external_boot else None
                ),
            )
            async with pool.connection() as conn:
                after = await (await conn.execute(_RUNNING_JOB_COLUMNS, (job_id,))).fetchone()
            audited = await _recycle_audit_principals(pool, system_id)

        assert response.status == "running", response.model_dump()
        assert response.object_id == job_id
        assert before is not None and after == before
        assert audited == []

    asyncio.run(_run())


async def _ordinary_teardown_job(pool: AsyncConnectionPool, state: SystemState) -> tuple[str, str]:
    """Enqueue the ordinary teardown for a fresh System in ``state``; return System and job."""
    alloc_id = await granted_allocation(pool)
    system_id = await _seed_teardown_system(pool, alloc_id, state)
    first = await _teardown(pool, ctx(Role.ADMIN), system_id)
    assert first.status == "queued", first.model_dump()
    assert first.object_id is not None
    return system_id, first.object_id


@pytest.mark.parametrize("state", [SystemState.FAILED, SystemState.READY, SystemState.TEARING_DOWN])
def test_teardown_recycles_dead_lettered_ordinary_job(
    migrated_url: str, state: SystemState
) -> None:
    """#2929: a dead-lettered ordinary teardown, pre-#2913 category included, is re-run."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            system_id, job_id = await _ordinary_teardown_job(pool, state)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE jobs SET state = 'failed', attempt = max_attempts, "
                    "error_category = 'infrastructure_failure' WHERE id = %s",
                    (job_id,),
                )
                before = await (await conn.execute(_JOB_COLUMNS, (job_id,))).fetchone()
            response = await _teardown(pool, ctx(Role.ADMIN), system_id)
            async with pool.connection() as conn:
                after = await (await conn.execute(_JOB_COLUMNS, (job_id,))).fetchone()

        assert response.status == "queued", response.model_dump()
        assert response.object_id == job_id
        assert before is not None and after == ("queued", 0, before[2])

    asyncio.run(_run())


def test_ordinary_recycle_keeps_first_principal_and_audits_requester(migrated_url: str) -> None:
    """#3589, ADR-0447: an ordinary recycle keeps `authorizing`; the recycler gets one audit row."""

    async def _run() -> None:
        second = replace(ctx(Role.ADMIN), principal="user-2")
        async with systems_support.pool(migrated_url) as pool:
            system_id, job_id = await _ordinary_teardown_job(pool, SystemState.FAILED)
            first_rows = await _recycle_audit_principals(pool, system_id)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE jobs SET state = 'failed', attempt = max_attempts, "
                    "error_category = 'infrastructure_failure' WHERE id = %s",
                    (job_id,),
                )
            recycled = await _teardown(pool, second, system_id)
            async with pool.connection() as conn:
                row = await (await conn.execute(_JOB_PRINCIPAL_SQL, (job_id,))).fetchone()
                audit = await (
                    await conn.execute(
                        "SELECT args_digest FROM audit_log WHERE transition = "
                        "'teardown:recycled' AND object_id = %s",
                        (UUID(system_id),),
                    )
                ).fetchall()
            rows = await _recycle_audit_principals(pool, system_id)

        assert first_rows == []
        assert recycled.object_id == job_id
        assert row == ("user-1",)
        assert rows == ["user-2"]
        assert audit == [(args_digest({"system_id": system_id, "job_id": job_id}),)]

    asyncio.run(_run())


@pytest.mark.parametrize("prior", ["queued", "running", "running-lapsed", "succeeded", "canceled"])
def test_teardown_replays_live_or_settled_ordinary_job(migrated_url: str, prior: str) -> None:
    """#2929: only a failed ordinary teardown is re-run; live and settled jobs replay."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            system_id, job_id = await _ordinary_teardown_job(pool, SystemState.FAILED)
            if prior.startswith("running"):
                lease = "-1 minute" if prior == "running-lapsed" else "5 minutes"
                await _run_final_attempt(pool, job_id, lease=lease)
            async with pool.connection() as conn:
                if prior in ("succeeded", "canceled"):
                    await conn.execute("UPDATE jobs SET state = %s WHERE id = %s", (prior, job_id))
                before = await (await conn.execute(_JOB_COLUMNS, (job_id,))).fetchone()
            response = await _teardown(pool, ctx(Role.ADMIN), system_id)
            audited = await _recycle_audit_principals(pool, system_id)
            async with pool.connection() as conn:
                after = await (await conn.execute(_JOB_COLUMNS, (job_id,))).fetchone()

        assert response.object_id == job_id
        assert before is not None and after == before
        assert response.status == before[0]
        assert audited == []

    asyncio.run(_run())


_BREAKGLASS_ADMIN = RequestContext(
    principal="ops-admin",
    agent_session="sess-admin",
    projects=(),
    roles={},
    platform_roles=frozenset({PlatformRole.PLATFORM_ADMIN}),
)
_FORCE_TEARDOWN_AUDIT_SQL = (
    "SELECT count(*) FROM platform_audit_log WHERE tool = 'ops.force_teardown'"
)


async def _force_teardown(
    pool: AsyncConnectionPool, system_id: str, resolver: ProviderResolver | None
) -> tuple[Any, int]:
    """Drive break-glass `ops.force_teardown`; return its envelope and the audit row count."""
    response = await breakglass.force_teardown(
        pool, _BREAKGLASS_ADMIN, system_id=system_id, reason="stuck", resolver=resolver
    )
    async with pool.connection() as conn:
        row = await (await conn.execute(_FORCE_TEARDOWN_AUDIT_SQL)).fetchone()
    assert row is not None
    return response, row[0]


async def _ordinary_job_with_history(
    pool: AsyncConnectionPool, prior: str, worker: str | None
) -> tuple[str, str, Any]:
    """A System whose ordinary teardown row is ``prior`` and that has completed history."""
    system_id, job_id = await _ordinary_teardown_job(pool, SystemState.READY)
    run_id = await _seed_run(pool, system_id, RunState.SUCCEEDED)
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE jobs SET state = %s, worker_id = %s WHERE id = %s",
            (prior, worker, job_id),
        )
        seeded = await seed_activation(
            conn,
            state=ExternalBootActivationState.RECOVERED,
            cleanup_complete=True,
            ready_reservation=True,
            system_id=UUID(system_id),
            run_id=UUID(run_id),
        )
        await _seed_retired_teardown_authority(conn, seeded)
    return system_id, job_id, seeded


@pytest.mark.parametrize("via", ["systems.teardown", "ops.force_teardown"])
@pytest.mark.parametrize(
    ("prior", "worker", "replaced"),
    [("failed", None, True), ("canceled", None, True), ("canceled", "worker-live", False)],
)
def test_teardown_replaces_failed_ordinary_job_for_external_boot_history(
    migrated_url: str, prior: str, worker: str | None, replaced: bool, via: str
) -> None:
    """#2966: the worker refuses an ordinary job for history, so the public route replaces it.

    Break-glass `ops.force_teardown` takes the same route (#3007) and still writes its audit row.
    """

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            system_id, job_id, seeded = await _ordinary_job_with_history(pool, prior, worker)
            resolver = provider_resolver(external_boot=ExternalBootOperations())
            if via == "systems.teardown":
                response = await _teardown(pool, ctx(Role.ADMIN), system_id, resolver=resolver)
            else:
                response, audited = await _force_teardown(pool, system_id, resolver)
                assert audited == 1
            async with pool.connection() as conn:
                after = await (await conn.execute(_JOB_COLUMNS, (job_id,))).fetchone()

        if not replaced:
            # A claimed canceled attempt may still be running, so it keeps the conflict.
            assert response.data["reason"] == "ordinary_teardown_fenced_by_external_boot"
            assert after is not None and after[0] == prior
            return
        assert response.status == "queued", response.model_dump()
        assert response.object_id == job_id
        assert after is not None and after[0] == "queued"
        assert after[2]["external_boot_authority_v1"]["activation_id"] == str(seeded.activation.id)

    asyncio.run(_run())


def test_force_teardown_external_boot_history_needs_resolver(migrated_url: str) -> None:
    """#3007: with no authority resolver, break-glass refuses instead of recycling the job."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            system_id, job_id, _ = await _ordinary_job_with_history(pool, "failed", None)
            response, audited = await _force_teardown(pool, system_id, None)
            async with pool.connection() as conn:
                after = await (await conn.execute(_JOB_COLUMNS, (job_id,))).fetchone()

        assert response.error_category == ErrorCategory.CONFIGURATION_ERROR, response.model_dump()
        assert response.data["reason"] == "external_boot_teardown_authority_unresolved"
        assert after is not None and after[0] == "failed"
        assert "external_boot_authority_v1" not in after[2]
        assert audited == 1

    asyncio.run(_run())


def test_force_teardown_ordinary_path_runs_admission_matrix(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3007: break-glass keeps the matrix call `systems.teardown` makes before an ordinary job."""

    async def _deny(*_: object, project: str, **__: object) -> None:
        raise ExternalBootDenied(
            "denied", details={"reason": "test_denial"}, next_actions=[], project=project
        )

    monkeypatch.setattr(breakglass, "check_external_boot_admission", _deny)

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            system_id = await _seed_teardown_system(pool, alloc_id, SystemState.READY)
            response, audited = await _force_teardown(pool, system_id, None)
            async with pool.connection() as conn:
                row = await (
                    await conn.execute(
                        "SELECT count(*) FROM jobs WHERE dedup_key = %s", (f"{system_id}:teardown",)
                    )
                ).fetchone()

        assert response.error_category == ErrorCategory.CONFLICT, response.model_dump()
        assert response.data["reason"] == "test_denial"
        assert row is not None and row[0] == 0
        assert audited == 1

    asyncio.run(_run())


def test_keyed_teardown_retry_replaces_the_refused_ordinary_job(migrated_url: str) -> None:
    """#2966: the key recorded for the ordinary job must not roll back the replacement."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            system_id = await _seed_teardown_system(pool, alloc_id, SystemState.READY)
            first = await teardown_system(
                pool, ctx(Role.ADMIN), system_id, idempotency_key="teardown-refused-ordinary"
            )
            run_id = await _seed_run(pool, system_id, RunState.SUCCEEDED)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE jobs SET state = 'failed' WHERE id = %s", (first.object_id,)
                )
                seeded = await seed_activation(
                    conn,
                    state=ExternalBootActivationState.RECOVERED,
                    cleanup_complete=True,
                    ready_reservation=True,
                    system_id=UUID(system_id),
                    run_id=UUID(run_id),
                )
                await _seed_retired_teardown_authority(conn, seeded)
            retry = await teardown_system(
                pool,
                ctx(Role.ADMIN),
                system_id,
                idempotency_key="teardown-refused-ordinary",
                resolver=provider_resolver(external_boot=ExternalBootOperations()),
            )
            async with pool.connection() as conn:
                after = await (await conn.execute(_JOB_COLUMNS, (first.object_id,))).fetchone()

        assert retry.status == "queued", retry.model_dump()
        assert retry.object_id == first.object_id
        assert after is not None and after[0] == "queued"
        assert after[2]["external_boot_authority_v1"]["activation_id"] == str(seeded.activation.id)

    asyncio.run(_run())


def test_teardown_activation_fence_preempts_keyed_ordinary_replay(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            system_id = await _seed_teardown_system(pool, alloc_id, SystemState.READY)
            first = await teardown_system(
                pool, ctx(Role.ADMIN), system_id, idempotency_key="teardown-before-activation"
            )
            run_id = await _seed_run(pool, system_id, RunState.SUCCEEDED)
            async with pool.connection() as conn:
                seeded = await seed_activation(
                    conn,
                    state=ExternalBootActivationState.ACTIVE,
                    ready_reservation=True,
                    system_id=UUID(system_id),
                    run_id=UUID(run_id),
                )
                await _seed_retired_teardown_authority(conn, seeded)
            replay = await teardown_system(
                pool,
                ctx(Role.ADMIN),
                system_id,
                idempotency_key="teardown-before-activation",
                resolver=provider_resolver(external_boot=ExternalBootOperations()),
            )

        assert first.status == "queued"
        assert replay.status == "error"
        assert replay.error_category == "conflict"
        assert replay.data["reason"] == "ordinary_teardown_fenced_by_external_boot"

    asyncio.run(_run())


def test_teardown_reports_unavailable_external_boot_failure_escape(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            system_id = await _seed_teardown_system(pool, alloc_id, SystemState.READY)
            run_id = await _seed_run(pool, system_id, RunState.SUCCEEDED)
            async with pool.connection() as conn:
                await seed_activation(
                    conn,
                    state=ExternalBootActivationState.RECOVERY_FAILED,
                    ready_reservation=True,
                    system_id=UUID(system_id),
                    run_id=UUID(run_id),
                )
            response = await _teardown(pool, ctx(Role.ADMIN), system_id)
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM jobs WHERE kind = 'teardown'")
                jobs = await cur.fetchone()

        assert response.status == "error"
        assert response.error_category == "configuration_error"
        assert response.data["reason"] == "external_boot_teardown_authority_unresolved"
        assert response.suggested_next_actions == ["systems.get"]
        assert jobs is not None and jobs["n"] == 0

    asyncio.run(_run())


def test_teardown_tool_already_torn_down_no_job(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_teardown_system(pool, alloc_id, SystemState.TORN_DOWN)
            resp = await _teardown(pool, ctx(Role.ADMIN), sys_id)
            assert resp.status == "torn_down"
            # The idempotent replay steers to release the freed Allocation, not just re-read
            # the System (#1385): allocations.release precedes systems.get.
            assert resp.suggested_next_actions == ["allocations.release", "systems.get"]
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM jobs")
                row = await cur.fetchone()
        assert row is not None and row["n"] == 0

    asyncio.run(_run())


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
def test_teardown_below_admin_denied_with_missing_checks(migrated_url: str, role: Role) -> None:
    # teardown is admin-only (ADR-0129): both viewer AND operator are refused, and the
    # denial envelope names the failed check while the audit row keeps the same shape.
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_teardown_system(pool, alloc_id, SystemState.READY)
            resp = await _teardown(pool, ctx(role), sys_id)
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM jobs WHERE kind = 'teardown'")
                row = await cur.fetchone()
                await cur.execute(
                    "SELECT args_digest FROM audit_log WHERE transition = 'teardown:denied'"
                )
                audit_row = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == "authorization_denied"
        assert resp.data["missing_checks"] == ["admin_role"]
        assert row is not None and row["n"] == 0
        assert audit_row is not None
        assert audit_row["args_digest"] == args_digest(
            {"system_id": sys_id, "missing": ["admin_role"]}
        )

    asyncio.run(_run())


def test_teardown_admin_succeeds_without_profile_opt_in(migrated_url: str) -> None:
    # ADR-0129: teardown no longer reads the profile, so a profile that does not opt
    # teardown in does not block an admin tearing down their own System.
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_teardown_system(
                pool, alloc_id, SystemState.READY, profile=provisioning_profile()
            )
            resp = await _teardown(pool, ctx(Role.ADMIN), sys_id)
        assert resp.data["system_id"] == sys_id
        assert resp.status != "error"

    asyncio.run(_run())


def test_teardown_handler_destroys_and_sets_torn_down(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE systems SET domain_name = %s WHERE id = %s", (f"kdive-{sys_id}", sys_id)
                )
            job = await _claimed_teardown(pool, sys_id)
            prov = FakeProvisioning()
            async with pool.connection() as conn:
                await run_claimed(
                    systems_handlers.teardown_handler,
                    conn,
                    job,
                    resolver=provider_resolver(provisioner=prov),
                    artifact_store=INERT_OBJECT_STORE,
                )
            assert prov.torn_down == [f"kdive-{sys_id}"]
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                row = await cur.fetchone()
        assert row is not None and row["state"] == "torn_down"

    asyncio.run(_run())


def test_queued_ordinary_teardown_refuses_activation_created_before_claim(
    migrated_url: str,
) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            system_id = await seed_system(pool, alloc_id, SystemState.READY)
            job = await _enqueue_teardown(pool, system_id)
            run_id = await _seed_run(pool, system_id, RunState.SUCCEEDED)
            async with pool.connection() as conn:
                seeded = await seed_activation(
                    conn,
                    state=ExternalBootActivationState.PREPARING,
                    system_id=UUID(system_id),
                    run_id=UUID(run_id),
                )
                await conn.execute(
                    "INSERT INTO external_boot_reservations "
                    "(activation_id, store_identity, owner_key, reserved_bytes, state) "
                    "VALUES (%s, 'stores/main', %s, 4096, 'pending')",
                    (seeded.activation.id, f"owners/{seeded.activation.id}"),
                )
            job = await _claim(pool, job)
            provisioner = FakeProvisioning()
            async with pool.connection() as conn:
                with pytest.raises(
                    CategorizedError, match="ordinary teardown is fenced by external-boot"
                ) as raised:
                    await run_claimed(
                        systems_handlers.teardown_handler,
                        conn,
                        job,
                        resolver=provider_resolver(provisioner=provisioner),
                        artifact_store=INERT_OBJECT_STORE,
                    )
            async with pool.connection() as conn:
                system = await SYSTEMS.get(conn, UUID(system_id))

        assert raised.value.category is ErrorCategory.CONFLICT
        assert raised.value.details["reason"] == "external_boot_teardown_not_supported"
        assert system is not None and system.state is SystemState.READY
        assert provisioner.torn_down == []

    asyncio.run(_run())


@pytest.mark.parametrize(
    "state", [ExternalBootActivationState.RECOVERED, ExternalBootActivationState.ABANDONED]
)
def test_ordinary_teardown_refuses_completed_external_boot_history(
    migrated_url: str, state: ExternalBootActivationState
) -> None:
    """#2966: a clean release leaves the domain with the authority, so no ordinary teardown runs."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            system_id = await seed_system(pool, alloc_id, SystemState.READY)
            job = await _claimed_teardown(pool, system_id)
            run_id = await _seed_run(pool, system_id, RunState.SUCCEEDED)
            async with pool.connection() as conn:
                await seed_activation(
                    conn,
                    state=state,
                    cleanup_complete=True,
                    system_id=UUID(system_id),
                    run_id=UUID(run_id),
                )
            provisioner = FakeProvisioning()
            async with pool.connection() as conn:
                with pytest.raises(
                    CategorizedError, match="ordinary teardown is fenced by external-boot"
                ) as raised:
                    await run_claimed(
                        systems_handlers.teardown_handler,
                        conn,
                        job,
                        resolver=provider_resolver(provisioner=provisioner),
                        artifact_store=INERT_OBJECT_STORE,
                    )
            async with pool.connection() as conn:
                system = await SYSTEMS.get(conn, UUID(system_id))

        assert raised.value.category is ErrorCategory.CONFLICT
        assert raised.value.terminal
        assert raised.value.details["reason"] == "external_boot_teardown_not_supported"
        assert raised.value.details["activation_state"] == state.value
        assert system is not None and system.state is SystemState.READY
        assert provisioner.torn_down == []

    asyncio.run(_run())


async def _open_teardown_obligation(
    pool: AsyncConnectionPool, system_id: str
) -> tuple[RemoteModuleAttemptObligationRepository, ModuleAttempt]:
    run_id = await _seed_run(pool, system_id, RunState.CREATED)
    attempt = ModuleAttempt(UUID(system_id), UUID(run_id), "a" * 32)
    repository = RemoteModuleAttemptObligationRepository()
    async with pool.connection() as conn:
        assert await repository.open_mutation_obligation(conn, attempt) is True
    return repository, attempt


def test_teardown_discharges_system_module_mutation_obligations(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            system_id = await seed_system(pool, alloc_id, SystemState.READY)
            repository, attempt = await _open_teardown_obligation(pool, system_id)
            job = await _claimed_teardown(pool, system_id)
            async with pool.connection() as conn:
                await run_claimed(
                    systems_handlers.teardown_handler,
                    conn,
                    job,
                    resolver=provider_resolver(provisioner=FakeProvisioning()),
                    artifact_store=INERT_OBJECT_STORE,
                )
            async with pool.connection() as conn:
                assert await repository.mutation_obligation_is_open(conn, attempt) is False

    asyncio.run(_run())


def test_teardown_provider_failure_leaves_mutation_obligation_open(migrated_url: str) -> None:
    class FailingProvisioning(FakeProvisioning):
        def teardown(self, domain_name: str) -> None:
            super().teardown(domain_name)
            raise CategorizedError("teardown failed", category=ErrorCategory.INFRASTRUCTURE_FAILURE)

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            system_id = await seed_system(pool, alloc_id, SystemState.READY)
            repository, attempt = await _open_teardown_obligation(pool, system_id)
            job = await _claimed_teardown(pool, system_id)
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError, match="teardown failed"):
                    await run_claimed(
                        systems_handlers.teardown_handler,
                        conn,
                        job,
                        resolver=provider_resolver(provisioner=FailingProvisioning()),
                        artifact_store=INERT_OBJECT_STORE,
                    )
            async with pool.connection() as conn:
                system = await SYSTEMS.get(conn, UUID(system_id))
                assert system is not None and system.state is SystemState.TEARING_DOWN
                assert await repository.mutation_obligation_is_open(conn, attempt) is True

    asyncio.run(_run())


def test_teardown_discharge_rollback_keeps_mutation_obligation_open(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = RemoteModuleAttemptObligationRepository.worker_discharge_system_mutation_obligations

    async def fail_after_discharge(
        self: RemoteModuleAttemptObligationRepository, conn: object, system_id: object
    ) -> int:
        count = await original(self, cast(Any, conn), cast(UUID, system_id))
        raise RuntimeError(f"rollback after {count}")

    monkeypatch.setattr(
        RemoteModuleAttemptObligationRepository,
        "worker_discharge_system_mutation_obligations",
        fail_after_discharge,
    )

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            system_id = await seed_system(pool, alloc_id, SystemState.READY)
            repository, attempt = await _open_teardown_obligation(pool, system_id)
            job = await _claimed_teardown(pool, system_id)
            async with pool.connection() as conn:
                with pytest.raises(RuntimeError, match="rollback after 1"):
                    await run_claimed(
                        systems_handlers.teardown_handler,
                        conn,
                        job,
                        resolver=provider_resolver(provisioner=FakeProvisioning()),
                        artifact_store=INERT_OBJECT_STORE,
                    )
            async with pool.connection() as conn:
                system = await SYSTEMS.get(conn, UUID(system_id))
                assert system is not None and system.state is SystemState.TEARING_DOWN
                assert await repository.mutation_obligation_is_open(conn, attempt) is True

    asyncio.run(_run())


def test_teardown_cancellation_keeps_mutation_obligation_open(migrated_url: str) -> None:
    class BlockingProvisioning(FakeProvisioning):
        def __init__(self) -> None:
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()
            self.finished = threading.Event()
            self.worker_entered = threading.Event()
            self.worker_done = threading.Event()

        def teardown(self, domain_name: str) -> None:
            self.worker_entered.set()
            try:
                self.torn_down.append(domain_name)
                self.started.set()
                assert self.release.wait(timeout=2), "test did not release provider teardown"
                self.finished.set()
            finally:
                self.worker_done.set()

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            system_id = await seed_system(pool, alloc_id, SystemState.READY)
            repository, attempt = await _open_teardown_obligation(pool, system_id)
            job = await _claimed_teardown(pool, system_id)
            provisioner = BlockingProvisioning()

            async def invoke() -> None:
                async with pool.connection() as conn:
                    await run_claimed(
                        systems_handlers.teardown_handler,
                        conn,
                        job,
                        resolver=provider_resolver(provisioner=provisioner),
                        artifact_store=INERT_OBJECT_STORE,
                    )

            task = asyncio.create_task(invoke())
            try:
                try:
                    started = await asyncio.wait_for(
                        asyncio.to_thread(provisioner.started.wait, 2), timeout=2
                    )
                except TimeoutError:
                    pytest.fail("provider teardown did not start within two seconds")
                assert started, "provider teardown did not start within two seconds"
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                provisioner.release.set()
                try:
                    finished = await asyncio.wait_for(
                        asyncio.to_thread(provisioner.finished.wait, 2), timeout=2
                    )
                except TimeoutError:
                    pytest.fail("provider teardown did not finish within two seconds")
                assert finished, "provider teardown did not finish within two seconds"
            finally:
                provisioner.release.set()
                await asyncio.gather(task, return_exceptions=True)
                if provisioner.worker_entered.is_set():
                    assert await asyncio.to_thread(provisioner.worker_done.wait, 2), (
                        "provider teardown worker did not complete"
                    )

            async with pool.connection() as conn:
                system = await SYSTEMS.get(conn, UUID(system_id))
                assert system is not None and system.state is SystemState.TEARING_DOWN
                assert await repository.mutation_obligation_is_open(conn, attempt) is True

    asyncio.run(_run())


def test_teardown_handler_provisioning_system_one_transition(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.PROVISIONING)
            job = await _claimed_teardown(pool, sys_id)
            prov = FakeProvisioning()
            async with pool.connection() as conn:
                await run_claimed(
                    systems_handlers.teardown_handler,
                    conn,
                    job,
                    resolver=provider_resolver(provisioner=prov),
                    artifact_store=INERT_OBJECT_STORE,
                )
            assert prov.torn_down == [f"kdive-{sys_id}"]  # NULL domain_name -> deterministic name
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                row = await cur.fetchone()
        assert row is not None and row["state"] == "torn_down"  # provisioning->torn_down (one edge)

    asyncio.run(_run())


def test_teardown_handler_already_torn_down_reattempts_destroy_no_transition(
    migrated_url: str,
) -> None:
    # A re-run on an already-torn_down System makes no state change but STILL attempts the
    # idempotent destroy — so a teardown that failed after committing ->torn_down self-heals
    # on retry rather than leaking the domain.
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.TORN_DOWN)
            job = await _claimed_teardown(pool, sys_id)
            prov = FakeProvisioning()
            async with pool.connection() as conn:
                await run_claimed(
                    systems_handlers.teardown_handler,
                    conn,
                    job,
                    resolver=provider_resolver(provisioner=prov),
                    artifact_store=INERT_OBJECT_STORE,
                )
            assert prov.torn_down == [f"kdive-{sys_id}"]  # idempotent destroy re-attempted
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM audit_log WHERE object_id = %s "
                    "AND transition LIKE '%%->torn_down'",
                    (sys_id,),
                )
                row = await cur.fetchone()
        assert row is not None and row["n"] == 0  # no transition audited (already torn_down)

    asyncio.run(_run())


# --- systems.reprovision tool + handler ----------------------------------------------------


def _active_allocation_profile() -> dict[str, Any]:
    """A profile for reprovision; no destructive_ops opt-in needed (ADR-0326)."""
    return provisioning_profile()


async def _scoped_active_allocation(pool: AsyncConnectionPool) -> str:
    """A granted->active allocation; reprovision is granted by the contributor role alone."""
    alloc_id = await granted_allocation(pool)
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE allocations SET state = 'active' WHERE id = %s",
            (alloc_id,),
        )
    return alloc_id


async def _seed_ready_system(pool: AsyncConnectionPool, alloc_id: str) -> str:
    sys_id = await seed_system(pool, alloc_id, SystemState.READY)
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE systems SET provisioning_profile = %s, domain_name = %s WHERE id = %s",
            (Jsonb(_active_allocation_profile()), f"kdive-{sys_id}", sys_id),
        )
    return sys_id


async def _seed_run(
    pool: AsyncConnectionPool,
    sys_id: str,
    state: RunState,
    *,
    investigation_id: UUID | None = None,
) -> str:
    async with pool.connection() as conn:
        if investigation_id is None:
            inv = await INVESTIGATIONS.insert(
                conn,
                Investigation(
                    id=uuid4(),
                    created_at=TEST_DT,
                    updated_at=TEST_DT,
                    principal="user-1",
                    project="proj",
                    title="t",
                    state=InvestigationState.ACTIVE,
                ),
            )
            investigation_id = inv.id
        run = await RUNS.insert(
            conn,
            Run(
                id=uuid4(),
                created_at=TEST_DT,
                updated_at=TEST_DT,
                principal="user-1",
                project="proj",
                investigation_id=investigation_id,
                system_id=UUID(sys_id),
                target_kind=ResourceKind.LOCAL_LIBVIRT,
                state=state,
                build_profile={},
            ),
        )
    return str(run.id)


async def _reprovision(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    system_id: str,
    profile: dict[str, Any],
    *,
    idempotency_key: str | None = None,
):
    return await SYSTEM_ADMIN_HANDLERS.reprovision_system(
        pool,
        ctx,
        system_id=system_id,
        profile=profile,
        idempotency_key=idempotency_key,
    )


def test_reprovision_transitions_ready_to_reprovisioning_and_enqueues_job(
    migrated_url: str,
) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            new_profile = _active_allocation_profile()
            new_profile["vcpu"] = 8
            resp = await _reprovision(pool, ctx(), sys_id, new_profile)
            assert resp.status == "queued"
            assert resp.data["system_id"] == sys_id
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT state, provisioning_profile FROM systems WHERE id = %s", (sys_id,)
                )
                sys_row = await cur.fetchone()
                await cur.execute("SELECT count(*) AS n FROM systems")
                sys_n = await cur.fetchone()
                await cur.execute("SELECT count(*) AS n FROM allocations")
                alloc_n = await cur.fetchone()
                await cur.execute(
                    "SELECT kind FROM jobs WHERE payload->>'system_id' = %s", (sys_id,)
                )
                job_row = await cur.fetchone()
        assert sys_row is not None and sys_row["state"] == "reprovisioning"
        assert sys_row["provisioning_profile"]["vcpu"] == 8  # new profile applied to the row
        assert sys_n is not None and sys_n["n"] == 1  # no new System row
        assert alloc_n is not None and alloc_n["n"] == 1  # no new Allocation row
        assert job_row is not None and job_row["kind"] == "reprovision"

    asyncio.run(_run())


def test_reprovision_kind_mismatched_profile_leaves_system_ready(migrated_url: str) -> None:
    # #1899, ADR-0549: the same cross-check guards the reprovision lane, and it runs before the
    # ready->reprovisioning transition, so a mismatched profile never re-stages a working System.
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            resp = await _reprovision(pool, ctx(), sys_id, _kind_mismatched_profile())
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT state, provisioning_profile FROM systems WHERE id = %s", (sys_id,)
                )
                sys_row = await cur.fetchone()
                await cur.execute("SELECT count(*) AS n FROM jobs")
                job_n = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.detail is not None
        assert "fault-inject" in resp.detail and "local-libvirt" in resp.detail
        assert sys_row is not None and sys_row["state"] == "ready"  # not transitioned
        assert "local-libvirt" in sys_row["provisioning_profile"]["provider"]  # profile untouched
        assert job_n is not None and job_n["n"] == 0

    asyncio.run(_run())


def test_reprovision_rejected_when_bound_investigation_closed(migrated_url: str) -> None:
    # A reprovision must not re-materialize a base under a closed investigation (ADR-0441 §7): a
    # System bound to a terminal investigation is rejected, not moved ready->reprovisioning. This
    # closes the force-close-then-reprovision race from the reprovision side.
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            async with pool.connection() as conn:
                inv = await INVESTIGATIONS.insert(
                    conn,
                    Investigation(
                        id=uuid4(),
                        created_at=TEST_DT,
                        updated_at=TEST_DT,
                        principal="user-1",
                        project="proj",
                        title="t",
                        state=InvestigationState.CLOSED,
                    ),
                )
                await conn.execute(
                    "UPDATE systems SET investigation_id = %s WHERE id = %s", (inv.id, sys_id)
                )
            new_profile = _active_allocation_profile()
            new_profile["vcpu"] = 8
            resp = await _reprovision(pool, ctx(), sys_id, new_profile)
            assert resp.status == "error"
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                row = await cur.fetchone()
        assert row is not None and row["state"] == "ready"  # unchanged: not reprovisioning

    asyncio.run(_run())


def test_reprovision_with_unselectable_cpu_pin_is_config_error(migrated_url: str) -> None:
    # A reprovision carrying a cpu.model the bound host does not advertise in selectable_cpus is
    # rejected pre-mutation (ADR-0369), leaving the System READY — never a reprovisioning->failed
    # that destroys a working System with a late libvirt-define error.
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            new_profile = _active_allocation_profile()
            new_profile["provider"]["local-libvirt"]["cpu"] = {"model": "qemu64"}
            resp = await _reprovision(pool, ctx(), sys_id, new_profile)
            assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                row = await cur.fetchone()
                await cur.execute("SELECT count(*) AS n FROM jobs WHERE kind = 'reprovision'")
                jobs = await cur.fetchone()
        assert row is not None and row["state"] == "ready"  # unchanged, no mutation
        assert jobs is not None and jobs["n"] == 0  # no reprovision job enqueued

    asyncio.run(_run())


def test_reprovision_clears_local_resolved_cpu(migrated_url: str) -> None:
    # A local reprovision NULLs the prior resolved_cpu (the rebuilt domain has not booted, so the
    # live-verified value is unknown until Phase C re-reads it) — systems.get must not report a
    # stale CPU as live-verified during the rebuild (ADR-0369).
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE systems SET resolved_cpu = %s WHERE id = %s",
                    (Jsonb({"model": "SapphireRapids", "arch": "x86_64"}), UUID(sys_id)),
                )
            resp = await _reprovision(pool, ctx(), sys_id, _active_allocation_profile())
            assert resp.status == "queued"
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT resolved_cpu FROM systems WHERE id = %s", (sys_id,))
                row = await cur.fetchone()
        assert row is not None and row["resolved_cpu"] is None

    asyncio.run(_run())


def test_reprovision_same_profile_dedups(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            p = _active_allocation_profile()
            first = await _reprovision(pool, ctx(), sys_id, p)
            second = await _reprovision(pool, ctx(), sys_id, p)
            assert first.object_id == second.object_id  # same job (dedup on digest)
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM jobs WHERE kind = 'reprovision'")
                n = await cur.fetchone()
        assert n is not None and n["n"] == 1  # one reprovision job

    asyncio.run(_run())


def test_reprovision_different_profile_is_new_job(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            first = await _reprovision(pool, ctx(), sys_id, _active_allocation_profile())
            # Drive back to ready so a second reprovision is admissible.
            async with pool.connection() as conn:
                await conn.execute("UPDATE systems SET state = 'ready' WHERE id = %s", (sys_id,))
            other = _active_allocation_profile()
            other["memory_mb"] = 8192
            second = await _reprovision(pool, ctx(), sys_id, other)
            assert first.object_id != second.object_id  # distinct job (distinct digest)
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM jobs WHERE kind = 'reprovision'")
                n = await cur.fetchone()
        assert n is not None and n["n"] == 2

    asyncio.run(_run())


async def _settle_reprovision_job(
    pool: AsyncConnectionPool,
    job_id: str,
    state: str,
    *,
    error_category: str | None = None,
    attempt: int = 1,
    ago: timedelta | None = None,
) -> None:
    """Leave the System `ready` behind its reprovision job in ``state``, as a worker would."""
    if state == "running":
        await _run_final_attempt(pool, job_id, lease="5 minutes")
    async with pool.connection() as conn:
        if state != "running":
            await conn.execute(
                "UPDATE jobs SET state = %s, error_category = %s, attempt = %s WHERE id = %s",
                (state, error_category, attempt, job_id),
            )
        await conn.execute(
            "UPDATE systems SET state = 'ready' WHERE id = "
            "(SELECT (payload->>'system_id')::uuid FROM jobs WHERE id = %s)",
            (job_id,),
        )
        if ago is not None:
            await conn.execute("ALTER TABLE jobs DISABLE TRIGGER jobs_set_updated_at")
            try:
                await conn.execute(
                    "UPDATE jobs SET updated_at = now() - %s WHERE id = %s", (ago, job_id)
                )
            finally:
                await conn.execute("ALTER TABLE jobs ENABLE TRIGGER jobs_set_updated_at")


async def _job_row(pool: AsyncConnectionPool, job_id: str) -> dict[str, Any]:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT * FROM jobs WHERE id = %s", (job_id,))
        row = await cur.fetchone()
    assert row is not None
    return row


def test_reprovision_back_to_applied_profile_runs_fresh_attempt(migrated_url: str) -> None:
    """#3008: A -> B -> A recycles A's settled job, so the third handler runs."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            profile_a = _active_allocation_profile()
            profile_b = {**profile_a, "memory_mb": 8192}
            prov = FakeProvisioning()
            resolver = provider_resolver(provisioner=prov)
            job_ids: list[str] = []
            for profile in (profile_a, profile_b, profile_a):
                resp = await _reprovision(pool, ctx(), sys_id, profile)
                assert resp.status == "queued"
                row = await _job_row(pool, resp.object_id)
                assert row["state"] == "queued" and row["attempt"] == 0  # a fresh attempt
                async with pool.connection() as conn:
                    await systems_handlers.reprovision_handler(
                        conn, Job.model_validate(row), resolver=resolver
                    )
                await _settle_reprovision_job(pool, resp.object_id, "succeeded")
                job_ids.append(resp.object_id)
            state = await _system_state(pool, sys_id)
        assert prov.reprovisioned == [UUID(sys_id)] * 3  # the third handler ran
        assert job_ids[2] == job_ids[0]  # A's dedup row, recycled
        assert state == "ready"

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("job_state", "error_category", "attempt", "ago"),
    [
        ("succeeded", None, 1, None),
        ("failed", None, 1, None),  # the only handler returned before this write
        ("canceled", None, 1, timedelta(minutes=16)),
        ("failed", "lease_expired", 1, timedelta(minutes=16)),
        ("failed", None, 2, timedelta(minutes=16)),
        ("succeeded", None, 2, timedelta(minutes=16)),
    ],
)
def test_reprovision_recycles_settled_same_profile_job(
    migrated_url: str,
    job_state: str,
    error_category: str | None,
    attempt: int,
    ago: timedelta | None,
) -> None:
    """#3008: a same-profile row with no handler left behind it is reset to a fresh attempt."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            profile = _active_allocation_profile()
            first = await _reprovision(pool, ctx(), sys_id, profile)
            await _settle_reprovision_job(
                pool,
                first.object_id,
                job_state,
                error_category=error_category,
                attempt=attempt,
                ago=ago,
            )
            again = await _reprovision(pool, ctx(), sys_id, profile)
            row = await _job_row(pool, first.object_id)
            state = await _system_state(pool, sys_id)
        assert again.status == "queued"
        assert again.object_id == first.object_id
        assert row["state"] == "queued" and row["attempt"] == 0 and row["error_category"] is None
        assert state == "reprovisioning"

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("job_state", "error_category", "attempt"),
    [
        ("queued", None, 0),
        ("running", None, 3),
        ("canceled", None, 1),  # `jobs.cancel` leaves the handler running
        ("failed", "lease_expired", 1),  # written over a lapsed attempt
        ("failed", None, 2),  # a reclaimed attempt; the lapsed one may still run
        ("succeeded", None, 2),
    ],
)
def test_reprovision_refuses_while_same_profile_handler_may_run(
    migrated_url: str, job_state: str, error_category: str | None, attempt: int
) -> None:
    """#3008: a recycle resets the attempt counter, so a row that may hide a handler blocks."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            profile = _active_allocation_profile()
            first = await _reprovision(pool, ctx(), sys_id, profile)
            await _settle_reprovision_job(
                pool, first.object_id, job_state, error_category=error_category, attempt=attempt
            )
            before = await _job_row(pool, first.object_id)
            resp = await _reprovision(pool, ctx(), sys_id, profile)
            after = await _job_row(pool, first.object_id)
            state = await _system_state(pool, sys_id)
        assert resp.status == "error"
        assert resp.error_category == "conflict"
        assert resp.data == {"reason": "reprovision_job_settling", "job_id": first.object_id}
        assert resp.suggested_next_actions == ["systems.get"]
        assert state == "ready"
        assert after == before  # the job row is untouched

    asyncio.run(_run())


def test_reprovision_invalid_idempotency_key_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            resp = await _reprovision(
                pool, ctx(), sys_id, _active_allocation_profile(), idempotency_key=""
            )
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                sys_row = await cur.fetchone()
                await cur.execute("SELECT count(*) AS n FROM jobs WHERE kind = 'reprovision'")
                jobs = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value
        assert resp.object_id == "idempotency_key"
        assert resp.data["reason"] == "idempotency_key_invalid"
        assert sys_row is not None and sys_row["state"] == "ready"  # unchanged, no mutation
        assert jobs is not None and jobs["n"] == 0  # no reprovision job enqueued

    asyncio.run(_run())


def test_reprovision_keyed_retry_replays_stored_envelope(migrated_url: str) -> None:
    """A keyed retry replays the first envelope (admin.py:91-97) rather than re-checking state."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            p = _active_allocation_profile()
            first = await _reprovision(pool, ctx(), sys_id, p, idempotency_key="k1")
            second = await _reprovision(pool, ctx(), sys_id, p, idempotency_key="k1")
            assert first.model_dump() == second.model_dump()  # replay, not a fresh evaluation
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM jobs WHERE kind = 'reprovision'")
                job_n = await cur.fetchone()
                await cur.execute(
                    "SELECT count(*) AS n FROM idempotency_keys WHERE kind LIKE %s",
                    (f"systems.reprovision:{sys_id}:%",),
                )
                key_n = await cur.fetchone()
        assert job_n is not None and job_n["n"] == 1  # replayed, not re-enqueued
        assert key_n is not None and key_n["n"] == 1

    asyncio.run(_run())


def test_reprovision_under_live_run_is_stale_handle(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            await _seed_run(pool, sys_id, RunState.RUNNING)
            resp = await _reprovision(pool, ctx(), sys_id, _active_allocation_profile())
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                sys_row = await cur.fetchone()
                await cur.execute("SELECT count(*) AS n FROM jobs")
                job_n = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == "stale_handle"
        assert sys_row is not None and sys_row["state"] == "ready"  # no transition
        assert job_n is not None and job_n["n"] == 0  # no job enqueued

    asyncio.run(_run())


def test_reprovision_with_terminal_run_is_admissible(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            await _seed_run(pool, sys_id, RunState.SUCCEEDED)  # terminal -> does not block
            resp = await _reprovision(pool, ctx(), sys_id, _active_allocation_profile())
        assert resp.status == "queued"

    asyncio.run(_run())


def test_reprovision_rejects_current_teardown_authority_before_mutation(
    migrated_url: str,
) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            run_id = await _seed_run(pool, sys_id, RunState.SUCCEEDED)
            async with pool.connection() as conn:
                seeded = await seed_activation(
                    conn,
                    state=ExternalBootActivationState.RECOVERED,
                    cleanup_complete=True,
                    ready_reservation=False,
                    system_id=UUID(sys_id),
                    run_id=UUID(run_id),
                )
                await _seed_retired_teardown_authority(
                    conn, seeded, purpose="teardown", current=True
                )
            response = await _reprovision(pool, ctx(), sys_id, _active_allocation_profile())
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute("SELECT state FROM systems WHERE id=%s", (sys_id,))
                system = await cursor.fetchone()
                await cursor.execute("SELECT count(*) AS count FROM jobs WHERE kind='reprovision'")
                jobs = await cursor.fetchone()

        assert response.status == "error"
        assert response.error_category == "conflict"
        assert response.data["reason"] == "external_boot_teardown_in_progress"
        assert system is not None and system["state"] == "ready"
        assert jobs is not None and jobs["count"] == 0

    asyncio.run(_run())


async def _seed_teardown_in_state(pool: AsyncConnectionPool, sys_id: str, state: str) -> None:
    job = await _enqueue_teardown(pool, sys_id)
    if state == "running":
        await _run_final_attempt(pool, str(job.id), lease="5 minutes")
    elif state != "queued":
        async with pool.connection() as conn:
            await conn.execute("UPDATE jobs SET state = %s WHERE id = %s", (state, job.id))


@pytest.mark.parametrize("teardown_state", ["queued", "running"])
def test_reprovision_refuses_under_live_teardown_job(
    migrated_url: str, teardown_state: str
) -> None:
    """#2979: a live `{uid}:teardown` leaves the System `ready`, so admission must read it."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            await _seed_teardown_in_state(pool, sys_id, teardown_state)
            resp = await _reprovision(pool, ctx(), sys_id, _active_allocation_profile())
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM jobs WHERE kind = 'reprovision'")
                jobs = await cur.fetchone()
            state = await _system_state(pool, sys_id)
            teardown = await _teardown_job_row(pool, sys_id)
        assert resp.status == "error"
        assert resp.error_category == "conflict"
        assert resp.data["reason"] == "teardown_in_progress"
        assert resp.retryable is False  # CONFLICT (ADR-0118): wait on the teardown, not a retry
        assert resp.suggested_next_actions == ["systems.get"]
        assert state == "ready"
        assert jobs is not None and jobs["n"] == 0
        assert teardown is not None and teardown[1] == teardown_state  # teardown untouched

    asyncio.run(_run())


@pytest.mark.parametrize("teardown_state", ["failed", "succeeded", "canceled"])
def test_reprovision_admitted_after_settled_teardown_job(
    migrated_url: str, teardown_state: str
) -> None:
    """#2979: only a live teardown blocks; the handler re-checks state for a settled one."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            await _seed_teardown_in_state(pool, sys_id, teardown_state)
            resp = await _reprovision(pool, ctx(), sys_id, _active_allocation_profile())
            state = await _system_state(pool, sys_id)
        assert resp.status == "queued"
        assert state == "reprovisioning"

    asyncio.run(_run())


def test_reprovision_non_ready_system_under_teardown_keeps_config_error(
    migrated_url: str,
) -> None:
    """#2979: a System the teardown already moved still reports its `current_status`."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.TEARING_DOWN)
            await _seed_teardown_in_state(pool, sys_id, "running")
            resp = await _reprovision(pool, ctx(), sys_id, _active_allocation_profile())
        assert resp.error_category == "configuration_error"
        assert resp.data["current_status"] == "tearing_down"

    asyncio.run(_run())


def test_reprovision_replay_survives_later_teardown_job(migrated_url: str) -> None:
    """#2979: a repeat call on a `reprovisioning` System stays a poll, not a conflict."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            profile = _active_allocation_profile()
            first = await _reprovision(pool, ctx(), sys_id, profile)
            await _enqueue_teardown(pool, sys_id)
            second = await _reprovision(pool, ctx(), sys_id, profile)
        assert first.status == "queued"
        assert second.status == "queued"
        assert second.object_id == first.object_id

    asyncio.run(_run())


def test_reprovision_non_ready_system_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.PROVISIONING)
            resp = await _reprovision(pool, ctx(), sys_id, _active_allocation_profile())
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.data["current_status"] == "provisioning"

    asyncio.run(_run())


def test_reprovision_contributor_may_invoke_without_opt_in(migrated_url: str) -> None:
    # ADR-0326: reprovision is contributor leaseholder control; a contributor may reprovision its
    # own READY System with no destructive_ops opt-in.
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            resp = await _reprovision(
                pool, ctx(Role.CONTRIBUTOR), sys_id, _active_allocation_profile()
            )
        assert resp.status == "queued"

    asyncio.run(_run())


def test_reprovision_viewer_denied(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            with pytest.raises(AuthorizationError):
                await _reprovision(pool, ctx(Role.VIEWER), sys_id, _active_allocation_profile())
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                sys_row = await cur.fetchone()
        assert sys_row is not None and sys_row["state"] == "ready"  # untouched

    asyncio.run(_run())


def test_reprovision_viewer_denied_before_provider_rootfs_validation(
    migrated_url: str, tmp_path: Path
) -> None:
    calls: list[ComponentRef] = []
    outside = tmp_path / "outside.qcow2"
    outside.write_bytes(b"rootfs")

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            profile = _local_rootfs_profile(outside)
            with pytest.raises(AuthorizationError):
                await _admin_handlers(_failing_rootfs_validator(calls)).reprovision_system(
                    pool,
                    ctx(Role.VIEWER),
                    system_id=sys_id,
                    profile=profile,
                )
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                sys_row = await cur.fetchone()
                await cur.execute("SELECT count(*) AS n FROM jobs")
                job_n = await cur.fetchone()
        assert sys_row is not None and sys_row["state"] == "ready"
        assert job_n is not None and job_n["n"] == 0

    asyncio.run(_run())
    assert calls == []  # role check fires before the provider rootfs validator


def test_reprovision_cross_project_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            resp = await _reprovision(
                pool, ctx(projects=("other",)), sys_id, _active_allocation_profile()
            )
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"

    asyncio.run(_run())


def test_reprovision_malformed_uuid_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            resp = await _reprovision(pool, ctx(), "not-a-uuid", _active_allocation_profile())
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"

    asyncio.run(_run())


def test_reprovision_bad_profile_is_config_error_no_job(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            bad = _active_allocation_profile()
            bad["provider"]["local-libvirt"]["domain_xml_params"]["bogus"] = "x"
            resp = await _reprovision(pool, ctx(), sys_id, bad)
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM jobs")
                job_n = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert job_n is not None and job_n["n"] == 0

    asyncio.run(_run())


def test_reprovision_rejects_unsupported_artifact_rootfs_before_mutating_ready_system(
    migrated_url: str,
) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            resp = await _reprovision(pool, ctx(), sys_id, _artifact_rootfs_profile())
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT state, provisioning_profile FROM systems WHERE id = %s", (sys_id,)
                )
                sys_row = await cur.fetchone()
                await cur.execute("SELECT count(*) AS n FROM jobs")
                job_n = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert sys_row is not None and sys_row["state"] == "ready"
        assert sys_row["provisioning_profile"]["provider"]["local-libvirt"]["rootfs"]["kind"] == (
            "local"
        )
        assert job_n is not None and job_n["n"] == 0

    asyncio.run(_run())


def test_reprovision_rejects_local_rootfs_outside_allowed_root_before_mutating_ready_system(
    migrated_url: str, tmp_path: Path
) -> None:
    outside = tmp_path / "outside.qcow2"
    outside.write_bytes(b"rootfs")
    allowed_root = tmp_path / "allowed"
    allowed_root.mkdir()

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            profile = _local_rootfs_profile(outside)
            resp = await _admin_handlers(_rootfs_validator(allowed_root)).reprovision_system(
                pool,
                ctx(),
                system_id=sys_id,
                profile=profile,
            )
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT state, provisioning_profile FROM systems WHERE id = %s", (sys_id,)
                )
                sys_row = await cur.fetchone()
                await cur.execute("SELECT count(*) AS n FROM jobs")
                job_n = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert sys_row is not None and sys_row["state"] == "ready"
        assert (
            sys_row["provisioning_profile"]["provider"]["local-libvirt"]["rootfs"]["path"]
            == "/var/lib/kdive/rootfs/fedora-40.qcow2"
        )
        assert job_n is not None and job_n["n"] == 0

    asyncio.run(_run())


async def _enqueue_reprovision(pool: AsyncConnectionPool, system_id: str) -> Job:
    async with pool.connection() as conn:
        return await queue.enqueue(
            conn,
            JobKind.REPROVISION,
            ReprovisionPayload(system_id=system_id, profile_digest="deadbeef"),
            {"principal": "user-1", "agent_session": "s", "project": "proj"},
            f"{system_id}:reprovision:deadbeef",
        )


def test_reprovision_handler_drives_reprovisioning_to_ready(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE systems SET state = 'reprovisioning' WHERE id = %s", (sys_id,)
                )
            job = await _enqueue_reprovision(pool, sys_id)
            prov = FakeProvisioning()
            async with pool.connection() as conn:
                result = await systems_handlers.reprovision_handler(
                    conn, job, resolver=provider_resolver(provisioner=prov)
                )
            assert result == sys_id
            assert prov.reprovisioned == [UUID(sys_id)]
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT state, target_fingerprint FROM systems WHERE id = %s", (sys_id,)
                )
                row = await cur.fetchone()
        assert row is not None and row["state"] == "ready"
        assert row["target_fingerprint"]  # the profile digest is recorded

    asyncio.run(_run())


def test_reprovision_handler_provider_failure_sets_failed(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE systems SET state = 'reprovisioning' WHERE id = %s", (sys_id,)
                )
            job = await _enqueue_reprovision(pool, sys_id)
            prov = FakeProvisioning(reprovision_error=True)
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError):
                    await systems_handlers.reprovision_handler(
                        conn, job, resolver=provider_resolver(provisioner=prov)
                    )
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                row = await cur.fetchone()
        assert row is not None and row["state"] == "failed"  # interrupted -> failed

    asyncio.run(_run())


def test_reprovision_handler_recording_failure_preserves_provider_error(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE systems SET state = 'reprovisioning' WHERE id = %s", (sys_id,)
                )
            job = await _enqueue_reprovision(pool, sys_id)
            prov = FakeProvisioning(reprovision_error=True)

            async def _fail_audit(*args: object, **kwargs: object) -> None:
                del args, kwargs
                raise RuntimeError("audit store unavailable")

            monkeypatch.setattr(systems_handlers, "audit_transition", _fail_audit)
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError) as caught:
                    await systems_handlers.reprovision_handler(
                        conn, job, resolver=provider_resolver(provisioner=prov)
                    )

        assert caught.value.category is ErrorCategory.PROVISIONING_FAILURE

    asyncio.run(_run())


def test_reprovision_handler_retry_on_ready_is_noop(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)  # already ready (finalized)
            job = await _enqueue_reprovision(pool, sys_id)
            prov = FakeProvisioning()
            async with pool.connection() as conn:
                await systems_handlers.reprovision_handler(
                    conn, job, resolver=provider_resolver(provisioner=prov)
                )
            assert prov.reprovisioned == []  # not re-applied to a finalized System

    asyncio.run(_run())


def test_reprovision_handler_superseded_midflight_tears_down_domain(
    migrated_url: str,
) -> None:
    class _RacingProvisioning(FakeProvisioning):
        """Drives the System torn_down before returning — a deterministic mid-flight race."""

        def __init__(self, url: str) -> None:
            super().__init__()
            self._url = url

        def reprovision(
            self,
            system_id: UUID,
            profile: Any,
            *,
            overlay_customizers: tuple[Any, ...] = (),
            bootstrap_pubkey: str | None = None,
            job_id: UUID | None = None,
        ) -> str:
            name = super().reprovision(system_id, profile, overlay_customizers=overlay_customizers)
            with psycopg.connect(self._url, autocommit=True) as c:
                c.execute("UPDATE systems SET state = 'torn_down' WHERE id = %s", (system_id,))
            return name

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await _scoped_active_allocation(pool)
            sys_id = await _seed_ready_system(pool, alloc_id)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE systems SET state = 'reprovisioning' WHERE id = %s", (sys_id,)
                )
            job = await _enqueue_reprovision(pool, sys_id)
            prov = _RacingProvisioning(migrated_url)
            async with pool.connection() as conn:
                result = await systems_handlers.reprovision_handler(
                    conn, job, resolver=provider_resolver(provisioner=prov)
                )
            assert result == sys_id
            assert prov.torn_down == [f"kdive-{sys_id}"]
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                row = await cur.fetchone()
        assert row is not None and row["state"] == "torn_down"

    asyncio.run(_run())


# --- registration --------------------------------------------------------------------------


def test_register_handlers_binds_provision_teardown_and_reprovision() -> None:
    registry = HandlerRegistry()
    systems_handlers.register_handlers(
        registry,
        resolver=provider_resolver(provisioner=FakeProvisioning()),
        secret_registry=SecretRegistry(),
        artifact_store=INERT_OBJECT_STORE,
        external_boot=ExternalBootOperations(),
    )
    assert registry.get(JobKind.PROVISION) is not None
    assert registry.get(JobKind.TEARDOWN) is not None
    assert registry.get(JobKind.REPROVISION) is not None


def test_reprovision_rejects_unbound_upload_rootfs(migrated_url: str) -> None:
    # A ready System with no investigation binding cannot reprovision to an upload rootfs: the
    # binding invariant fails fast with a configuration_error (ADR-0441 §2).
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            profile = upload_profile()
            resp = await SYSTEM_ADMIN_HANDLERS.reprovision_system(
                pool,
                ctx(),
                system_id=sys_id,
                profile=profile,
            )
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"

    asyncio.run(_run())


def test_provision_create_lane_rejects_unbound_upload(migrated_url: str) -> None:
    # An upload-rootfs provision with no investigation binding fails fast at admission (ADR-0441
    # §2): the base resolves by content checksum within an investigation, so a missing binding is
    # a configuration_error, never a late provision failure — and no System is inserted.
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            resp = await SYSTEM_PROVISION_HANDLERS.provision_system(
                pool, ctx(), allocation_id=alloc_id, profile=upload_profile()
            )
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM systems")
                sys_n = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert "investigation_id" in (resp.detail or "")
        assert sys_n is not None and sys_n["n"] == 0  # fail fast, no System inserted

    asyncio.run(_run())


@pytest.mark.parametrize(
    "state",
    [SystemState.READY, SystemState.REPROVISIONING, SystemState.CRASHED],
)
def test_provision_create_lane_reports_existing_system_state(
    migrated_url: str, state: SystemState
) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, state)
            resp = await _provision(pool, ctx(), alloc_id, provisioning_profile())
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM jobs WHERE dedup_key = %s",
                    (f"{alloc_id}:provision",),
                )
                job_row = await cur.fetchone()
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.object_id == sys_id
        assert resp.data["current_status"] == state.value
        assert job_row is not None and job_row["n"] == 0

    asyncio.run(_run())


# --- teardown of a pre-ready System (provisioning -> torn_down) -----------------------------


def test_teardown_handler_drives_pre_ready_system_to_torn_down(migrated_url: str) -> None:
    # A System abandoned before its provision job ran (no domain) is terminable via
    # provisioning -> torn_down (#111).
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.PROVISIONING)
            job = await _claimed_teardown(pool, sys_id)
            prov = FakeProvisioning()
            async with pool.connection() as conn:
                await run_claimed(
                    systems_handlers.teardown_handler,
                    conn,
                    job,
                    resolver=provider_resolver(provisioner=prov),
                    artifact_store=INERT_OBJECT_STORE,
                )
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT state FROM systems WHERE id = %s", (sys_id,))
                sys_row = await cur.fetchone()
        assert sys_row is not None and sys_row["state"] == "torn_down"
        assert prov.torn_down == [f"kdive-{sys_id}"]  # best-effort destroy of the absent domain

    asyncio.run(_run())


def test_reconciler_gc_tears_down_pre_ready_orphan(migrated_url: str) -> None:
    # Releasing the allocation orphans its still-provisioning System; the reconciler enqueues a
    # teardown the handler can complete (provisioning -> torn_down), freeing the quota slot (#111).
    from kdive.reconciler.loop import _repair_orphaned_systems

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.PROVISIONING)
            async with pool.connection() as conn:
                await ALLOCATIONS.update_state(conn, UUID(alloc_id), AllocationState.RELEASING)
                await ALLOCATIONS.update_state(conn, UUID(alloc_id), AllocationState.RELEASED)
                enqueued = await _repair_orphaned_systems(conn)
            assert enqueued == 1
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM jobs WHERE dedup_key = %s", (f"{sys_id}:teardown",)
                )
                job_n = await cur.fetchone()
        assert job_n is not None and job_n["n"] == 1

    asyncio.run(_run())


# --- teardown of a reprovisioning System (#2928) --------------------------------------------


async def _teardown_job_row(pool: AsyncConnectionPool, system_id: str) -> tuple[Any, ...] | None:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT id, state, attempt, error_category FROM jobs WHERE dedup_key = %s",
            (f"{system_id}:teardown",),
        )
        return await cur.fetchone()


async def _system_state(pool: AsyncConnectionPool, system_id: str) -> str:
    async with pool.connection() as conn:
        system = await SYSTEMS.get(conn, UUID(system_id))
    assert system is not None
    return system.state.value


async def _dead_letter(pool: AsyncConnectionPool, job_id: UUID, category: str) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE jobs SET state = 'failed', attempt = 1, error_category = %s WHERE id = %s",
            (category, job_id),
        )


@pytest.mark.parametrize("prior", [None, "queued", "conflict", "infrastructure_failure"])
def test_teardown_refuses_reprovisioning_system(migrated_url: str, prior: str | None) -> None:
    """#2928: no teardown is enqueued, and no failed one recycled, while a reprovision runs."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_teardown_system(pool, alloc_id, SystemState.REPROVISIONING)
            if prior is not None:
                job = await _enqueue_teardown(pool, sys_id)
                if prior != "queued":
                    await _dead_letter(pool, job.id, prior)
            before = await _teardown_job_row(pool, sys_id)
            resp = await _teardown(pool, ctx(Role.ADMIN), sys_id)
            after = await _teardown_job_row(pool, sys_id)
            state = await _system_state(pool, sys_id)
        assert resp.status == "error"
        assert resp.error_category == "conflict"
        assert resp.data["current_status"] == "reprovisioning"
        assert "systems.get" in resp.suggested_next_actions
        assert after == before
        assert state == "reprovisioning"

    asyncio.run(_run())


def test_teardown_handler_refuses_reprovisioning_system_terminally(migrated_url: str) -> None:
    """#2928: a teardown that races a reprovision fails once as a terminal conflict.

    ``reprovisioning -> tearing_down`` is not a legal edge; the handler must not attempt it and
    raise ``IllegalTransition``, which the worker would classify as retryable
    ``infrastructure_failure`` and re-run until attempts ran out.
    """

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.REPROVISIONING)
            job = await _claimed_teardown(pool, sys_id)
            prov = FakeProvisioning()
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError) as excinfo:
                    await run_claimed(
                        systems_handlers.teardown_handler,
                        conn,
                        job,
                        resolver=provider_resolver(provisioner=prov),
                        artifact_store=INERT_OBJECT_STORE,
                    )
            state = await _system_state(pool, sys_id)
        assert excinfo.value.category is ErrorCategory.CONFLICT
        assert excinfo.value.terminal is True
        assert excinfo.value.details["current_status"] == "reprovisioning"
        assert state == "reprovisioning"
        assert prov.torn_down == []

    asyncio.run(_run())


def test_reconciler_orphan_lane_skips_reprovisioning_system(migrated_url: str) -> None:
    """#2928: the orphan lane waits for a reprovision to settle instead of queueing a teardown."""
    from kdive.reconciler.loop import _repair_orphaned_systems

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.REPROVISIONING)
            async with pool.connection() as conn:
                await ALLOCATIONS.update_state(conn, UUID(alloc_id), AllocationState.RELEASING)
                await ALLOCATIONS.update_state(conn, UUID(alloc_id), AllocationState.RELEASED)
                skipped = await _repair_orphaned_systems(conn)
                assert await _teardown_job_row(pool, sys_id) is None
                await SYSTEMS.update_state(conn, UUID(sys_id), SystemState.READY)
                enqueued = await _repair_orphaned_systems(conn)
        assert skipped == 0
        assert enqueued == 1

    asyncio.run(_run())


def test_reconciler_orphan_recheck_skips_system_that_began_reprovisioning(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2928: a reprovision admitted between the candidate read and the System lock is skipped."""
    from kdive.reconciler.loop import _repair_orphaned_systems
    from kdive.reconciler.repairs import systems as system_repairs

    real_lock = system_repairs.advisory_xact_lock

    @asynccontextmanager
    async def _reprovision_then_lock(
        conn: psycopg.AsyncConnection, scope: LockScope, key: UUID
    ) -> AsyncGenerator[None]:
        await SYSTEMS.update_state(conn, key, SystemState.REPROVISIONING)
        async with real_lock(conn, scope, key):
            yield

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            async with pool.connection() as conn:
                await ALLOCATIONS.update_state(conn, UUID(alloc_id), AllocationState.RELEASING)
                await ALLOCATIONS.update_state(conn, UUID(alloc_id), AllocationState.RELEASED)
                monkeypatch.setattr(system_repairs, "advisory_xact_lock", _reprovision_then_lock)
                enqueued = await _repair_orphaned_systems(conn)
            assert enqueued == 0
            assert await _teardown_job_row(pool, sys_id) is None
            assert await _system_state(pool, sys_id) == "reprovisioning"

    asyncio.run(_run())


def test_teardown_rerun_after_reprovision_settles_recycles_refused_job(
    migrated_url: str,
) -> None:
    """#2928: the operator's re-run recycles the conflict-failed row (#2929) and tears down."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_teardown_system(pool, alloc_id, SystemState.REPROVISIONING)
            raced = await _claimed_teardown(pool, sys_id)
            prov = FakeProvisioning()
            resolver = provider_resolver(provisioner=prov)
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError) as refused:
                    await run_claimed(
                        systems_handlers.teardown_handler,
                        conn,
                        raced,
                        resolver=resolver,
                        artifact_store=INERT_OBJECT_STORE,
                    )
                failed = await fail_claimed(conn, raced, refused.value)
                assert (failed.state, failed.error_category) == (
                    JobState.FAILED,
                    ErrorCategory.CONFLICT,
                )
                await SYSTEMS.update_state(conn, UUID(sys_id), SystemState.READY)
            resp = await _teardown(pool, ctx(Role.ADMIN), sys_id)
            assert resp.status == "queued", resp.model_dump()
            assert resp.object_id == str(raced.id)
            async with pool.connection() as conn:
                job = await queue.get_by_dedup_key(conn, f"{sys_id}:teardown")
                assert job is not None
                job = await claim_job(conn, job)
            async with pool.connection() as conn:
                await run_claimed(
                    systems_handlers.teardown_handler,
                    conn,
                    job,
                    resolver=resolver,
                    artifact_store=INERT_OBJECT_STORE,
                )
            state = await _system_state(pool, sys_id)
        assert state == "torn_down"
        assert prov.torn_down == [f"kdive-{sys_id}"]

    asyncio.run(_run())


def test_teardown_after_stalled_reprovision_settles(migrated_url: str) -> None:
    """#2980: the reconciler settles a stranded reprovision to `failed`; teardown then works."""
    from kdive.reconciler.repairs.systems import repair_stalled_reprovisioning_systems

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await _seed_teardown_system(pool, alloc_id, SystemState.REPROVISIONING)
            async with pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO jobs (kind, payload, state, attempt, max_attempts, authorizing, "
                    "    dedup_key, error_category) "
                    "VALUES ('reprovision', %s, 'failed', 1, 3, %s, %s, NULL)",
                    (
                        Jsonb({"system_id": sys_id, "profile_digest": "d"}),
                        Jsonb({"principal": "alice", "agent_session": None, "project": "proj"}),
                        f"{sys_id}:reprovision:d",
                    ),
                )
            refused = await _teardown(pool, ctx(Role.ADMIN), sys_id)
            assert refused.error_category == "conflict"
            async with pool.connection() as conn:
                assert await repair_stalled_reprovisioning_systems(conn) == 1
            assert await _system_state(pool, sys_id) == "failed"
            resp = await _teardown(pool, ctx(Role.ADMIN), sys_id)
            assert resp.status == "queued", resp.model_dump()
            prov = FakeProvisioning()
            async with pool.connection() as conn:
                job = await queue.get_by_dedup_key(conn, f"{sys_id}:teardown")
                assert job is not None
                job = await claim_job(conn, job)
            async with pool.connection() as conn:
                await run_claimed(
                    systems_handlers.teardown_handler,
                    conn,
                    job,
                    resolver=provider_resolver(provisioner=prov),
                    artifact_store=INERT_OBJECT_STORE,
                )
            state = await _system_state(pool, sys_id)
        assert state == "failed"
        assert prov.torn_down == [f"kdive-{sys_id}"]

    asyncio.run(_run())


# --- M1.4 shape-sized provisioning (#161): size flows from the snapshot into the profile ----


def _sized_profile(**sizes: int) -> dict[str, Any]:
    """A profile with all sizing fields stripped, then re-added per ``sizes`` (for restate)."""
    profile = provisioning_profile()
    for field in ("vcpu", "memory_mb", "disk_gb"):
        del profile[field]
    profile.update(sizes)
    return profile


async def _stored_profile(pool: AsyncConnectionPool, system_id: str) -> dict[str, Any]:
    async with pool.connection() as conn:
        system = await SYSTEMS.get(conn, UUID(system_id))
    assert system is not None
    return cast(dict[str, Any], system.provisioning_profile)


def test_shape_sized_provision_constructs_profile_from_snapshot(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(
                pool,
                requested_vcpus=2,
                requested_memory_gb=4,
                requested_disk_gb=20,
                shape="medium",
            )
            # The profile omits sizing entirely; it is constructed from the snapshot.
            resp = await _provision(pool, ctx(), alloc_id, _sized_profile())
            assert resp.status == "queued"
            stored = await _stored_profile(pool, resp.data["system_id"])
        assert stored["vcpu"] == 2
        assert stored["memory_mb"] == 4096  # 4 GB -> MB, lossless
        assert stored["disk_gb"] == 20

    asyncio.run(_run())


def test_shape_sized_provision_accepts_matching_restatement(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(
                pool, requested_vcpus=2, requested_memory_gb=4, requested_disk_gb=20, shape="medium"
            )
            resp = await _provision(
                pool, ctx(), alloc_id, _sized_profile(vcpu=2, memory_mb=4096, disk_gb=20)
            )
        assert resp.status == "queued"

    asyncio.run(_run())


def test_shape_sized_provision_rejects_conflicting_restatement(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(
                pool, requested_vcpus=2, requested_memory_gb=4, requested_disk_gb=20, shape="medium"
            )
            # Restating a DIFFERENT vcpu than the resolved size is a conflict.
            resp = await _provision(
                pool, ctx(), alloc_id, _sized_profile(vcpu=8, memory_mb=4096, disk_gb=20)
            )
            assert resp.status == "error"
            assert resp.error_category == "configuration_error"
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM systems")
                sys_n = await cur.fetchone()
        assert sys_n is not None and sys_n["n"] == 0  # no durable write

    asyncio.run(_run())


def test_no_snapshot_lane_requires_profile_sizing(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            # No requested_* snapshot (legacy / full-custom): a profile missing sizing is an error.
            alloc_id = await granted_allocation(pool)
            resp = await _provision(pool, ctx(), alloc_id, _sized_profile())
            assert resp.status == "error"
            assert resp.error_category == "configuration_error"
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM systems")
                sys_n = await cur.fetchone()
        assert sys_n is not None and sys_n["n"] == 0

    asyncio.run(_run())


def test_no_snapshot_lane_provisions_with_profile_sizing(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            resp = await _provision(
                pool, ctx(), alloc_id, provisioning_profile()
            )  # carries concrete sizing
            assert resp.status == "queued"
            stored = await _stored_profile(pool, resp.data["system_id"])
        assert stored["vcpu"] == 4  # the profile's own sizing is authoritative

    asyncio.run(_run())


def test_system_records_shape_label(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(
                pool, requested_vcpus=2, requested_memory_gb=4, requested_disk_gb=20, shape="medium"
            )
            # The handler does not yet copy the label; assert the System's own shape column
            # is wired through provisioning (the System sizing remains the profile JSON).
            resp = await _provision(pool, ctx(), alloc_id, _sized_profile())
            async with pool.connection() as conn:
                system = await SYSTEMS.get(conn, UUID(resp.data["system_id"]))
        assert system is not None
        assert system.shape == "medium"

    asyncio.run(_run())


def test_catalog_change_after_provision_does_not_resize_system(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(
                pool, requested_vcpus=2, requested_memory_gb=4, requested_disk_gb=20, shape="medium"
            )
            resp = await _provision(pool, ctx(), alloc_id, _sized_profile())
            sys_id = resp.data["system_id"]
            # Redefine `medium` in the catalog AFTER the System is provisioned.
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE system_shapes SET vcpus = 8, memory_mb = 16384, disk_gb = 80 "
                    "WHERE name = 'medium'"
                )
            stored = await _stored_profile(pool, sys_id)
        # The System's stored sizing is unchanged — the catalog edit is not retroactive.
        assert stored["vcpu"] == 2
        assert stored["memory_mb"] == 4096
        assert stored["disk_gb"] == 20

    asyncio.run(_run())


def test_system_envelope_surfaces_placement_and_profile_summary() -> None:
    from datetime import UTC, datetime
    from uuid import uuid4

    from kdive.domain.capacity.state import SystemState
    from kdive.domain.lifecycle.records import System
    from kdive.mcp.tools.lifecycle.systems.view import system_envelope

    dt = datetime(2026, 6, 18, tzinfo=UTC)
    alloc_id, res_id, run_id = uuid4(), uuid4(), uuid4()
    system = System(
        id=uuid4(),
        created_at=dt,
        updated_at=dt,
        principal="user-1",
        project="proj",
        allocation_id=alloc_id,
        state=SystemState.READY,
        provisioning_profile={
            "schema_version": 1,
            "arch": "x86_64",
            "boot_method": "direct-kernel",
            "vcpu": 4,
            "memory_mb": 8192,
            "disk_gb": 40,
            "kernel_source_ref": "secret-tree",
        },
        shape="small",
    )
    resp = system_envelope(
        system,
        resource_kind="local-libvirt",
        resource_id=str(res_id),
        active_run={"id": str(run_id), "state": "running"},
    )
    data = resp.data
    assert data["allocation_id"] == str(alloc_id)
    assert data["resource_id"] == str(res_id)
    assert data["resource_kind"] == "local-libvirt"
    assert data["arch"] == "x86_64"
    assert data["boot_method"] == "direct-kernel"
    assert data["memory_mb"] == 8192
    assert data["vcpu"] == 4
    assert data["disk_gb"] == 40
    assert data["shape"] == "small"
    assert data["created_at"] == dt.isoformat()
    assert data["updated_at"] == dt.isoformat()
    assert data["active_run"] == {"id": str(run_id), "state": "running"}
    assert "secret-tree" not in str(data)


async def _run_investigation(pool: AsyncConnectionPool, run_id: str) -> str:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute("SELECT investigation_id FROM runs WHERE id = %s", (run_id,))
        row = await cur.fetchone()
    assert row is not None
    return str(row[0])


async def _age_run(pool: AsyncConnectionPool, run_id: str, day: int) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE runs SET created_at = %s WHERE id = %s",
            (datetime(2026, 1, day, tzinfo=UTC), run_id),
        )


def test_get_system_reports_investigation_id(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            classic = await get_system(pool, ctx(), sys_id, resolver=provider_resolver())
            inv_id = await _run_investigation(pool, await _seed_run(pool, sys_id, RunState.FAILED))
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE systems SET investigation_id = %s WHERE id = %s", (inv_id, sys_id)
                )
            owned = await get_system(pool, ctx(), sys_id, resolver=provider_resolver())
        assert classic.data["investigation_id"] is None
        assert owned.data["investigation_id"] == inv_id

    asyncio.run(_run())


def test_get_system_lists_run_investigations_newest_first(migrated_url: str) -> None:
    # Investigation A has Runs on days 1 and 3, B on day 2: A's newest Run wins, and A appears once.
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            a_first = await _seed_run(pool, sys_id, RunState.FAILED)
            inv_a = await _run_investigation(pool, a_first)
            b_run = await _seed_run(pool, sys_id, RunState.CANCELED)
            a_last = await _seed_run(pool, sys_id, RunState.SUCCEEDED, investigation_id=UUID(inv_a))
            await _age_run(pool, a_first, 1)
            await _age_run(pool, b_run, 2)
            await _age_run(pool, a_last, 3)
            resp = await get_system(pool, ctx(), sys_id, resolver=provider_resolver())
            inv_b = await _run_investigation(pool, b_run)
        assert resp.data["run_investigation_ids"] == [inv_a, inv_b]
        assert resp.data["run_investigation_ids_truncated"] is False
        assert resp.suggested_next_actions == ["systems.get", "systems.teardown", "runs.list"]

    asyncio.run(_run())


def test_get_system_truncates_run_investigations(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.READY)
            for _ in range(20):
                await _seed_run(pool, sys_id, RunState.CANCELED)
            at_cap = await get_system(pool, ctx(), sys_id, resolver=provider_resolver())
            await _seed_run(pool, sys_id, RunState.CANCELED)
            over = await get_system(pool, ctx(), sys_id, resolver=provider_resolver())
        assert len(cast(list[str], at_cap.data["run_investigation_ids"])) == 20
        assert at_cap.data["run_investigation_ids_truncated"] is False
        assert len(cast(list[str], over.data["run_investigation_ids"])) == 20
        assert over.data["run_investigation_ids_truncated"] is True

    asyncio.run(_run())


def test_failed_system_appends_runs_list_and_reports_history(migrated_url: str) -> None:
    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            alloc_id = await granted_allocation(pool)
            sys_id = await seed_system(pool, alloc_id, SystemState.FAILED)
            inv_id = await _run_investigation(pool, await _seed_run(pool, sys_id, RunState.FAILED))
            resp = await get_system(pool, ctx(), sys_id, resolver=provider_resolver())
        assert resp.data["run_investigation_ids"] == [inv_id]
        assert resp.suggested_next_actions == [
            "jobs.list",
            "allocations.release",
            "allocations.request",
            "runs.list",
        ]

    asyncio.run(_run())


def test_system_envelope_without_history_omits_run_list() -> None:
    from kdive.mcp.tools.lifecycle.systems.view import system_envelope

    system = System(
        id=uuid4(),
        created_at=TEST_DT,
        updated_at=TEST_DT,
        principal="user-1",
        project="proj",
        allocation_id=uuid4(),
        state=SystemState.READY,
        provisioning_profile={"schema_version": 1},
    )
    resp = system_envelope(system)
    assert resp.data["investigation_id"] is None
    assert "run_investigation_ids" not in resp.data
    assert resp.suggested_next_actions == ["systems.get", "systems.teardown"]


# --- idempotency keys are scoped to their System (#3734, ADR-0193) -------------------------


async def _two_ready_systems(pool: AsyncConnectionPool) -> tuple[str, str]:
    first = await _seed_ready_system(pool, await _scoped_active_allocation(pool))
    second_alloc = await _second_granted_allocation(pool)
    async with pool.connection() as conn:
        await conn.execute("UPDATE allocations SET state = 'active' WHERE id = %s", (second_alloc,))
    return first, await _seed_ready_system(pool, second_alloc)


async def _keyed_reprovision(pool: AsyncConnectionPool, system_id: str, key: str):
    return await _reprovision(
        pool, ctx(), system_id, _active_allocation_profile(), idempotency_key=key
    )


async def _keyed_teardown(pool: AsyncConnectionPool, system_id: str, key: str):
    return await teardown_system(pool, ctx(Role.ADMIN), system_id, idempotency_key=key)


async def _job_count(pool: AsyncConnectionPool) -> int:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT count(*) AS n FROM jobs")
        row = await cur.fetchone()
    assert row is not None
    return int(row["n"])


@pytest.mark.parametrize(
    ("tool", "bare_kind", "digest_pattern"),
    [
        (_keyed_reprovision, "systems.reprovision", r":[0-9a-f]{16}"),
        (_keyed_teardown, "systems.teardown", ""),  # teardown has no argument besides its target
    ],
    ids=["reprovision", "teardown"],
)
def test_keyed_system_admin_tool_is_scoped_to_its_system(
    migrated_url: str, tool: Any, bare_kind: str, digest_pattern: str
) -> None:
    """The same key replays on its own System and fails closed on another, enqueuing nothing."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            first_system, second_system = await _two_ready_systems(pool)
            first = await tool(pool, first_system, "shared-key")
            assert first.error_category is None, first.model_dump()
            assert re.fullmatch(
                re.escape(f"{bare_kind}:{first_system}") + digest_pattern,
                await stored_key_kind(pool, "shared-key"),
            )
            replay = await tool(pool, first_system, "shared-key")
            assert replay.model_dump() == first.model_dump()
            jobs_before = await _job_count(pool)

            other = await tool(pool, second_system, "shared-key")

            assert other.error_category == "conflict", other.model_dump()
            assert other.data["reason"] == "idempotency_key_in_use"
            assert await _job_count(pool) == jobs_before

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("tool", "bare_kind"),
    [(_keyed_reprovision, "systems.reprovision"), (_keyed_teardown, "systems.teardown")],
    ids=["reprovision", "teardown"],
)
def test_a_system_admin_key_stored_under_the_bare_tool_name_conflicts(
    migrated_url: str, tool: Any, bare_kind: str
) -> None:
    """A row written before the scoped kind existed is not replayed: the retry fails closed."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            sys_id = await _seed_ready_system(pool, await _scoped_active_allocation(pool))
            async with pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO idempotency_keys (key, principal, project, kind, result) "
                    "VALUES ('legacy-key', 'user-1', 'proj', %s, '{\"envelope\": {}}')",
                    (bare_kind,),
                )

            resp = await tool(pool, sys_id, "legacy-key")

            assert resp.error_category == "conflict", resp.model_dump()
            assert resp.data["reason"] == "idempotency_key_in_use"
            assert await _job_count(pool) == 0

    asyncio.run(_run())


def test_authority_teardown_key_is_scoped_to_its_system(migrated_url: str) -> None:
    """The same key replays on its own System and fails closed on another (#3734)."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            first_system = await _seed_authority_teardown_system(pool)
            second_system = await _seed_authority_teardown_system(pool)
            resolver = provider_resolver(external_boot=ExternalBootOperations())

            async def keyed(system_id: str) -> Any:
                return await teardown_system(
                    pool, ctx(Role.ADMIN), system_id, idempotency_key="shared", resolver=resolver
                )

            first = await keyed(first_system)
            assert first.status == "queued", first.model_dump()
            assert await stored_key_kind(pool, "shared") == f"systems.teardown:{first_system}"
            assert (await keyed(first_system)).model_dump() == first.model_dump()
            jobs_before = await _job_count(pool)

            other = await keyed(second_system)

            assert other.error_category == "conflict", other.model_dump()
            assert other.data["reason"] == "idempotency_key_in_use"
            assert await _job_count(pool) == jobs_before

    asyncio.run(_run())


# --- idempotency keys are bound to their arguments (#3735, ADR-0193) -------------------------


async def _reprovision_with(
    pool: AsyncConnectionPool, system_id: str, profile: dict[str, Any], key: str
) -> Any:
    return await _reprovision(pool, ctx(), system_id, profile, idempotency_key=key)


def test_reprovision_key_reused_with_a_changed_profile_conflicts_and_runs_no_work(
    migrated_url: str,
) -> None:
    """A changed profile under a reused key is `conflict` once the System can be admitted again."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            system_id = await _seed_ready_system(pool, await _scoped_active_allocation(pool))
            first = await _reprovision_with(pool, system_id, provisioning_profile(), "k")
            assert first.error_category is None, first.model_dump()
            async with pool.connection() as conn:
                await conn.execute("UPDATE systems SET state = 'ready' WHERE id = %s", (system_id,))
            assert (
                await _reprovision_with(pool, system_id, provisioning_profile(), "k")
            ).model_dump() == first.model_dump()
            jobs_before = await _job_count(pool)
            changed = provisioning_profile()
            changed["vcpu"] = 8

            resp = await _reprovision_with(pool, system_id, changed, "k")

            assert resp.error_category == "conflict", resp.model_dump()
            assert resp.data["reason"] == "idempotency_key_in_use"
            assert await _job_count(pool) == jobs_before
            async with pool.connection() as conn:
                cur = await conn.execute("SELECT state FROM systems WHERE id = %s", (system_id,))
                assert await cur.fetchone() == ("ready",)

    asyncio.run(_run())


def test_reprovision_key_reused_with_a_changed_profile_mid_flight_is_refused_without_work(
    migrated_url: str,
) -> None:
    """While the first call's job is live the System refuses the changed profile; nothing runs."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            system_id = await _seed_ready_system(pool, await _scoped_active_allocation(pool))
            first = await _reprovision_with(pool, system_id, provisioning_profile(), "k")
            assert first.error_category is None, first.model_dump()
            jobs_before = await _job_count(pool)
            changed = provisioning_profile()
            changed["vcpu"] = 8

            resp = await _reprovision_with(pool, system_id, changed, "k")

            assert resp.error_category == "configuration_error", resp.model_dump()
            assert await _job_count(pool) == jobs_before

    asyncio.run(_run())


def test_reprovision_omitted_profile_default_and_explicit_default_are_the_same_request(
    migrated_url: str,
) -> None:
    """A retry that spells out a default the first call omitted replays the first envelope."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            system_id = await _seed_ready_system(pool, await _scoped_active_allocation(pool))
            first = await _reprovision_with(pool, system_id, provisioning_profile(), "k")
            assert first.error_category is None, first.model_dump()
            explicit = provisioning_profile()
            explicit["provider"]["local-libvirt"]["destructive_ops"] = []
            explicit["provider"]["local-libvirt"]["debug"] = {"preserve_on_crash": False}

            replay = await _reprovision_with(pool, system_id, explicit, "k")

            assert replay.model_dump() == first.model_dump()

    asyncio.run(_run())


def test_a_system_admin_key_stored_without_an_argument_digest_conflicts(migrated_url: str) -> None:
    """A reprovision row written before the digest existed is not replayed; nothing runs."""

    async def _run() -> None:
        async with systems_support.pool(migrated_url) as pool:
            sys_id = await _seed_ready_system(pool, await _scoped_active_allocation(pool))
            async with pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO idempotency_keys (key, principal, project, kind, result) "
                    "VALUES ('pre-digest', 'user-1', 'proj', %s, '{\"envelope\": {}}')",
                    (f"systems.reprovision:{sys_id}",),
                )

            resp = await _reprovision_with(pool, sys_id, provisioning_profile(), "pre-digest")

            assert resp.error_category == "conflict", resp.model_dump()
            assert resp.data["reason"] == "idempotency_key_in_use"
            assert await _job_count(pool) == 0

    asyncio.run(_run())


@pytest.mark.parametrize("recycled", [False, True], ids=["fresh", "recycled"])
@pytest.mark.parametrize(
    "failure_category",
    [None, ErrorCategory.INFRASTRUCTURE_FAILURE, ErrorCategory.CONFLICT],
    ids=["runtime", "infrastructure", "conflict"],
)
def test_authority_teardown_recording_failure_rolls_back_job_and_audit(
    migrated_url: str,
    monkeypatch: pytest.MonkeyPatch,
    recycled: bool,
    failure_category: ErrorCategory | None,
) -> None:
    async def fail_recording(*_args: object, **_kwargs: object) -> None:
        if failure_category is None:
            raise RuntimeError("teardown recording failed")
        raise CategorizedError("teardown recording failed", category=failure_category)

    async def run() -> None:
        resolver = provider_resolver(external_boot=ExternalBootOperations())
        requester = replace(ctx(Role.ADMIN), principal="user-2")
        async with systems_support.pool(migrated_url) as pool:
            if recycled:
                system_id, job_id = await _authority_teardown_job(pool)
                async with pool.connection() as conn:
                    await conn.execute(
                        "UPDATE jobs SET state='failed', attempt=max_attempts, "
                        "error_category='conflict' WHERE id=%s",
                        (job_id,),
                    )
            else:
                system_id = await _seed_authority_teardown_system(pool)
            key = f"{system_id}:teardown"
            async with pool.connection() as conn:
                before = await queue.get_by_dedup_key(conn, key)
            before_document = before.model_dump() if before is not None else None
            audits_before = await _recycle_audit_principals(pool, system_id)
            monkeypatch.setattr(systems_admin, "record_envelope", fail_recording)
            expected_error = RuntimeError if failure_category is None else CategorizedError

            with pytest.raises(expected_error, match="teardown recording failed"):
                await teardown_system(
                    pool,
                    requester,
                    system_id,
                    idempotency_key="record-fails",
                    resolver=resolver,
                )

            async with pool.connection() as conn:
                after = await queue.get_by_dedup_key(conn, key)
                stored = await (
                    await conn.execute(
                        "SELECT count(*) FROM idempotency_keys WHERE principal=%s AND key=%s",
                        (requester.principal, "record-fails"),
                    )
                ).fetchone()
            assert (after.model_dump() if after is not None else None) == before_document
            assert stored == (0,)
            assert await _recycle_audit_principals(pool, system_id) == audits_before

    asyncio.run(run())
