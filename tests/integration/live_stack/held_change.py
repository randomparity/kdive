"""``ops.force_release`` while a provider change of the System is unfinished (#4080, ADR 0902).

A forced release ends the lease at once. The host slot returns only after the change has ended and
the guest is gone. The cell opens a real change with ``systems.reprovision``. It then stops the
worker process that makes the change (SIGSTOP), so that the change stays open for as long as the
cell looks at it.
"""

from __future__ import annotations

import asyncio
import signal
import subprocess  # noqa: S404 - fixed argv, no shell  # nosec B404
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any, LiteralString
from uuid import UUID

import libvirt
import psycopg
from psycopg.rows import dict_row

from kdive.providers.shared.runtime_paths import domain_name_for
from kdive.reconciler.loop import DEFAULT_INTERVAL
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack.authority_faults import ToolCall
from tests.integration.live_stack.cleanup import capacity_in_use, domain_disks
from tests.integration.live_stack.orchestration_faults import (
    HOLD_PYTHON,
    require_direct,
    running_units,
    unit_identity,
)
from tests.integration.live_stack.scenario import ScenarioStop
from tests.integration.live_stack.spine import await_system_state, drain_job, ok, scalar
from tests.integration.live_stack.tool_cells import Guest
from tests.live_vm.installed_local_authority_support import (
    RunningJobClaim,
    running_job_claim,
    set_exact_worker_hold,
)

TOOL = "ops.force_release"
OPEN_S = 900.0  # a reprovision can wait this long for a worker, an image and the first boot
WATCH_S = 2 * DEFAULT_INTERVAL.total_seconds() + 15.0  # at least one whole reconciler pass
LEASE_MARGIN_S = 90.0
_GUARDED = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGTSTP)
_SAMPLE_S = 5.0
_POLL_S = 0.5

_CHANGES: LiteralString = (
    "SELECT operation, result, begun_at, closed_at FROM effects WHERE system_id = %s "
    "ORDER BY begun_at, id"
)
_LEASE: LiteralString = (
    "SELECT a.id::text AS id, a.state, a.active_ended_at, s.state AS system, "
    "(SELECT count(*) FROM jobs j WHERE j.kind = 'teardown' "
    " AND j.payload->>'system_id' = s.id::text) AS teardowns "
    "FROM allocations a JOIN systems s ON s.allocation_id = a.id WHERE s.id = %s"
)


async def _rows(db_url: str, query: LiteralString, system_id: str) -> list[dict[str, Any]]:
    async with await psycopg.AsyncConnection.connect(db_url) as conn:
        await conn.set_read_only(True)
        async with conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(query, (system_id,))
            return await cursor.fetchall()


# --- the worker stop ---------------------------------------------------------------------


def _process_state(pid: str) -> str:
    """The state letter of a process; ``T`` is stopped."""
    stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    return stat.rpartition(")")[2].split()[0]


def require_stoppable_workers() -> None:
    """Block before any change if no worker runs, one is still stopped, or none can be stopped."""
    if not running_units():
        raise ScenarioStop(Outcome.BLOCKED, "no worker slot is running")
    stopped = [unit for unit, (_, pid) in unit_identity().items() if _process_state(pid) == "T"]
    if stopped:
        raise ScenarioStop(
            Outcome.BLOCKED,
            f"{', '.join(stopped)} is stopped, perhaps by a killed run; continue it with "
            "`sudo systemctl kill --signal=SIGCONT <unit>`",
        )
    sudo = subprocess.run(  # noqa: S603,S607 - fixed argv  # nosec B603 B607
        ["sudo", "-n", "-l", HOLD_PYTHON], capture_output=True, timeout=30.0, check=False
    )
    if sudo.returncode != 0:
        raise ScenarioStop(Outcome.BLOCKED, f"sudo -n may not run {HOLD_PYTHON} (worker hold)")


@contextmanager
def undone(undo: Callable[[], object]) -> Generator[None]:
    """Run the body and then ``undo``, on every way out but a hard kill.

    ``undo`` has no ``await``, so a cancellation, which is also what Ctrl-C and a timeout become,
    cannot skip it. The other guarded signals would end or suspend the test at once; here they act
    like Ctrl-C.
    """
    before = {number: signal.getsignal(number) for number in _GUARDED}
    interrupt = before[signal.SIGINT]
    if not callable(interrupt):  # a shell starts a background job with SIGINT ignored
        interrupt = signal.default_int_handler
    try:
        for number in _GUARDED:
            signal.signal(number, interrupt)
        yield
    finally:
        try:
            for number in _GUARDED:  # a second signal must not interrupt the undoing
                signal.signal(number, signal.SIG_IGN)
        finally:
            try:
                undo()
            finally:
                for number, handler in before.items():
                    signal.signal(number, handler)


@contextmanager
def stopped_worker(claim: RunningJobClaim) -> Generator[None]:
    """Stop the process that holds ``claim``, and continue it at the end; see :func:`undone`."""
    with undone(partial(set_exact_worker_hold, claim, "continue")):
        set_exact_worker_hold(claim, "stop")
        yield


def watch_budget_s(claim: RunningJobClaim) -> float:
    """How long the worker may stay stopped: it must renew its lease afterwards."""
    left = (claim.lease_expires_at - claim.server_time).total_seconds() - LEASE_MARGIN_S
    if left <= WATCH_S:
        raise ScenarioStop(Outcome.FAILURE, f"only {left:.0f} s of the lease can be used")
    return left


# --- the observations --------------------------------------------------------------------


