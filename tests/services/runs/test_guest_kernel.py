"""Whether a Run's install still counts for the guest (#3942); the ownership tests run it whole."""

from __future__ import annotations

import asyncio

import psycopg
import pytest

from kdive.services.effects import EffectOperation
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
    "operation",
    ["boot", "power_on", "power_off", "power_cycle", "power_reset", "diagnostic_sysrq"],
)
@pytest.mark.parametrize("result", ["unknown", "completed", "partial", "nothing"])
def test_only_an_unknown_result_puts_the_install_in_doubt(
    migrated_url: str, operation: str, result: str
) -> None:
    """Each operation of the Run and of the System gets the same answer."""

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


_DEBUGGER = [operation.value for operation in EffectOperation if operation.startswith("debug_")]
_UNKNOWN, _DEBUG = KernelRefusal.UNKNOWN, KernelRefusal.UNKNOWN_DEBUGGER


@pytest.mark.parametrize(
    ("changes", "refusal", "when_the_process_ends"),
    [
        *(([(operation, "unknown")], _DEBUG, None) for operation in _DEBUGGER),
        ([("debug_step", "partial")], None, None),
        # Only a finished power-off or boot has ended the process.
        ([("debug_step", "unknown"), ("power_off", "completed")], None, None),
        ([("debug_step", "unknown"), ("boot", "completed")], None, None),
        ([("debug_step", "unknown"), ("power_off", "partial")], _DEBUG, None),
        ([("debug_step", "unknown"), ("boot", "partial")], _DEBUG, None),
        ([("debug_step", "unknown"), ("power_on", "completed")], _DEBUG, None),
        ([("debug_step", "unknown"), ("power_cycle", "completed")], _DEBUG, None),
        ([("debug_step", "unknown"), ("power_reset", "completed")], _DEBUG, None),
        ([("power_off", "completed"), ("debug_step", "unknown")], _DEBUG, None),
        # With both kinds the stricter rule counts, in either order.
        ([("debug_step", "unknown"), ("power_off", "unknown")], _UNKNOWN, _UNKNOWN),
        ([("power_reset", "unknown"), ("debug_step", "unknown")], _UNKNOWN, _UNKNOWN),
        ([("power_reset", "unknown"), ("power_off", "completed")], _UNKNOWN, _UNKNOWN),
    ],
)
def test_an_unknown_debugger_call_counts_until_the_process_of_the_guest_has_ended(
    migrated_url: str,
    changes: list[tuple[str, str]],
    refusal: KernelRefusal | None,
    when_the_process_ends: KernelRefusal | None,
) -> None:
    async def drive() -> None:
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
            system = await seed_system(conn)
            await save_install(conn, run := await seed_run(conn, system))
            for operation, result in changes:
                change, _ = await hold_system(conn, system, operation=operation)
                await release_hold(conn, change, result=result)
            assert await kernel_refusal(conn, run) is refusal
            assert await guest_unknown(conn, system) is refusal
            for answer in (
                await kernel_refusal(conn, run, ends_process=True),
                await guest_unknown(conn, system, ends_process=True),
            ):
                assert answer is when_the_process_ends

    asyncio.run(drive())
