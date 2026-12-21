"""Fixture settings, safe to pass to a spawned worker."""

from dataclasses import dataclass, field
from uuid import UUID

from psycopg_pool import AsyncConnectionPool

from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.store.objectstore import ObjectStore
from tests.mcp._seed import seed_crashed_system
from tests.store.conftest import _s3_client


@dataclass(frozen=True)
class Bucket:
    name: str
    settings: tuple[str, str, str] = field(repr=False)

    def open(self) -> ObjectStore:
        return ObjectStore(_s3_client(*self.settings), self.name)


async def seed_system(pool: AsyncConnectionPool) -> UUID:
    system = UUID(await seed_crashed_system(pool))
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE resources r SET kind='fault-inject', name='ownership', "
            "capabilities=jsonb_set(capabilities, '{concurrent_allocation_cap}', '1') "
            "FROM allocations a JOIN systems s ON a.id=s.allocation_id "
            "WHERE s.id=%s AND r.id=a.resource_id",
            (system,),
        )
        await conn.execute(
            "UPDATE systems SET domain_name=%s WHERE id=%s", (domain_name(system), system)
        )
    return system
