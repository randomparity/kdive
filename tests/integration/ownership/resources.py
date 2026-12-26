"""Fixture settings, safe to pass to a spawned worker."""

from dataclasses import dataclass, field
from uuid import UUID

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.mcp.tools.lifecycle.systems.provision import SystemProvisionHandlers
from kdive.providers.fault_inject.inventory import synthetic_host_id
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.security.authz.rbac import Role
from kdive.store.objectstore import ObjectStore
from tests.mcp import systems_support
from tests.mcp._seed import seed_crashed_system
from tests.reconciler.image_catalog_support import insert_image_row
from tests.store.conftest import _s3_client


@dataclass(frozen=True)
class Bucket:
    name: str
    settings: tuple[str, str, str] = field(repr=False)

    def open(self) -> ObjectStore:
        return ObjectStore(_s3_client(*self.settings), self.name)


async def seed_system(pool: AsyncConnectionPool) -> UUID:
    profile = systems_support.fault_inject_profile()
    profile["provider"]["fault-inject"]["capture_method"] = "kdump"
    system = UUID(await seed_crashed_system(pool, profile=profile))
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE resources r SET kind='fault-inject', name='ownership', accepted_host_id=%s, "
            "capabilities=jsonb_set(capabilities, '{concurrent_allocation_cap}', '1') "
            "FROM allocations a JOIN systems s ON a.id=s.allocation_id "
            "WHERE s.id=%s AND r.id=a.resource_id",
            (synthetic_host_id("ownership"), system),
        )
        await conn.execute(
            "UPDATE systems SET domain_name=%s WHERE id=%s", (domain_name(system), system)
        )
    return system


async def seed_preactivation(pool: AsyncConnectionPool) -> str:
    """Admit a single-slot authority System, leaving its provision job unclaimed."""
    allocation = await systems_support.granted_allocation(pool, cap=1)
    digest = "sha256:" + "a" * 64
    root = {
        "schema": "root-spec-v1",
        "architecture": "x86_64",
        "root": "UUID=authority-root",
        "arguments": ["root=UUID=authority-root", "rootfstype=xfs"],
        "authority": "stage-inspection",
        "source": {"kind": "staged-image", "identity": digest},
    }
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE resources SET name='ownership' WHERE id=("
            "SELECT resource_id FROM allocations WHERE id=%s)",
            (allocation,),
        )
        image = await insert_image_row(conn, digest=digest)
        await conn.execute(
            "UPDATE image_catalog SET provenance=%s WHERE id=%s",
            (Jsonb({"root_spec": root}), image),
        )
    handlers = SystemProvisionHandlers(
        systems_support.TEST_PROFILE_POLICY,
        systems_support.TEST_COMPONENT_SOURCES,
        lambda _root: None,
        authority_route=lambda _kind, _name: "authority-a",
    )
    profile = systems_support.provisioning_profile()
    profile["provider"]["local-libvirt"]["rootfs"]["sha256"] = digest
    response = await handlers.provision_system(
        pool, systems_support.ctx(role=Role.CONTRIBUTOR), allocation_id=allocation, profile=profile
    )
    assert response.status == "queued", (response.status, response.error_category)
    return str(response.object_id)
