"""A real stranded activation, recovered through ``ops.recover_stranded_activation`` (#3846).

ADR-0816 and ``docs/operating/runbooks/stranded-activation-recovery.md``. The break-glass carrier
frames the local functional cell on the authority frame with ``relocate=False``: the fixed
worker's System stays on the worker's daemon, so the Resource's ``relocated_authority_instance``
route (ADR-0752) sends its external boot to an authority that cannot find the domain.
:func:`recovered` strands one activation, settles it on both owners' evidence through the cell's
exposure, and proves that the worker's teardown reclaims the domain.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import LiteralString
from uuid import UUID

import psycopg

from kdive.mcp.responses import ToolResponse
from kdive.providers.shared.runtime_paths import domain_name_for
from scripts.coverage_campaign.contract import Cell
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack.authority_faults import ToolCall, activation_of
from tests.integration.live_stack.authority_lane import (
    AuthoritySystem,
    authority_inventory,
    worker_domains,
)
from tests.integration.live_stack.cleanup import disk_absent, domain_disks
from tests.integration.live_stack.scenario import ScenarioStop, domain_xml
from tests.integration.live_stack.spine import await_system_state, drain_job, ok, scalar
from tests.integration.live_stack.tool_cells import lane_image
from tests.live_vm.installed_local_authority_support import start_external_boot_activation

TOOL = "ops.recover_stranded_activation"
ID_KEY = "activation_id"
REASON = "coverage #3846"
# The contract question of the remote functional cells this reason blocks is #3859.
REMOTE_BLOCKED = (
    "ADR-0816: only local-libvirt carries the stranded observation, so a remote-libvirt settle "
    "refuses stranded_observation_unsupported, and no remote stranded fixture exists: a remote "
    "strand needs an authority route added to the Resource after its System was provisioned"
)
# Three 300 s leases of the stranding boot job, plus its retry backoff and claim latency.
STRAND_DEADLINE_S = 1800.0
SETTLE_DEADLINE_S = 900.0
POLL_S = 15.0
# Migration 0198's exhausted predicate on the database clock. Its retry-proof clause calls a
# function the harness login cannot execute; such a job makes settle answer job_live instead.
_EXHAUSTED: LiteralString = (
    "SELECT state IN ('succeeded', 'failed', 'canceled') OR (state = 'running' "
    "AND attempt >= max_attempts AND lease_expires_at < clock_timestamp()) "
    "FROM jobs WHERE id = %s"
)
_ACTIVATION_STATE: LiteralString = "SELECT state FROM external_boot_activations WHERE id = %s"
# Settle answers these while evidence or the stranding job is still settling (runbook).
_WAIT = frozenset({"observation_pending", "job_live"})

Clock = Callable[[], float]
Pause = Callable[[], Awaitable[None]]


def rejection_args(activation_id: str) -> dict[str, object]:
    """The ``observe`` call of a rejection cell; ``platform_admin`` is checked before the id."""
    return {ID_KEY: activation_id, "step": "observe", "reason": REASON}


def require_local(cell: Cell) -> None:
    """Stop a remote ``cell`` ``blocked``: the recovery is local-libvirt only (ADR-0816)."""
    if cell.provider != "local-libvirt":
        raise ScenarioStop(Outcome.BLOCKED, REMOTE_BLOCKED)


async def _pause() -> None:
    await asyncio.sleep(POLL_S)


async def _one(db_url: str, sql: LiteralString, value: str) -> object:
    async with await psycopg.AsyncConnection.connect(db_url) as conn:
        await conn.set_read_only(True)
        row = await (await conn.execute(sql, (value,))).fetchone()
    assert row is not None, f"no row for {value}"
    return row[0]


async def activation_state(db_url: str, activation_id: str) -> str:
    """The activation's state."""
    return str(await _one(db_url, _ACTIVATION_STATE, activation_id))


async def await_exhausted(
    db_url: str,
    job_id: str,
    *,
    deadline_s: float = STRAND_DEADLINE_S,
    clock: Clock = time.monotonic,
    pause: Pause = _pause,
) -> None:
    """Wait until the stranding boot job is terminal or has spent its attempts and lease."""
    deadline = clock() + deadline_s
    while not await _one(db_url, _EXHAUSTED, job_id):
        assert clock() < deadline, f"boot job {job_id} still held attempts after {deadline_s} s"
        await pause()


