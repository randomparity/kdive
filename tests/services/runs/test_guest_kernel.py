"""Whether a Run's install still counts for the guest (#3942); the ownership tests run it whole."""

from __future__ import annotations

import asyncio

import psycopg
import pytest

from kdive.services.runs.guest_kernel import KernelRefusal, guest_unknown, kernel_refusal
from tests.reconciler.conftest import seed_run, seed_system
from tests.support.effects import hold_system, release_hold, save_install


def test_the_install_of_an_authority_system_always_counts(migrated_url: str) -> None:
    """The authority applies it later, so no change is recorded and the saved step decides."""

    async def drive() -> None:
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
            system = await seed_system(conn)
            runs = [await seed_run(conn, system) for _ in range(2)]
            for run in runs:
                await save_install(conn, run, for_authority=True)
            recorded = await seed_run(conn, system)
            await save_install(conn, recorded)
            for run in runs:
                assert await kernel_refusal(conn, run) is None
            await save_install(conn, second := await seed_run(conn, system))
            assert await kernel_refusal(conn, second) is None
            assert await kernel_refusal(conn, recorded) is KernelRefusal.OTHER_INSTALLED

    asyncio.run(drive())


@pytest.mark.parametrize(
    "operation", ["boot", "power_on", "power_off", "power_cycle", "power_reset"]
)
@pytest.mark.parametrize("result", ["unknown", "completed", "partial", "nothing"])
def test_only_an_unknown_boot_or_power_action_puts_the_install_in_doubt(
    migrated_url: str, operation: str, result: str
) -> None:
    """An install or boot of the Run and a power action of the System get the same answer."""

    async def drive() -> None:
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
            system = await seed_system(conn)
            await save_install(conn, run := await seed_run(conn, system))
            change, _ = await hold_system(conn, system, operation=operation)
            await release_hold(conn, change, result=result)
            expected = KernelRefusal.UNKNOWN if result == "unknown" else None
            assert await kernel_refusal(conn, run) is expected
            assert await guest_unknown(conn, system) is expected

    asyncio.run(drive())
