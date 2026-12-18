"""Prove the ``systems.force_unplug_device`` contract cells over HTTP (#3879, ADR-0828).

``live_stack``-marked (ADR-0722). One parameter per contract cell (2 configurations x 2
exposures x 5 kinds, provider ``service``), framed by
:func:`~tests.integration.live_stack.tool_cells.run_tool_cell`, which records each cell's
evidence and skips the configuration the stack does not serve.

The functional, authorization and project-isolation cells need a System on a provider that can
force an un-plug: each one registers its own ``fault-inject`` Resource in a fresh ``cov-<hex>``
project, provisions a System whose profile opts in to ``force_unplug_device`` (the functional
cell adds one that does not), and tears it down. The project keeps its budget and quota, and
a Resource that held an Allocation is cordoned rather than deleted. A stack that does not
compose the fault-inject provider records those cells ``blocked``. The authentication and
validation cells need no System and run on any stack. The tool under test is called in the
cell's exposure; the setup calls go direct. Provider behaviour is flipped through the Resource row's
``hotplug_behaviour`` capability, which the next operation's binding reads.

The functional cell proves, in order: (a) the denial without the profile opt-in names
``profile_opt_in``; (b) the denial for a contributor names ``admin_role``; (c) a graceful un-plug
under ``hang`` times out and leaves a ``failed`` row, which a forced un-plug then removes; (d)
under ``no_force`` the forced job fails ``control_failure`` / ``unplug_refused`` and the row
returns to its prior state; (e) the audit log holds the denial rows and the two enqueue rows.
``docs/operating/runbooks/live-testing.md`` covers the stack it needs.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from functools import partial
from typing import Any, cast
from uuid import uuid4

import psycopg
import pytest

from kdive.domain.errors import ErrorCategory
from kdive.mcp.dev_harness import OidcIssuer
from kdive.mcp.responses import ToolResponse
from kdive.security.audit import args_digest
from scripts.coverage_campaign.contract import Cell
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack.scenario import CellRun, ScenarioStop
from tests.integration.live_stack.spine import POLL_INTERVAL_S, ok
from tests.integration.live_stack.tool_cells import (
    Exposure,
    Grants,
    HttpCaller,
    Rejection,
    boundary_of,
    one,
    project_state,
    prove_rejection,
    run_tool_cell,
    tool_cells,
)

pytestmark = pytest.mark.live_stack

TOOL = "systems.force_unplug_device"
# The fault-inject provider advertises no guest architectures, so admission ignores the profile
# arch: it names the synthetic guest, not the host the stack runs on.
_PROFILE_BASE: dict[str, Any] = {
    "schema_version": 1,
    "arch": "x86_64",
    "vcpu": 2,
    "memory_mb": 1024,
    "disk_gb": 10,
    "boot_method": "direct-kernel",
    "kernel_source_ref": "force-unplug-cell",
}
_DEADLINE_S = 180.0
_TERMINAL = {"succeeded", "failed", "canceled"}
_STATES = {
    "systems": "SELECT state FROM systems WHERE id = ANY(%s::uuid[])",
    "allocations": "SELECT state FROM allocations WHERE id = ANY(%s::uuid[])",
}
_NOT_COMPOSED = (
    "the stack does not compose the fault-inject provider; set KDIVE_FAULT_INJECT=1 on the "
    "server, worker and reconciler"
)


def _profile(*, opt_in: bool) -> dict[str, Any]:
    ops = ["force_unplug_device"] if opt_in else []
    section = {"destructive_ops": ops, "capture_method": "host_dump"}
    return {**_PROFILE_BASE, "provider": {"fault-inject": section}}


def _grants(project: str, role: str) -> Grants:
    return Grants(f"{project}-{role}", (project,), {project: role})


class _Fixture:
    """One cell's fault-inject Resource, Allocations and Systems in its own project."""

    def __init__(self, caller: HttpCaller, db_url: str) -> None:
        self.caller = caller
        self.direct = HttpCaller("direct", caller.base_url, caller.issuer)
        self.db_url = db_url
        self.project = f"cov-{secrets.token_hex(4)}"
        self.operator = Grants(
            f"{self.project}-operator",
            (self.project,),
            {self.project: "admin"},
            ("platform_admin", "platform_operator"),
        )
        self.resource_id = ""
        self.allocations: list[str] = []
        self.systems: list[str] = []

    async def call(self, grants: Grants, tool: str, **args: object) -> ToolResponse:
        """A setup or observation call, always direct."""
        result = await self.direct.call(tool, args, self.direct.token(grants))
        assert isinstance(result, ToolResponse), f"{tool} answered a list"
        return result

    async def setup(self, tool: str, **args: object) -> ToolResponse:
        return ok(await self.call(self.operator, tool, **args), tool)

    async def force(self, role: str, system_id: str, device_id: str) -> ToolResponse:
        """The tool under test, in the cell's exposure.

        Only an admin finds it with ``tools.search``: the catalog hides an admin-gated tool from
        a contributor, whose call must still reach the gate and be denied there.
        """
        args = {"system_id": system_id, "device_id": device_id}
        token = self.caller.token(_grants(self.project, role))
        result = await self.caller.call(TOOL, args, token, discover=role == "admin")
        assert isinstance(result, ToolResponse), f"{TOOL} answered a list"
        return result

    async def register(self) -> None:
        """Fund the project and register its Resource; blocked when fault-inject is absent."""
        await self.setup("accounting.set_budget", project=self.project, limit_kcu="1000000")
        await self.setup(
            "accounting.set_quota",
            project=self.project,
            max_concurrent_allocations=4,
            max_concurrent_systems=4,
            max_pending_allocations=0,
        )
        registered = await self.call(
            self.operator,
            "resources.register",
            kind="fault-inject",
            name=f"fi-{self.project}",
            cost_class="local",
            vcpus=8,
            memory_mb=8192,
            concurrent_allocation_cap=4,
        )
        if registered.data.get("kind") == "fault-inject" and "available" in registered.data:
            raise ScenarioStop(Outcome.BLOCKED, _NOT_COMPOSED)
        self.resource_id = str(ok(registered, "resources.register").data["id"])

    async def settle(self, job_id: str) -> ToolResponse:
        """Poll ``jobs.wait`` until the job is terminal and return that envelope."""
        deadline = time.monotonic() + _DEADLINE_S
        while True:
            env = await self.call(self.operator, "jobs.wait", job_id=job_id, timeout_s=60.0)
            if env.status in _TERMINAL:
                return env
            assert time.monotonic() < deadline, f"job {job_id} stayed {env.status}"
            await asyncio.sleep(POLL_INTERVAL_S)

    async def succeed(self, env: ToolResponse, tool: str) -> None:
        assert env.status == "running", f"{tool} answered {env.status}: {env.model_dump()}"
        done = await self.settle(str(env.data["job_id"]))
        assert done.status == "succeeded", f"{tool} job ended {done.model_dump()}"

    async def provision(self, *, opt_in: bool) -> str:
        grant = await self.setup(
            "allocations.request",
            project=self.project,
            vcpus=2,
            memory_gb=1,
            disk_gb=10,
            resource={"mode": "id", "resource_id": self.resource_id},
        )
        self.allocations.append(grant.object_id)
        provisioned = await self.setup(
            "systems.provision", allocation_id=grant.object_id, profile=_profile(opt_in=opt_in)
        )
        system_id = str(provisioned.data["system_id"])
        self.systems.append(system_id)
        done = await self.settle(provisioned.object_id)
        assert done.status == "succeeded", f"provision ended {done.model_dump()}"
        return system_id

    async def sql(self, query: str, *params: object) -> list[tuple[Any, ...]]:
        async with await psycopg.AsyncConnection.connect(self.db_url, autocommit=True) as conn:
            cursor = await conn.execute(query.encode(), params)
            return await cursor.fetchall() if cursor.description else []

    async def behaviour(self, value: str | None) -> None:
        """Set or clear the Resource's ``hotplug_behaviour``; the next operation reads it."""
        patch = json.dumps({"hotplug_behaviour": value} if value else {})
        await self.sql(
            "UPDATE resources SET capabilities = (capabilities - 'hotplug_behaviour') || %s::jsonb "
            "WHERE id = %s",
            patch,
            self.resource_id,
        )

    async def audit(self, system_id: str) -> list[tuple[str, str, str]]:
        rows = await self.sql(
            "SELECT tool, transition, args_digest FROM audit_log WHERE object_id = %s "
            "AND tool = %s ORDER BY ts, id",
            system_id,
            TOOL,
        )
        return [(str(t), str(tr), str(d)) for t, tr, d in rows]

    async def devices(self, system_id: str) -> list[Mapping[str, Any]]:
        contributor = _grants(self.project, "contributor")
        env = await self.call(contributor, "systems.list_devices", system_id=system_id)
        rows = ok(env, "systems.list_devices").data["devices"]
        assert isinstance(rows, list)
        return [row for row in rows if isinstance(row, dict)]

    async def states(self, table: str, ids: list[str]) -> list[str]:
        rows = await self.sql(_STATES[table], ids)
        return sorted(str(row[0]) for row in rows)

    async def reclaimed(self, table: str, ids: list[str], state: str) -> None:
        deadline = time.monotonic() + _DEADLINE_S
        while (seen := await self.states(table, ids)) != [state] * len(ids):
            assert time.monotonic() < deadline, f"{table} {ids} stayed {seen}"
            await asyncio.sleep(POLL_INTERVAL_S)

    async def teardown(self) -> dict[str, object]:
        """Tear down every System, release every Allocation, deregister the Resource."""
        for system_id in reversed(self.systems):
            await self.call(self.operator, "systems.teardown", system_id=system_id)
        await self.reclaimed("systems", self.systems, "torn_down")
        for allocation_id in reversed(self.allocations):
            await self.call(self.operator, "allocations.release", allocation_id=allocation_id)
        await self.reclaimed("allocations", self.allocations, "released")
        disposition = None
        if self.resource_id:
            env = await self.setup("resources.deregister", resource_id=self.resource_id)
            disposition = env.data.get("disposition")
            assert disposition in ("deleted", "cordoned"), env.model_dump()
        owned = [*self.systems, *self.allocations, *([self.resource_id] if disposition else [])]
        return {
            "owned": owned,
            "systems": "torn_down",
            "allocations": "released",
            "resource": disposition,
            "budget_quota": "retained",
        }


