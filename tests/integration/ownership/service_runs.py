"""Run a fake server or reconciler process that changes a guest, kill it and prove its end (#3989).

The process is real, and it writes as the database role of its service. It makes one recorded call
that the test ends when it chooses, as in ``converted.py``.
"""

from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import psycopg
from pydantic import SecretStr

from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.fault_inject.work import FaultInjectWork
from kdive.services import effects
from kdive.services.effects import EffectOperation, EffectResult
from tests.integration.ownership.converted import Scene, _shared_inventory, kill_service
from tests.integration.ownership.workers import SPAWN
from tests.support.effects import BOOT_1, add_service_run

LOCAL = "fault-inject://here"


async def begin(
    conn: psycopg.AsyncConnection, system: UUID, credential: SecretStr
) -> effects.Effect:
    return await effects.begin_for_service(
        conn,
        uuid4(),
        system,
        domain_name(system),
        EffectOperation.DEBUG_DETACH,
        local_endpoint=LOCAL,
        credential=credential,
    )


async def detach(
    dsn: str,
    credential: SecretStr,
    system: UUID,
    work: FaultInjectWork,
    settle: Callable[[], Awaitable[None]],
) -> bool:
    """Record the change, make the call and finish; return whether the run settled it."""
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        change = await begin(conn, system, credential)
        await asyncio.to_thread(work.run, change.call, system, change.domain_name, ("debug",))
        return await effects.finish(
            conn, change, EffectResult.COMPLETED, settle, credential=credential
        )


async def nothing_to_settle() -> None:
    return None


def _child(
    dsn: str, credential: str, system: UUID, domains: Any, guests: Any, accepted: Any
) -> None:
    os.setsid()  # as systemd does for a service, so that a kill also ends what it started
    work = FaultInjectWork(_shared_inventory(domains, guests), accepted=accepted, delayed=True)
    asyncio.run(detach(dsn, SecretStr(credential), system, work, nothing_to_settle))


@dataclass
class ServiceProcess:
    """One start of a service, and the only one who may say that it ended."""

    child: Any
    run: UUID
    _witness: psycopg.AsyncConnection

    def kill(self) -> None:
        kill_service(self.child)

    async def witness_end(self) -> None:
        """Record the end of the run, but only of a process that is seen to be gone."""
        assert self.child.exitcode == -signal.SIGKILL, "the service was not killed"
        try:
            os.killpg(self.child.pid, 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError("a process of the service is still there")
        await self._witness.execute("SELECT record_service_end(%s)", (self.run,))


@asynccontextmanager
async def service_process(
    world: Scene,
    service: str,
    child_main: Callable[..., None] = _child,
    *extra: Any,
    boot_id: str = BOOT_1,
) -> AsyncGenerator[ServiceProcess]:
    """Start the service, on the boot that ``boot_id`` names, and wait until its call is running."""
    witness_dsn = world.dsn("kdive_lifecycle_witness")
    async with await psycopg.AsyncConnection.connect(witness_dsn, autocommit=True) as witness:
        run, credential = await add_service_run(witness, service, boot_id=boot_id)
        child = SPAWN.Process(
            target=child_main,
            args=(
                world.dsn(f"kdive_{service}"),
                credential.get_secret_value(),
                world.system,
                world.domains,
                world.guests,
                world.accepted,
                *extra,
            ),
        )
        child.start()
        try:
            await world.called()
            yield ServiceProcess(child, run, witness)
        finally:
            if child.is_alive():
                child.kill()
            child.join(10)
            child.close()
