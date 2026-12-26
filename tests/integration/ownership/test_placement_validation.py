"""Allocation transport refuses invalid targets without losing healthy siblings."""

import asyncio
import logging
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from kdive.db.repositories import BUDGETS, QUOTAS
from kdive.domain.accounting.records import Budget, Quota
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.mcp.responses import ToolResponse
from kdive.mcp.schema.tool_payloads import (
    AllocationRequestPayload,
    ResourceById,
    ResourceByKind,
    ResourceByPool,
)
from kdive.mcp.tools.lifecycle.allocations.request import request_allocation
from kdive.mcp.tools.lifecycle.support._runtime_resolution import with_runtime_for_system
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.fault_inject.composition import build_runtime
from kdive.security.authz.rbac import Role
from kdive.services.allocation.admission.placement import (
    PlacementRequest,
    resolve_placement_candidates,
)
from tests.integration.conftest import open_pool, request_context
from tests.integration.ownership.resources import seed_system
from tests.support.open_hosts import open_hosts


async def _write_snapshot(conn: AsyncConnection) -> object:
    return await (
        await conn.execute(
            "SELECT (SELECT jsonb_agg(to_jsonb(a) ORDER BY id) FROM allocations a), "
            "(SELECT jsonb_agg(to_jsonb(l) ORDER BY id) FROM ledger l), "
            "(SELECT jsonb_agg(to_jsonb(a) ORDER BY id) FROM audit_log a), "
            "(SELECT jsonb_agg(to_jsonb(b) ORDER BY project) FROM budgets b)"
        )
    ).fetchone()