@asynccontextmanager
async def _fixture(run: CellRun, caller: HttpCaller, db_url: str) -> AsyncGenerator[_Fixture]:
    """Register the Resource, yield, then prove ``cleanup`` once everything is reclaimed.

    A rejection cell's own ``cleanup`` (the unchanged snapshot around the call) is kept as
    ``call_cleanup``. After a failure the teardown is still attempted and recorded as evidence.
    """
    fixture = _Fixture(caller, db_url)
    try:
        await fixture.register()
        yield fixture
    except BaseException:
        try:
            attempt: dict[str, object] = await fixture.teardown()
        except Exception as exc:  # noqa: BLE001 - recorded; the scenario already failed
            attempt = {"error": type(exc).__name__}
        run.artifacts.append(run.writer.artifact({"cell": run.cell.id, "cleanup-attempt": attempt}))
        raise
    reclaimed = await fixture.teardown()
    run.prove("cleanup", {**reclaimed, "call_cleanup": run.assertions.get("cleanup")})


async def _plug(fx: _Fixture, system_id: str, kind: str) -> str:
    args: dict[str, object] = {"system_id": system_id, "kind": kind}
    if kind == "disk":
        args["size_gb"] = 1
    contributor = _grants(fx.project, "contributor")
    plugged = ok(await fx.call(contributor, "systems.plug_device", **args), "plug")
    await fx.succeed(plugged, "systems.plug_device")
    return str(plugged.object_id)


