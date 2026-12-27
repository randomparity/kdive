"""Requests and answers that the tests of the current install share (#3942)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from kdive.db.repositories import RUNS
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.operations.jobs import JobKind
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.debug.sessions.lifecycle import _attach_preconditions
from kdive.mcp.tools.lifecycle.runs.steps import boot_run, install_run
from kdive.mcp.tools.lifecycle.systems.admin import SystemAdminHandlers
from kdive.providers.fault_inject.guest import FakeGuest
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.security.authz.rbac import Role
from tests.integration.conftest import request_context
from tests.integration.ownership.converted import Scene, run_scene

type _Dsns = Callable[[str], str]

CTX = request_context(Role.CONTRIBUTOR)


def run_installed(url: str, dsns: _Dsns, drive: Callable[[Scene], Awaitable[None]]) -> None:
    run_scene(url, dsns, JobKind.INSTALL, drive)


def first(world: Scene) -> UUID:
    return UUID(world.job.payload["run_id"])


def guest(world: Scene) -> FakeGuest:
    return world.guests[domain_name(world.system)]


async def job_row(world: Scene, response: ToolResponse) -> dict[str, Any]:
    assert response.error_category is None, response
    (row,) = await world.rows("SELECT * FROM jobs WHERE id = %s", UUID(response.object_id))
    return row


async def request_boot(world: Scene, run: UUID, *, force: bool = False) -> ToolResponse:
    return await boot_run(world.pool, CTX, str(run), resolver=world.resolver(), force=force)


async def request_install(world: Scene, run: UUID) -> ToolResponse:
    return await install_run(world.pool, CTX, str(run), resolver=world.resolver())


async def request_reprovision(world: Scene) -> ToolResponse:
    """Ask for a new guest as a contributor does."""
    runtime = world.resolver().resolve(ResourceKind.FAULT_INJECT)
    handlers = SystemAdminHandlers(
        profile_policy=runtime.profile_policy,
        component_sources=runtime.support.component_sources,
        rootfs_validator=lambda _root: None,
        change_recovery=runtime.change_recovery,
    )
    (row,) = await world.rows(
        "SELECT provisioning_profile AS p FROM systems WHERE id = %s", world.system
    )
    return await handlers.reprovision_system(
        world.pool, CTX, system_id=str(world.system), profile=row["p"]
    )


async def attach(world: Scene, run: UUID) -> str | None:
    """Return why a debug session of the Run is refused, or ``None`` if it may start."""
    async with world.pool.connection() as conn:
        row = await RUNS.get(conn, run)
        assert row is not None
        answer = await _attach_preconditions(conn, row, "gdbstub")
    return str(answer.data["reason"]) if isinstance(answer, ToolResponse) else None
