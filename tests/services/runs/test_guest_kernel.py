"""Whether a Run's install still counts for the guest (#3942); the ownership tests run it whole."""

from __future__ import annotations

import asyncio

import psycopg
import pytest

from kdive.services.effects import EffectOperation
from kdive.services.runs.guest_kernel import KernelRefusal, guest_unknown, kernel_refusal
from tests.reconciler.conftest import seed_run, seed_system
from tests.support.effects import end_owner, hold_system, release_hold, save_install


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


@pytest.mark.parametrize(
    ("changes", "refusal"),
    [
        ([], _DEBUG),
        ([("debug_continue", "completed")], _DEBUG),
        ([("debug_detach", "completed")], None),
        ([("debug_detach", "nothing")], _DEBUG),
        ([("debug_detach", "completed"), ("debug_attach", "completed")], _DEBUG),
        ([("power_off", "completed")], None),
        ([("boot", "completed")], None),
        ([("power_reset", "completed")], _DEBUG),
        ([("power_reset", "unknown")], _UNKNOWN),
        # An install without modules leaves the guest as gdb left it.
        ([("install", "completed")], _DEBUG),
        ([("install", "partial")], _DEBUG),
        ([("install", "completed"), ("boot", "completed")], None),
    ],
)
@pytest.mark.parametrize("lost", [True, False])
def test_a_gdb_that_was_lost_with_its_server_leaves_the_guest_unknown(
    migrated_url: str, changes: list[tuple[str, str]], refusal: KernelRefusal | None, lost: bool
) -> None:
    async def drive() -> None:
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
            system, other = await seed_system(conn), await seed_system(conn)
            await save_install(conn, run := await seed_run(conn, system))
            attach, server = await hold_system(conn, system, operation="debug_attach")
            await release_hold(conn, attach, result="completed")
            for operation, result in changes:
                change, _ = await hold_system(conn, system, operation=operation)
                await release_hold(conn, change, result=result)
            await conn.execute(
                "UPDATE effects SET service_run = %s WHERE service_run IS NOT NULL", (server,)
            )
            # The end of another gdb says nothing about this one.
            change, _ = await hold_system(conn, other, operation="debug_detach")
            await release_hold(conn, change, result="completed")
            await conn.execute(
                "UPDATE effects SET service_run = %s WHERE id = %s", (server, change)
            )
            change, stranger = await hold_system(conn, system, operation="debug_detach")
            await release_hold(conn, change, result="completed")
            await end_owner(conn, stranger)
            if lost:
                await end_owner(conn, server)
            expected = None if refusal is _DEBUG and not lost else refusal
            if expected is _DEBUG or all(operation != "install" for operation, _ in changes):
                assert await kernel_refusal(conn, run) is expected
            assert await guest_unknown(conn, system) is expected
            if expected is _DEBUG:
                assert await guest_unknown(conn, system, ends_process=True) is None

    asyncio.run(drive())


@pytest.mark.parametrize("operation", ["provision", "teardown"])
def test_a_new_or_removed_guest_settles_a_lost_gdb(migrated_url: str, operation: str) -> None:
    async def drive() -> None:
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
            system = await seed_system(conn)
            attach, server = await hold_system(conn, system, operation="debug_attach")
            await release_hold(conn, attach, result="completed")
            await end_owner(conn, server)
            assert await guest_unknown(conn, system) is _DEBUG
            change, _ = await hold_system(conn, system, operation=operation)
            await release_hold(conn, change, result="nothing")
            assert await guest_unknown(conn, system) is _DEBUG
            change, _ = await hold_system(conn, system, operation=operation)
            await release_hold(conn, change, result="completed")
            assert await guest_unknown(conn, system) is None

    asyncio.run(drive())


def test_a_lost_gdb_is_named_before_the_install_of_another_run(migrated_url: str) -> None:
    async def drive() -> None:
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
            system = await seed_system(conn)
            await save_install(conn, run := await seed_run(conn, system))
            attach, server = await hold_system(conn, system, operation="debug_attach")
            await release_hold(conn, attach, result="completed")
            await save_install(conn, await seed_run(conn, system))
            assert await kernel_refusal(conn, run) is KernelRefusal.OTHER_INSTALLED
            await end_owner(conn, server)
            assert await kernel_refusal(conn, run) is _DEBUG
            booting = await kernel_refusal(conn, run, ends_process=True)
            assert booting is KernelRefusal.OTHER_INSTALLED

    asyncio.run(drive())