async def _unplug(fx: _Fixture, system_id: str, device_id: str) -> ToolResponse:
    contributor = _grants(fx.project, "contributor")
    args = {"system_id": system_id, "device_id": device_id}
    return ok(await fx.call(contributor, "systems.unplug_device", **args), "unplug")


async def _denials(fx: _Fixture, opted: str, plain: str, absent: str) -> None:
    # (a) denial without the profile opt-in: an admin is not enough.
    denied = await fx.force("admin", plain, absent)
    assert denied.error_category == "authorization_denied", denied.model_dump()
    assert denied.data["missing_checks"] == ["profile_opt_in"], denied.data
    # (b) denial for a contributor on the opted-in System: the role is missing, whatever the
    # device or state, so a made-up device id is denied rather than reported as not_found.
    outranked = await fx.force("contributor", opted, absent)
    assert outranked.error_category == "authorization_denied", outranked.model_dump()
    assert outranked.data["missing_checks"] == ["admin_role"], outranked.data


async def _forced_clears_hung(fx: _Fixture, opted: str) -> str:
    # (c) a graceful un-plug cannot clear a hung device; the forced one does.
    nic = await _plug(fx, opted, "nic")
    await fx.behaviour("hang")
    timed_out = await fx.settle(str((await _unplug(fx, opted, nic)).data["job_id"]))
    assert timed_out.status == "failed", timed_out.model_dump()
    assert [(d["device_id"], d["state"]) for d in await fx.devices(opted)] == [(nic, "failed")]
    forced = await fx.force("admin", opted, nic)
    assert forced.status == "running" and forced.data["forced"] is True, forced.model_dump()
    assert forced.data["state"] == "unplugging" and forced.data["kind"] == "nic"
    await fx.succeed(forced, TOOL)
    assert await fx.devices(opted) == [], "the forced un-plug left the ledger row"
    return nic


