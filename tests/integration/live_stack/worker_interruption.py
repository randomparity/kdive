"""``worker-interruption``: a worker that is paused and a worker that ends (#3117, #4077, ADR 0902).

1. The worker that provisions the System is stopped (SIGSTOP) during the first boot, until after
   the end of its lease. It could still change the System, so its change stays open and no other
   worker may take the job. It is then continued and finishes the job at its first attempt.
2. On the same System, the worker that adds an SSH key is killed while its change is open. A lock
   in the guest keeps the change open until then. When the end of the worker is recorded, the
   reconciler closes the change as ``partial``, and another worker adds the key.

Step 2 proves the recovery of a change whose hold ends with its worker. It does not prove the
recovery of a provision: a killed local provision holds its System until the host reboots (#3922).
The worker is killed so soon that its call may not have reached the guest yet. The lock makes sure
that it did not add the key in either case.
"""

from __future__ import annotations

import asyncio
import shlex
import sys
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, LiteralString

from kdive.jobs.handlers.connectivity.ssh_authorize import _LOCK
from kdive.mcp.dev_harness import OidcIssuer
from kdive.security.secrets.system_bootstrap_key import generate_keypair
from tests.integration.live_stack import build_use_recovery as fleet
from tests.integration.live_stack.held_change import (
    WATCH_S,
    require_stoppable_workers,
    stopped_worker,
    undone,
)
from tests.integration.live_stack.image_smoke import ssh, ssh_argv
from tests.integration.live_stack.orchestration_faults import (
    _domain,
    _fail,
    _finish,
    frame,
    in_flight,
    overlay_present,
    preconditions,
    require_direct,
    sampled,
    system_state,
    terminal_s,
)
from tests.integration.live_stack.resource_limits import Held, wait_terminal
from tests.integration.live_stack.scenario import CellRun, Endpoint, authorize_ssh
from tests.integration.live_stack.spine import ok, scalar
from tests.live_vm.installed_local_authority_support import RunningJobClaim

LOCK_S = 240  # the guest frees the lock after this time, whatever happens to the test
OPEN_S = 120.0
SCRIPT_S = 10.0  # longer than the interrupted script waits for the lock
CLAIM_S = 180.0  # a claim after the end of the lease, and the repeated change
_CONNECT_S = 30.0
_LOOK_EVERY_S = 1.0
_POLL_S = 0.05

_LOOK: LiteralString = (
    "SELECT j.state, j.attempt, j.worker_id, j.lease_expires_at, "
    "extract(epoch FROM j.lease_expires_at - clock_timestamp())::float8 AS lease_left_s, "
    "(e.id IS NOT NULL AND e.closed_at IS NULL) AS open, "
    "extract(epoch FROM coalesce(e.closed_at, clock_timestamp()) - e.begun_at)::float8 "
    " AS open_for_s, "
    "e.begun_at, e.closed_at, ARRAY(SELECT concat_ws(' ', c.operation, c.result, c.closed_by) "
    " FROM effects c WHERE c.job_id = j.id ORDER BY c.begun_at, c.id) AS changes "
    "FROM jobs j LEFT JOIN LATERAL (SELECT * FROM effects WHERE job_id = j.id "
    " ORDER BY begun_at DESC, id DESC LIMIT 1) e ON true WHERE j.id = %s"
)


@dataclass(frozen=True)
class Look:
    """One read of a job and its changes; what is not of the job is about the last change."""

    state: str
    attempt: int
    worker_id: str | None
    lease_expires_at: datetime | None
    lease_left_s: float | None
    open: bool
    open_for_s: float | None
    begun_at: datetime | None
    closed_at: datetime | None
    changes: list[str]

    def held_by(self, worker: str) -> bool:
        """Whether ``worker`` still holds the job at attempt 1 with its change unfinished."""
        return self.open and (self.state, self.attempt, self.worker_id) == ("running", 1, worker)


async def look(db_url: str, job_id: str) -> Look:
    (row,) = await fleet.rows(db_url, _LOOK, (job_id,))
    return Look(**row)


async def _until(
    what: str, limit_s: float, db_url: str, job_id: str, seen: Callable[[Look], bool]
) -> Look:
    deadline = time.monotonic() + limit_s
    while True:
        now = await look(db_url, job_id)
        if seen(now):
            return now
        if time.monotonic() >= deadline:
            raise _fail(f"{what} was not seen in {limit_s:.0f} s: {now}")
        await asyncio.sleep(_POLL_S)


# --- step 1: a paused worker -------------------------------------------------------------