def domain_active(guest: Guest) -> bool:
    """Whether the provider's own libvirt runs the System's domain."""
    conn = guest.lane.connect()
    try:
        return bool(conn.lookupByName(domain_name_for(UUID(guest.system_id))).isActive())
    except libvirt.libvirtError as exc:
        if exc.get_error_code() != libvirt.VIR_ERR_NO_DOMAIN:
            raise
        return False
    finally:
        conn.close()


def _open(changes: list[dict[str, Any]], known: int) -> bool:
    """Whether the replacement's provision, the last of its two changes, is unfinished."""
    new = changes[known:]
    return [c["operation"] for c in new] == ["teardown", "provision"] and (
        new[0]["closed_at"] is not None and new[1]["closed_at"] is None
    )


async def _await_open(guest: Guest, db_url: str, job_id: str, known: int) -> RunningJobClaim:
    """Wait until the new guest runs and its provision is unfinished; return the job's claim."""
    deadline = time.monotonic() + OPEN_S
    while True:
        changes = await _rows(db_url, _CHANGES, guest.system_id)
        if _open(changes, known) and await asyncio.to_thread(domain_active, guest):
            return await running_job_claim(db_url, job_id)
        ended = len(changes) >= known + 2 and changes[known + 1]["closed_at"] is not None
        if ended or time.monotonic() >= deadline:
            raise ScenarioStop(Outcome.FAILURE, f"no unfinished provision was seen: {changes}")
        await asyncio.sleep(_POLL_S)


async def _assert_held(guest: Guest, db_url: str, known: int, in_use: int) -> dict[str, Any]:
    """The change is unfinished and nothing of the guest or its slot was given back."""
    assert _open(await _rows(db_url, _CHANGES, guest.system_id), known), "the change is not open"
    assert await capacity_in_use(guest.op) == in_use, "the slot returned before the change ended"
    assert await asyncio.to_thread(domain_active, guest), "the guest went before the change ended"
    (lease,) = await _rows(db_url, _LEASE, guest.system_id)
    assert lease["system"] == "reprovisioning", f"the System is {lease['system']}"
    assert lease["teardowns"] == 0, "a teardown was queued before the change ended"
    return lease


async def _await_teardown(guest: Guest, db_url: str, known: int, in_use: int) -> int:
    """Wait until the teardown has ended, with the slot in use until then; count the looks."""
    deadline = time.monotonic() + OPEN_S
    samples = 0
    while True:
        # The slot is read first: a teardown that ends between the two reads is not an early return.
        used = await capacity_in_use(guest.op)
        changes = await _rows(db_url, _CHANGES, guest.system_id)
        if len(changes) > known + 2 and changes[known + 2]["closed_at"] is not None:
            return samples
        assert used == in_use, "the slot returned before the teardown ended"
        if time.monotonic() >= deadline:
            raise ScenarioStop(Outcome.FAILURE, f"no finished teardown was seen: {changes}")
        samples += 1
        await asyncio.sleep(_POLL_S)


async def held_provision_release(
    guest: Guest, db_url: str, force_release: ToolCall, *, reason: str
) -> dict[str, object]:
    """Release ``guest``'s Allocation by force during an unfinished provision; see the module."""
    op, system_id = guest.op, guest.system_id
    known = len(await _rows(db_url, _CHANGES, system_id))
    in_use = await capacity_in_use(op)
    job_id = ok(
        await scalar(
            op,
            "systems.reprovision",
            system_id=system_id,
            profile=guest.lane.profile(f"{guest.project}-unread"),
        ),
        "reprovision",
    ).object_id
    await require_direct(db_url, job_id)
    claim = await _await_open(guest, db_url, job_id, known)
    disks = domain_disks(await asyncio.to_thread(guest.lane.xml, system_id))
    guest.owned.extend(path for path in disks if path not in guest.owned)

    started = time.monotonic()
    with stopped_worker(claim):
        async with asyncio.timeout(watch_budget_s(claim)):
            lease = await _assert_held(guest, db_url, known, in_use)
            assert lease["state"] == "active", f"the allocation was already {lease['state']}"
            env = await force_release(TOOL, {"allocation_id": lease["id"], "reason": reason})
            assert env.status == "released", f"force_release answered {env.status}: {env.data}"
            until = time.monotonic() + WATCH_S
            samples = 0
            while samples == 0 or time.monotonic() < until:
                lease = await _assert_held(guest, db_url, known, in_use)
                assert lease["state"] == "released", f"the allocation is {lease['state']}"
                assert lease["active_ended_at"] is not None, "the lease has no end"
                samples += 1
                await asyncio.sleep(_SAMPLE_S)
    stopped_s = round(time.monotonic() - started, 1)

    waited = await _await_teardown(guest, db_url, known, in_use)
    assert waited, "the teardown ended before the slot was read"
    await drain_job(op, "reprovision", job_id)
    await await_system_state(op, "forced release", system_id, "torn_down")
    provision, teardown = (await _rows(db_url, _CHANGES, system_id))[known + 1 :]
    assert (provision["operation"], provision["result"]) == ("provision", "completed"), provision
    assert (teardown["operation"], teardown["result"]) == ("teardown", "completed"), teardown
    assert teardown["begun_at"] > provision["closed_at"], "the teardown did not wait"
    assert not await asyncio.to_thread(domain_active, guest), "the guest is still running"
    after = await capacity_in_use(op)
    assert after == in_use - 1, f"{after} slots in use after the teardown, not {in_use - 1}"
    return {
        "allocation": lease["id"],
        "held_change": "provision",
        "allocation_while_held": "released",
        "in_use": [in_use, after],
        "samples_while_held": samples,
        "samples_until_teardown": waited,
        "worker_stopped_s": stopped_s,
        "system": "torn_down",
    }
