"""A crash watch on a fake guest stays with the boot it began in (#3989)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.operations.jobs import JobKind
from kdive.jobs.handlers.control import watch_for_crash
from kdive.jobs.payloads import Authorizing, WatchForCrashPayload
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.integration.conftest import open_pool
from tests.integration.ownership.resources import seed_system
from tests.support.worker_fence import enqueue_and_claim

_AUTH = Authorizing(principal="user-1", agent_session="s", project="proj")
_BANNER = b"[    0.000000] Linux version 6.9.0 (b@h) #1\n"
_PANIC = b"Kernel panic - not syncing: test\n"


@pytest.mark.parametrize(
    ("restart", "outcome"),
    [("no", "fired"), ("new-domain", "boot_ended"), ("same-domain", "boot_ended")],
)
def test_a_watch_reports_only_the_boot_it_began_in(
    migrated_url: str, restart: str, outcome: str
) -> None:
    """Every guest writes the crash, but only one writes it in the watched boot."""
    inventory = FaultInjectInventory()

    async def run() -> str | None:
        async with open_pool(migrated_url) as pool, pool.connection() as conn:
            system = await seed_system(pool)
            await conn.execute("UPDATE systems SET state = 'ready' WHERE id = %s", (system,))
            await conn.commit()
            name = domain_name(system)
            inventory.record(system, name)
            inventory.restart(name)
            inventory.change_guest(name, lambda guest: guest.wrote(_BANNER))

            async def meanwhile(_seconds: float) -> None:
                if restart == "new-domain":
                    inventory.restart(name)
                text = _PANIC if restart == "no" else _BANNER + _PANIC
                inventory.change_guest(name, lambda guest: guest.wrote(text))

            runtime = build_runtime(
                invocation=ProviderInvocation.synchronous(), inventory=inventory
            )
            payload = WatchForCrashPayload(system_id=str(system), deadline_s=30.0)
            job = await enqueue_and_claim(conn, JobKind.WATCH_FOR_CRASH, payload, _AUTH, "watch")
            with patch.object(watch_for_crash, "asyncio", SimpleNamespace(sleep=meanwhile)):
                return await watch_for_crash.watch_for_crash_handler(
                    conn,
                    job,
                    resolver=ProviderResolver({ResourceKind.FAULT_INJECT: runtime}),
                    secret_registry=SecretRegistry(),
                )

    verdict = json.loads(asyncio.run(run()) or "")
    assert verdict["outcome"] == outcome
    assert verdict["fired"] is (outcome == "fired")
