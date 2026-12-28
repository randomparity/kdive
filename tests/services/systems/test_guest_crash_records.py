"""The latest crash that was asked for and not seen is the one to look for (#3989)."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import kdive
from kdive.domain.capacity.state import SystemState, can_transition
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


_CAPTURES_RELY_ON_THIS = (
    "a vmcore capture takes a System that is still crashed for one with the same crash, so that it "
    "may be tried again (ADR 0902); if that can change, a capture must name its crash"
)


def test_only_a_seen_crash_makes_a_system_crashed() -> None:
    source = Path(kdive.__file__).parent
    writers = [
        str(path.relative_to(source))
        for path in source.rglob("*.py")
        for call in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "update_state"
        and any(ast.unparse(argument) == "SystemState.CRASHED" for argument in call.args)
    ]
    assert writers == ["services/systems/guest_crash.py"], _CAPTURES_RELY_ON_THIS


def test_no_state_leads_from_crashed_to_another_crash() -> None:
    reached, waiting = set[SystemState](), [SystemState.CRASHED]
    while waiting:
        current = waiting.pop()
        new = {state for state in SystemState if can_transition(current, state)} - reached
        reached |= new
        waiting += new
    ends = {SystemState.TEARING_DOWN, SystemState.TORN_DOWN, SystemState.FAILED}
    assert reached == ends, _CAPTURES_RELY_ON_THIS