def _reason(env: ToolResponse) -> object:
    return (env.data or {}).get("reason")


async def settle(
    call: ToolCall,
    activation_id: str,
    *,
    deadline_s: float = SETTLE_DEADLINE_S,
    clock: Clock = time.monotonic,
    pause: Pause = _pause,
) -> tuple[ToolResponse, dict[str, int]]:
    """Observe, then settle until ``settled``; a ``job_live`` answer observes again (runbook)."""
    args: dict[str, object] = {"activation_id": activation_id, "reason": REASON}
    counts = {"observe": 0, "settle": 0}

    async def observe() -> None:
        env = await call(TOOL, {**args, "step": "observe"})
        assert env.status == "observation_requested", f"observe answered {_reason(env)}"
        counts["observe"] += 1

    await observe()
    deadline = clock() + deadline_s
    while True:
        env = await call(TOOL, {**args, "step": "settle"})
        counts["settle"] += 1
        if env.status == "settled":
            return env, counts
        reason = _reason(env)
        assert reason in _WAIT, f"settle refused the stranded activation: {reason}"
        assert clock() < deadline, f"settle still answered {reason} after {deadline_s} s"
        await pause()
        if reason == "job_live":
            await observe()


def _held(system_id: str) -> dict[str, bool]:
    """Whether each daemon holds the System's domain."""
    return {
        "worker": domain_name_for(UUID(system_id)) in worker_domains(),
        "authority": authority_inventory(system_id).system is not None,
    }


async def _stranded(system: AuthoritySystem, db_url: str, activation_id: str) -> dict[str, object]:
    """Require the ADR-0816 shape: ``preparing``, the worker's domain alone, release fenced."""
    state = await activation_state(db_url, activation_id)
    assert state == "preparing", f"the external boot did not strand: the activation is {state}"
    held = await asyncio.to_thread(_held, system.system_id)
    assert held == {"worker": True, "authority": False}, f"stranded domain held by {held}"
    denied = await scalar(system.op, "allocations.release", allocation_id=system.allocation_id)
    assert _reason(denied) == "external_boot_restricted", (
        f"release of the stranded allocation answered {denied.status} {_reason(denied)}"
    )
    return {"activation": state, "release": "external_boot_restricted", "domain": "worker"}


async def recovered(
    system: AuthoritySystem, db_url: str, call: ToolCall, *, kernel_tree: Path
) -> dict[str, object]:
    """Strand one external boot, settle it through ``call`` and prove the worker reclaims it."""
    system_id = system.system_id
    disks = domain_disks(await asyncio.to_thread(domain_xml, system_id))
    _name, entry = lane_image()
    activation = await start_external_boot_activation(
        system.op,
        system.ledger,
        project=system.project,
        system_id=system_id,
        label=system.config.ownership_prefix,
        require_kdump=True,
        guest_arch=entry.arch,
        kernel_tree=kernel_tree,
    )
    await await_exhausted(db_url, activation.activate_job_id)
    activation_id = await activation_of(db_url, activation.run_id)
    strand = await _stranded(system, db_url, activation_id)
    settled, counts = await settle(call, activation_id)
    assert (settled.data or {}).get("system_id") == system_id, "settled another System"
    ended = await activation_state(db_url, activation_id)
    assert ended == "abandoned", f"the settled activation is {ended}"
    args: dict[str, object] = {"system_id": system_id, "reason": REASON}
    teardown = ok(await call("ops.force_teardown", args), "force-teardown")
    if teardown.status != "torn_down":
        await drain_job(system.op, "force-teardown", teardown.object_id)
    await await_system_state(system.op, "force-teardown", system_id, "torn_down")
    held = await asyncio.to_thread(_held, system_id)
    assert held == {"worker": False, "authority": False}, f"domain left after teardown: {held}"
    surviving = [path for path in disks if not await asyncio.to_thread(disk_absent, path)]
    assert not surviving, f"owned disk(s) survived the worker teardown: {surviving}"
    return {
        "strand": strand,
        "settlement": {"status": "settled", **counts},
        "activation": ended,
        "system": "torn_down",
        "worker_domain": "absent",
        "authority_domain": "absent",
        "disks_absent": len(disks),
    }