async def _past_the_lease(db_url: str, job_id: str, worker: str) -> dict[str, object]:
    """Look at the held job until its lease has been over for at least one reconciler pass."""
    looks, deadline = 0, 0.0
    while True:
        now = await look(db_url, job_id)
        if not now.held_by(worker) or now.lease_left_s is None:
            raise _fail(f"the paused worker {worker} lost its job or its change ended: {now}")
        looks += 1
        if now.lease_left_s < -WATCH_S:
            return {"lease_over_for_s": round(-now.lease_left_s, 1), "looks": looks}
        deadline = deadline or time.monotonic() + max(now.lease_left_s, 0.0) + WATCH_S + 30.0
        if time.monotonic() >= deadline:
            raise _fail(f"the lease of the paused worker did not end: {now}")
        await asyncio.sleep(_LOOK_EVERY_S)


async def _paused_worker(
    held: Held, db_url: str, job_id: str, claim: RunningJobClaim, window_s: float
) -> dict[str, object]:
    """Pause the holder past its lease; nobody takes the job, and it ends at attempt 1."""
    assert held.sampler is not None
    with stopped_worker(claim):
        paused = await sampled(held, _past_the_lease(db_url, job_id, claim.worker_id))
    await wait_terminal(held.op, job_id, held.sampler, deadline_s=terminal_s(window_s))
    end = await look(db_url, job_id)
    if (end.state, end.attempt, end.worker_id) != ("succeeded", 1, claim.worker_id):
        raise _fail(f"the continued worker {claim.worker_id} did not finish the job: {end}")
    if end.changes != ["provision completed worker"]:
        raise _fail(f"the provision was not one completed change: {end.changes}")
    return {**paused, "worker": claim.worker_id, "attempt": end.attempt, "changes": end.changes}


# --- step 2: a worker that ends ----------------------------------------------------------


@asynccontextmanager
async def guest_lock(
    endpoint: Endpoint, key: Path
) -> AsyncGenerator[Callable[[], Awaitable[bool]]]:
    """Hold the lock of the key script in the guest; the yielded call frees it.

    That call answers whether the lock was held until then. The lock also ends with the connection,
    and after :data:`LOCK_S`.
    """
    command = (
        f"umask 077; exec 9>{_LOCK}; flock -w 5 9 || exit 1; echo locked; read -r -t {LOCK_S} _"
    )
    proc = await asyncio.create_subprocess_exec(
        *ssh_argv(endpoint, key, command),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert proc.stdin is not None and proc.stdout is not None
    stdin, stdout = proc.stdin, proc.stdout

    async def release() -> bool:
        if proc.returncode is not None:
            return False
        stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 10.0)
        except TimeoutError:
            proc.kill()
            await proc.wait()
        return True

    try:
        try:
            line = await asyncio.wait_for(stdout.readline(), _CONNECT_S)
        except TimeoutError:
            line = b"no answer"
        if line != b"locked\n":
            raise _fail(f"the lock in the guest was not taken: {line!r}")
        yield release
    finally:
        await release()


async def _key_count(endpoint: Endpoint, key: Path, public: str) -> int:
    """How often ``public`` is in root's key file."""
    command = f"grep -cxF -- {shlex.quote(public)} /root/.ssh/authorized_keys"
    found = await asyncio.to_thread(ssh, endpoint, key, command, deadline_s=60.0)
    if found.returncode not in (0, 1):
        raise _fail(f"the key file could not be read: grep exited {found.returncode}")
    return int(found.stdout)


def _require_reached(cut: Look, worker: str, record: str) -> None:
    """The fault point: the worker is dead, but nothing has noticed it yet."""
    if not cut.held_by(worker) or record == "terminated":
        raise _fail(
            f"fault point missed: the change was open for {cut.open_for_s} s, the record of the "
            f"killed worker is {record}, and the job is {cut}"
        )


def _require_proved_end(record: Mapping[str, Any], closed: Look) -> None:
    """The change was closed only after the end of its worker had been recorded."""
    ended = record["terminated_at"]
    if record["state"] != "terminated" or closed.closed_at is None or ended > closed.closed_at:
        raise _fail(f"the change was closed without a proved end of its worker: {record}, {closed}")


def _restart_fleet(seams: fleet.Seams, slots: int) -> None:
    """Start the fleet again; if that fails, the reason also names what failed before."""
    before = sys.exception()
    try:
        fleet.restart_fleet(seams, slots)
    except AssertionError as exc:
        raise _fail(f"the fleet did not start again: {exc}; failed before that: {before}") from exc


def _require_after_the_lease(waiting: Look, end: Look) -> None:
    """The repeated change began only after the lease of the killed worker, seen in ``waiting``."""
    lease, begun = waiting.lease_expires_at, end.begun_at
    if lease is None or begun is None or begun < lease:
        raise _fail(f"the change was repeated at {begun}, before the lease ended at {lease}")


