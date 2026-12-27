"""Whether a Run's install still counts for the guest (#3942); the ownership tests run it whole."""

from __future__ import annotations

import asyncio

import psycopg

from kdive.services.runs.guest_kernel import GuestKernel, KernelRefusal, guest_kernel
from tests.reconciler.conftest import seed_run, seed_system
from tests.support.effects import save_install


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
                assert await guest_kernel(conn, run) == GuestKernel(None, None)
            await save_install(conn, second := await seed_run(conn, system))
            assert (await guest_kernel(conn, second)).boot is None
            refused = (await guest_kernel(conn, recorded)).boot
            assert refused is KernelRefusal.OTHER_INSTALLED

    asyncio.run(drive())
