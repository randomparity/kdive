"""Decide which ``resources`` row stands for a physical host, by its KDIVE host ID (ADR-0903).

Of all rows with one accepted ID at most one is open, and only an open row takes new work. A unique
index keeps that true for concurrent writers. Placement holds a shared lock on its row, so whoever
closes a row waits for it, and the next open row sees every earlier grant.
"""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from kdive.db.repositories import RESOURCES
from kdive.domain.catalog.resources import HostBlock, LeakedDomain
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.services.allocation.occupancy import slot_holders_of_rows


async def new_guest_refusal(
    conn: AsyncConnection, resource_id: UUID | None
) -> CategorizedError | None:
    """Return why no guest may be created on the host now, or ``None``.

    An allocation keeps its slot on the machine that its host was accepted with. If the address now
    leads elsewhere, a new guest would run on a machine that does not count it. Work on the guests
    that exist goes on (ADR-0903).
    """
    resource = None if resource_id is None else await RESOURCES.get(conn, resource_id)
    if resource is None or not resource.lost_its_machine:
        return None
    return CategorizedError(
        "no guest is created on this host until an operator has inspected its KDIVE host ID",
        category=ErrorCategory.CONFIGURATION_ERROR,
        details={"reason": "host_id_not_accepted"},
        terminal=True,
    )


async def teardown_refusal(
    conn: AsyncConnection, resource_id: UUID | None
) -> CategorizedError | None:
    """Return why the guests on the host may not be removed now, or ``None``.

    Refused while the last read shows another ID than the accepted one, or shows none on a row
    that is closed because it showed another: the address may lead to a machine without the
    guest. A row that only misses its ID is not refused (ADR-0903).
    """
    resource = None if resource_id is None else await RESOURCES.get(conn, resource_id)
    if resource is None or resource.accepted_host_id is None:
        return None
    if resource.host_id == resource.accepted_host_id:
        return None
    if resource.host_id is None and resource.closed_by is not HostBlock.CHANGED:
        return None
    return CategorizedError(
        "nothing was torn down: the host that the resource's address leads to reported another "
        "KDIVE host ID than the accepted one. An operator has to make the address lead to the "
        "accepted machine again, then request the teardown again after the next reading",
        category=ErrorCategory.CONFIGURATION_ERROR,
        details={"reason": "host_id_changed"},
        terminal=True,
    )


async def assign_first_reading(conn: AsyncConnection, rows: Sequence[UUID], reading: UUID) -> None:
    """Count rows that never had an ID on the machine they report, before any row of it opens.

    :func:`record_reading` then opens or closes them. The caller has a transaction.
    """
    await conn.execute(
        "UPDATE resources SET accepted_host_id = %s, host_block = %s WHERE id IN "
        "(SELECT id FROM resources WHERE id = ANY(%s) AND accepted_host_id IS NULL "
        "ORDER BY id FOR NO KEY UPDATE)",
        (reading, HostBlock.NOT_READ, list(rows)),
    )