async def _ended_worker(
    held: Held, db_url: str, tmp: Path, seams: fleet.Seams, slots: int
) -> dict[str, object]:
    """Kill the worker during a key change; its proved end lets another worker repeat it."""
    assert held.system_id is not None and held.sampler is not None
    endpoint, key = await authorize_ssh(held.op, held.system_id, tmp, "worker-interruption")
    own = (tmp / "id_ed25519.pub").read_text(encoding="utf-8").strip()
    _private, public = await asyncio.to_thread(generate_keypair)
    async with guest_lock(endpoint, key) as release:
        job_id = ok(
            await scalar(
                held.op, "systems.authorize_ssh_key", system_id=held.system_id, public_key=public
            ),
            "authorize",
        ).object_id
        worker = (
            await _until("an open key change", OPEN_S, db_url, job_id, lambda now: now.open)
        ).worker_id
        assert worker is not None
        unit = await fleet.worker_unit(seams, db_url, worker)
        # A killed slot starts again only after the whole fleet was stopped and recovered.
        with undone(partial(_restart_fleet, seams, slots)):
            await fleet.kill_worker(seams, unit)
            cut = await look(db_url, job_id)
            (record,) = await fleet.rows(db_url, fleet.INCARNATION, (worker,))
            _require_reached(cut, worker, str(record["state"]))
            # The witness records the end of the killed service run.
            await asyncio.to_thread(seams.lifecycle, "status")
            closing = _until(
                "the end of the change", WATCH_S, db_url, job_id, lambda now: not now.open
            )
            closed = await sampled(held, closing)
            if closed.changes != ["authorize_ssh_key partial recovery"]:
                raise _fail(f"recovery did not close the change as partial: {closed}")
            (record,) = await fleet.rows(db_url, fleet.INCARNATION, (worker,))
            _require_proved_end(record, closed)
            await asyncio.sleep(SCRIPT_S)
            waiting = await look(db_url, job_id)
            if (waiting.state, waiting.attempt, waiting.worker_id) != ("running", 1, worker):
                raise _fail(f"the job was taken before the lease of {worker} ended: {waiting}")
            if await _key_count(endpoint, key, public) or not await release():
                raise _fail("the guest lock did not keep the interrupted change from the key file")
            limit = max(closed.lease_left_s or 0.0, 0.0) + CLAIM_S
            await wait_terminal(held.op, job_id, held.sampler, deadline_s=limit)
            end = await look(db_url, job_id)
    if (end.state, end.attempt) != ("succeeded", 2) or end.worker_id in (None, worker):
        raise _fail(f"no other worker finished the job of {worker} at attempt 2: {end}")
    if end.changes != [*closed.changes, "authorize_ssh_key completed worker"]:
        raise _fail(f"the repeated change was not one completed change: {end.changes}")
    _require_after_the_lease(waiting, end)
    counts = [await _key_count(endpoint, key, line) for line in (public, own)]
    if counts != [1, 1]:
        raise _fail(f"the new key and the earlier key are in the file {counts} times, not once")
    return {
        "killed": worker,
        "change_open_at_the_kill_s": cut.open_for_s,
        "worker": end.worker_id,
        "attempt": end.attempt,
        "changes": end.changes,
        "key_count": counts,
    }


# --- the scenario ------------------------------------------------------------------------


async def _require_same_guest(held: Held, uuid: str, after: str) -> None:
    """The System is ready on the domain and overlay that the provision made."""
    assert held.system_id is not None
    state = await system_state(held.op, held.system_id)
    active, now = await asyncio.to_thread(_domain, held.provider, held.system_id)
    if state != "ready":
        raise _fail(f"after the {after} worker the System is {state}, not ready")
    if not active or now != uuid:
        raise _fail(f"after the {after} worker the domain is {now}, active {active}, not {uuid}")
    if not await overlay_present(held):
        raise _fail(f"after the {after} worker the overlay of the domain is gone")


async def worker_interruption(
    run: CellRun, base_url: str, issuer: OidcIssuer, db_url: str, *, tmp: Path, remote: bool
) -> None:
    """Pause the worker of a provision, then kill the worker of a key change; see the module."""
    preconditions(base_url, postgres=False)
    require_stoppable_workers()
    seams = fleet.Seams()
    slots = await asyncio.to_thread(fleet.replaceable_slots, seams)

    async def body(held: Held, profile: dict[str, object], window_s: float) -> None:
        job_id = await held.provision(profile)
        await require_direct(db_url, job_id)
        claim, uuid = await in_flight(held, db_url, job_id, window_s)
        paused = await _paused_worker(held, db_url, job_id, claim, window_s)
        await _require_same_guest(held, uuid, "paused")
        ended = await _ended_worker(held, db_url, tmp, seams, slots)
        await _require_same_guest(held, uuid, "ended")
        run.prove("worker-interruption", {"paused": paused, "ended": ended, "domain_uuid": uuid})
        await _finish(held, job_id)

    await frame(run, base_url, issuer, db_url, remote=remote, body=body)
