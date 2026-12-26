"""Give the hosts of a test an accepted KDIVE host ID, so that they take work (ADR-0903)."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

from psycopg import AsyncConnection


def open_host() -> dict[str, Any]:
    """The fields of a new ``Resource`` that is open."""
    return {"accepted_host_id": uuid4(), "host_block": None}


async def accepted_id(conn: AsyncConnection, system: UUID) -> UUID:
    """The accepted ID of the host of a System."""
    cursor = await conn.execute(
        "SELECT r.accepted_host_id FROM systems s JOIN allocations a ON a.id = s.allocation_id "
        "JOIN resources r ON r.id = a.resource_id WHERE s.id = %s",
        (system,),
    )
    row = await cursor.fetchone()
    assert row is not None
    return row[0]


async def open_hosts(conn: AsyncConnection) -> None:
    """Open every host that was not read yet."""
    await conn.execute(
        "UPDATE resources SET accepted_host_id = gen_random_uuid(), host_block = NULL "
        "WHERE host_block = 'not_read'"
    )