async def record_reading(
    conn: AsyncConnection, rows: Sequence[UUID], reading: UUID | None
) -> list[HostBlock | None]:
    """Store what a host reported and open or close its rows; return what now closes each of them.

    ``None`` as ``reading`` means that the host has no ID. A row opens by itself only with the first
    ID that it ever reported. Once closed it stays closed, whatever the host reports later, until an
    operator accepts the ID. The caller has a transaction.

    Raises:
        psycopg.errors.UniqueViolation: Another transaction opened a row for this ID meanwhile.
    """
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT id, accepted_host_id, host_block, cordoned, created_at FROM resources "
            "WHERE id = ANY(%s) ORDER BY id FOR NO KEY UPDATE",
            (list(rows),),
        )
        found = await cur.fetchall()
    blocks: list[HostBlock | None] = []
    lost = (HostBlock.MISSING, HostBlock.CHANGED)
    for row in sorted(found, key=lambda row: (row["cordoned"], row["created_at"], row["id"])):
        accepted: UUID | None = row["accepted_host_id"]
        block = None if row["host_block"] is None else HostBlock(row["host_block"])
        if reading is None:
            if block not in lost:
                block = HostBlock.MISSING
        elif accepted is None or (block is HostBlock.NOT_READ and accepted == reading):
            accepted = reading
            block = HostBlock.DUPLICATE if await _open_row(conn, reading) else None
        elif block is not HostBlock.CHANGED and accepted != reading:
            block = HostBlock.CHANGED
        await conn.execute(
            "UPDATE resources SET host_id = %(read)s, accepted_host_id = %(accepted)s, "
            "host_block = %(block)s WHERE id = %(id)s AND (host_id, accepted_host_id, host_block) "
            "IS DISTINCT FROM (%(read)s::uuid, %(accepted)s::uuid, %(block)s::text)",
            {"read": reading, "accepted": accepted, "block": block, "id": row["id"]},
        )
        blocks.append(block)
    return blocks


async def accept_host_id(conn: AsyncConnection, row_id: UUID, host_id: UUID) -> UUID | None:
    """Open a row with the ID that its host reported last; return the cordoned row that gave it up.

    The caller has a transaction and must roll it back on an error.

    Raises:
        CategorizedError: ``CONFIGURATION_ERROR`` if the host did not report this ID last.
            ``CONFLICT`` if another row is open for the machine and not cordoned, or if
            the row still holds slots, or leaked domains that nobody inspected, of the machine that
            it was accepted with.
        psycopg.errors.UniqueViolation: Another transaction opened a row for this ID meanwhile.
    """
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT id, host_id, accepted_host_id, cordoned, leaked_domains FROM resources "
            "WHERE id = %s OR (accepted_host_id = %s AND host_block IS NULL) "
            "ORDER BY id FOR NO KEY UPDATE",
            (row_id, host_id),
        )
        rows = {row["id"]: row for row in await cur.fetchall()}
    row = rows.pop(row_id, None)
    if row is None or row["host_id"] != host_id:
        raise CategorizedError(
            "this is not the ID that KDIVE read last from the host; nothing was changed",
            category=ErrorCategory.CONFIGURATION_ERROR,
        )
    if row["accepted_host_id"] not in (None, host_id):
        # They would count on the new machine from now on, and no longer on the old one.
        holders = await slot_holders_of_rows(conn, [row_id])
        if holders:
            raise CategorizedError(
                "the resource still holds slots of the machine that it was accepted with; release "
                "its allocations first",
                category=ErrorCategory.CONFLICT,
                details={"held_slots": len(holders)},
            )
        if any(state != LeakedDomain.INSPECTED for state in row["leaked_domains"].values()):
            raise CategorizedError(
                "the resource still has leaked domains of the machine that it was accepted with; "
                "inspect them there and name them in inspected_domains first",
                category=ErrorCategory.CONFLICT,
            )
    holder = next(iter(rows.values()), None)
    if holder is not None:
        if not holder["cordoned"]:
            raise CategorizedError(
                "another resource takes the work of this machine; cordon it first",
                category=ErrorCategory.CONFLICT,
                details={"open_resource_id": str(holder["id"])},
            )
        await conn.execute(
            "UPDATE resources SET host_block = %s WHERE id = %s",
            (HostBlock.DUPLICATE, holder["id"]),
        )
    await conn.execute(
        "UPDATE resources SET accepted_host_id = %s, host_block = NULL WHERE id = %s",
        (host_id, row_id),
    )
    return None if holder is None else holder["id"]


async def _open_row(conn: AsyncConnection, host_id: UUID) -> UUID | None:
    cursor = await conn.execute(
        "SELECT id FROM resources WHERE accepted_host_id = %s AND host_block IS NULL", (host_id,)
    )
    row = await cursor.fetchone()
    return None if row is None else row[0]