@pytest.mark.parametrize(
    "configuration",
    [
        {"fault_rate": {"private-fi-marker": 0.0}},
        {"fault_rate": {"control": 10**400}},
        {"max_latency_s": {"control": 10**25}},
    ],
)
@pytest.mark.parametrize(
    ("selector", "healthy_count"), [("id", 0), ("pool", 0), ("pool", 2), ("kind", 2)]
)
def test_fault_placement_request(
    migrated_url: str,
    selector: str,
    healthy_count: int,
    configuration: dict[str, object],
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def run() -> None:
        async with open_pool(migrated_url) as pool:
            system = await seed_system(pool)
            project, pool_name = "fault-placement", uuid4().hex
            now = datetime.now(UTC)
            async with pool.connection() as conn:
                await BUDGETS.upsert(
                    conn, Budget(project=project, limit_kcu=Decimal(1000000), updated_at=now)
                )
                await QUOTAS.upsert(
                    conn,
                    Quota(
                        project=project,
                        max_concurrent_allocations=5,
                        max_concurrent_systems=5,
                        updated_at=now,
                    ),
                )
                row = await (
                    await conn.execute(
                        "UPDATE resources r SET pool=%s, capabilities=capabilities || %s "
                        "FROM allocations a JOIN systems s ON s.allocation_id=a.id "
                        "WHERE s.id=%s AND r.id=a.resource_id RETURNING r.id",
                        (
                            pool_name,
                            Jsonb({**configuration, "memory_mb": 8192, "vcpus": 8}),
                            system,
                        ),
                    )
                ).fetchone()
                assert row is not None
                invalid = row[0]
                healthy = []
                for index in range(healthy_count):
                    row = await (
                        await conn.execute(
                            "INSERT INTO resources (kind,name,capabilities,pool,cost_class,"
                            "status,host_uri,created_at) "
                            "SELECT kind,%s,capabilities - 'fault_rate' - 'max_latency_s',"
                            "pool,cost_class,"
                            "status,host_uri, "
                            "CURRENT_TIMESTAMP + %s * INTERVAL '1 second' "
                            "FROM resources WHERE id=%s RETURNING id",
                            (f"healthy-{index}", index + 1, invalid),
                        )
                    ).fetchone()
                    assert row is not None
                    healthy.append(row[0])
                await open_hosts(conn)
                before = await _write_snapshot(conn)
                if healthy:
                    candidates = await resolve_placement_candidates(
                        conn,
                        PlacementRequest(
                            resource_id=None,
                            kind=ResourceKind.FAULT_INJECT if selector == "kind" else None,
                            pool=pool_name if selector == "pool" else None,
                        ),
                    )
                    assert [item.id for item in candidates.resources] == healthy
            target = (
                ResourceById(mode="id", resource_id=str(invalid))
                if selector == "id"
                else ResourceByKind(kind=ResourceKind.FAULT_INJECT)
                if selector == "kind"
                else ResourceByPool(pool=pool_name)
            )
            response = await request_allocation(
                pool,
                request_context(projects=(project,)),
                project=project,
                request=AllocationRequestPayload(vcpus=1, memory_gb=0, disk_gb=10, resource=target),
            )
            async with pool.connection() as conn:
                grants = await (
                    await conn.execute(
                        "SELECT resource_id FROM allocations WHERE project=%s AND state='granted'",
                        (project,),
                    )
                ).fetchall()
                assert grants == ([(healthy[0],)] if healthy else [])
                if healthy:
                    assert response.status == "granted"
                    assert response.data["resource_id"] == str(healthy[0])
                else:
                    assert response.error_category == ErrorCategory.CONFIGURATION_ERROR.value
                    assert response.retryable is False
                    assert "private-fi-marker" not in response.model_dump_json()
                    assert await _write_snapshot(conn) == before
            if selector != "id":
                assert "private-fi-marker" not in caplog.text
                assert str(invalid) in caplog.text and "configuration_error" in caplog.text

    asyncio.run(run())


def test_runtime_binding_hides_operator_configuration(migrated_url: str) -> None:
    marker = "private-fi-runtime-marker"
    resolver = ProviderResolver(
        {ResourceKind.FAULT_INJECT: build_runtime(invocation=ProviderInvocation.synchronous())}
    )

    async def forbidden(_runtime: ProviderRuntime) -> ToolResponse:
        raise AssertionError("invalid Resource reached provider callback")

    async def run() -> None:
        async with open_pool(migrated_url) as pool:
            system = await seed_system(pool)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE resources SET capabilities=capabilities || %s WHERE name='ownership'",
                    (Jsonb({"fault_rate": {marker: 0.0}}),),
                )
            response = await with_runtime_for_system(
                pool,
                resolver,
                request_context(Role.CONTRIBUTOR),
                str(system),
                forbidden,
                required_role=Role.CONTRIBUTOR,
            )
            assert response.error_category == ErrorCategory.CONFIGURATION_ERROR.value
            assert response.retryable is False
            assert marker not in response.model_dump_json()

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["placement", "binding"])
def test_operational_traceback_hides_fault_configuration(migrated_url: str, operation: str) -> None:
    marker = "private-fi-traceback-marker"
    resolver = ProviderResolver(
        {ResourceKind.FAULT_INJECT: build_runtime(invocation=ProviderInvocation.synchronous())}
    )

    async def run() -> None:
        async with open_pool(migrated_url) as pool:
            system = await seed_system(pool)
            async with pool.connection() as conn:
                row = await (
                    await conn.execute(
                        "UPDATE resources SET capabilities=capabilities || %s "
                        "WHERE name='ownership' RETURNING id",
                        (Jsonb({"fault_rate": {marker: 0.0}}),),
                    )
                ).fetchone()
                assert row is not None
                with pytest.raises(CategorizedError) as caught:
                    if operation == "placement":
                        await resolve_placement_candidates(
                            conn, PlacementRequest(resource_id=row[0])
                        )
                    else:
                        await resolver.runtime_for_system(
                            conn, system, invocation=ProviderInvocation.synchronous()
                        )
                error = caught.value
                formatted = logging.Formatter().formatException(
                    (type(error), error, error.__traceback__)
                )
                assert error.category is ErrorCategory.CONFIGURATION_ERROR
                assert "ask the operator to check its capabilities" in formatted
                assert marker not in formatted

    asyncio.run(run())
