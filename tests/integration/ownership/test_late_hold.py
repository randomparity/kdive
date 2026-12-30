"""A hold that another owner saves after a handler's first check still stops its call (#3946).

The handler looks again under the System lock, ``services.effects.begin`` does, and the database
allows one unfinished change for a System. Any one of the three refuses the call here.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import ModuleType
from unittest.mock import patch
from uuid import UUID

import pytest
from psycopg import AsyncConnection

from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.handlers.artifacts import vmcore
from kdive.jobs.handlers.control import control, diagnostic_sysrq, force_crash
from kdive.jobs.handlers.runs import install
from tests.conftest import _RoleDsns
from tests.integration.ownership.converted import Scene, run_scene
from tests.reconciler.conftest import connect
from tests.support.effects import hold_system


@pytest.mark.parametrize(
    ("handler", "kind"),
    [
        (vmcore, JobKind.CAPTURE_VMCORE),
        (control, JobKind.POWER),
        (diagnostic_sysrq, JobKind.DIAGNOSTIC_SYSRQ),
        (force_crash, JobKind.FORCE_CRASH),
        (install, JobKind.INSTALL),
    ],
    ids=["capture", "power", "sysrq", "crash", "install"],
)
def test_a_hold_saved_after_the_first_check_stops_the_call(
    migrated_url: str, authority_role_dsns: _RoleDsns, handler: ModuleType, kind: JobKind
) -> None:
    original = handler.before_call
    held: list[UUID] = []

    @asynccontextmanager
    async def another_owner_comes_first(
        conn: AsyncConnection, job: Job, system_id: UUID
    ) -> AsyncGenerator[None]:
        async with await connect(migrated_url) as owner:
            await hold_system(owner, system_id)
        held.append(system_id)
        async with original(conn, job, system_id):
            yield

    async def drive(world: Scene) -> None:
        with patch.object(handler, "before_call", another_owner_comes_first):
            await world.work()
        assert held, "the handler did not get as far as its change"
        assert len(world.accepted) == 0, "the provider was called on a held System"
        # A job that was refused for the hold waits, and keeps its attempt.
        rows = await world.rows("SELECT state, attempt FROM jobs WHERE id = %s", world.job.id)
        assert rows == [{"state": "queued", "attempt": 0}]

    run_scene(migrated_url, authority_role_dsns, kind, drive)