async def _refused_restores(fx: _Fixture, opted: str) -> str:
    # (d) a provider that refuses to force returns the row to where it started.
    await fx.behaviour(None)
    disk = await _plug(fx, opted, "disk")
    await fx.behaviour("no_force")
    refused = await fx.force("admin", opted, disk)
    assert refused.status == "running", refused.model_dump()
    failed = await fx.settle(str(refused.data["job_id"]))
    assert failed.status == "failed", failed.model_dump()
    assert failed.error_category == "control_failure", failed.model_dump()
    assert "unplug_refused" in failed.model_dump_json(), failed.model_dump()
    assert [(d["device_id"], d["state"]) for d in await fx.devices(opted)] == [(disk, "attached")]
    return disk


async def _assert_audit(fx: _Fixture, ids: dict[str, str]) -> None:
    # (e) the audit log holds each denial and each enqueue, with the documented arguments.
    opted, plain, absent, nic, disk = (ids[k] for k in ("opted", "plain", "absent", "nic", "disk"))

    def denial(system_id: str, missing: str) -> tuple[str, str, str]:
        args = {"system_id": system_id, "device_id": absent, "missing": [missing]}
        return (TOOL, "force_unplug_device:denied", args_digest(args))

    def enqueue(device_id: str, kind: str, from_state: str) -> tuple[str, str, str]:
        args = {"system_id": opted, "device_id": device_id, "kind": kind}
        return (TOOL, "force_unplug_device", args_digest({**args, "from_state": from_state}))

    assert await fx.audit(plain) == [denial(plain, "profile_opt_in")]
    assert await fx.audit(opted) == [
        denial(opted, "admin_role"),
        enqueue(nic, "nic", "failed"),
        enqueue(disk, "disk", "attached"),
    ]


async def _functional(run: CellRun, fx: _Fixture) -> None:
    opted = await fx.provision(opt_in=True)
    plain = await fx.provision(opt_in=False)
    contributor = _grants(fx.project, "contributor")
    got = one(await fx.call(contributor, "systems.get", system_id=opted))
    assert got.data["forced_unplug_devices"] == ["disk", "nic"], got.data
    absent = str(uuid4())
    await _denials(fx, opted, plain, absent)
    nic = await _forced_clears_hung(fx, opted)
    disk = await _refused_restores(fx, opted)
    ids = {"opted": opted, "plain": plain, "absent": absent, "nic": nic, "disk": disk}
    await _assert_audit(fx, ids)
    await fx.behaviour(None)
    await fx.succeed(await _unplug(fx, opted, disk), "systems.unplug_device")
    run.prove("effect", {"exposure": fx.caller.exposure, **ids, "forced_removed": "nic"})


def _rejection(boundary: str, project: str, system_id: str) -> Rejection:
    args = {"system_id": system_id, "device_id": str(uuid4())}
    if boundary == "validation":
        return Rejection({**args, "system_id": 7}, _grants(project, "admin"))
    if boundary == "authentication":
        return Rejection(args, _grants(project, "admin"))
    if boundary == "authorization":
        return Rejection(args, _grants(project, "contributor"))
    other = f"cov-{secrets.token_hex(4)}"
    twin = {**args, "system_id": str(uuid4())}
    stranger = _grants(other, "admin")
    return Rejection(args, stranger, frozenset({ErrorCategory.NOT_FOUND.value}), absent_twin=twin)


async def _on_system(run: CellRun, fx: _Fixture) -> None:
    """Authorization and project-isolation: aim at a ready opted-in fault-inject System."""
    opted = await fx.provision(opt_in=True)
    boundary = boundary_of(run.cell)
    snapshot = partial(project_state, fx.db_url, fx.project)
    rejection = _rejection(boundary, fx.project, opted)
    await prove_rejection(run, fx.caller, boundary, rejection, snapshot)


async def _scenario(run: CellRun, base_url: str, issuer: OidcIssuer, db_url: str) -> None:
    caller = HttpCaller(cast(Exposure, run.cell.exposure), base_url, issuer)
    boundary = run.cell.scenario_id.rsplit("/", 1)[1]
    if boundary in ("authentication", "validation"):
        # Both are refused before any System is read, so an empty project is the target.
        project = f"cov-{secrets.token_hex(4)}"
        snapshot = partial(project_state, db_url, project)
        rejection = _rejection(boundary, project, str(uuid4()))
        await prove_rejection(run, caller, boundary_of(run.cell), rejection, snapshot)
        return
    async with _fixture(run, caller, db_url) as fx:
        await (_functional(run, fx) if run.cell.kind == "functional" else _on_system(run, fx))


@pytest.mark.parametrize("cell", tool_cells((TOOL,)), ids=lambda cell: cell.id)
def test_force_unplug_tool_cell(cell: Cell) -> None:
    """Prove one configuration x exposure x kind cell of ``systems.force_unplug_device``."""
    run_tool_cell(cell, _scenario)
