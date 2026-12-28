"""The latest crash that was asked for and not seen is the one to look for (#3989)."""

from __future__ import annotations

import asyncio

from kdive.domain.capacity.state import SystemState
from kdive.services.systems.guest_crash import last_request
from tests.reconciler.conftest import connect, seed_system
from tests.support.effects import save_crash_request


def test_the_last_unseen_request_is_found(migrated_url: str) -> None:
    async def drive() -> None:
        async with await connect(migrated_url) as conn:
            system = await seed_system(conn, system_state=SystemState.CRASHING)
            assert await last_request(conn, system) is None
            first = await save_crash_request(conn, system, "first")
            second = await save_crash_request(conn, system, "second")
            other = await seed_system(conn, system_state=SystemState.CRASHING)
            await save_crash_request(conn, other, "other")
            found = await last_request(conn, system)
            assert found is not None and (found.id, found.mark) == (second, "second")
            await conn.execute("UPDATE guest_crashes SET seen_at = now() WHERE id = %s", (second,))
            found = await last_request(conn, system)
            assert found is not None and found.id == first

    asyncio.run(drive())
