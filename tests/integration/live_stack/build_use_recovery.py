"""Leave a build-use row of an older version for the recovery tool cells (#3111, #3942).

Before migration 0220 an install wrote a row to keep its reusable build, and a worker that died
during the install left it behind. No install writes one now, so :func:`on_stranded_pin` writes it:
it provisions the lane image under a frame of its own, installs the verified ``longterm`` fixture,
and names the live worker of that install as the holder. The body then sees a live holder with a
pin; its :meth:`Stranded.kill` kills the holder's worker unit and has the lifecycle witness publish
the incarnation's durable termination, the only fact ``ops.recover_build_use`` accepts as death
evidence. The frame always restores the worker fleet and leaves no pin behind.
"""

from __future__ import annotations

import asyncio
import os
import platform
import re
import subprocess  # noqa: S404 - fixed argv, no shell  # nosec B404
import time
import xml.etree.ElementTree as ET  # noqa: S405 - the worker's own domain XML  # nosec B405
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, LiteralString

import psycopg
from psycopg.rows import dict_row

from kdive.mcp.dev_harness import LiveStackClient, OidcIssuer
from kdive.processes.lifecycle.systemd.systemd_worker_contract import (
    LifecycleResponse,
    SlotPhase,
)
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack.deep_lifecycle import FIXTURE_ROOT_ENV, load_fixture
from tests.integration.live_stack.scenario import CellRun, ScenarioStop, provision_catalog
from tests.integration.live_stack.spine import (
    build_and_upload_kernel,
    build_profile,
    drain_job,
    ok,
    scalar,
)
from tests.integration.live_stack.tool_cells import lane_for

_ROOT = Path(__file__).resolve().parents[3]
_LIFECYCLE = _ROOT / "scripts" / "live-stack" / "worker-lifecycle.sh"
_BASELINE = "longterm"
_WORKER_UNIT = re.compile(r"kdive-live-worker@[1-8]\.service")
_DEATH_DEADLINE_S = 30.0

Rows = list[dict[str, Any]]


async def rows(db_url: str, query: LiteralString, params: Sequence[object] = ()) -> Rows:
    """``query``'s rows from a read-only session on the evidence database."""
    async with await psycopg.AsyncConnection.connect(db_url) as conn:
        await conn.set_read_only(True)
        async with conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(query, params)
            return list(await cursor.fetchall())


PINS: LiteralString = (
    "SELECT use_id, investigation_id, generation, job_id, attempt, holder_worker_id, created_at "
    "FROM investigation_build_uses WHERE investigation_id = ANY(%s::uuid[]) "
    "ORDER BY created_at, use_id"
)
ALL_PINS: LiteralString = "SELECT * FROM investigation_build_uses ORDER BY created_at, use_id"
INCARNATION: LiteralString = (
    "SELECT incarnation, state, outcome, authority_kind, authority_binding, terminated_at "
    "FROM worker_incarnations WHERE incarnation = %s"
)
_LEAVE_PIN: LiteralString = (
    "INSERT INTO investigation_build_uses (use_id, investigation_id, generation, job_id, attempt, "
    "holder_worker_id, lease_expires_at) SELECT gen_random_uuid(), r.investigation_id, "
    "b.generation, j.id, j.attempt, e.worker, now() FROM jobs j "
    "JOIN effects e ON e.job_id = j.id JOIN runs r ON r.id::text = j.payload->>'run_id' "
    "JOIN investigation_builds b ON b.investigation_id = r.investigation_id "
    "AND b.build_ref = r.build_ref WHERE j.id = %s"
)


def _sudo(*argv: str) -> None:
    result = subprocess.run(  # noqa: S603,S607 - fixed argv  # nosec B603 B607
        ["sudo", "-n", *argv], capture_output=True, text=True, timeout=60.0, check=False
    )
    if result.returncode != 0:
        raise ScenarioStop(
            Outcome.BLOCKED,
            f"sudo -n {' '.join(argv[:2])} exited {result.returncode}: {result.stderr[-300:]}; "
            "the recovery cells need passwordless sudo for systemctl on the worker units",
        )


def _lifecycle(*argv: str) -> LifecycleResponse:
    result = subprocess.run(  # noqa: S603 - fixed argv  # nosec B603
        [str(_LIFECYCLE), *argv],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        timeout=300.0,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    try:
        response = LifecycleResponse.model_validate_json(result.stdout.strip())
    except ValueError:
        raise AssertionError(
            f"worker-lifecycle.sh {' '.join(argv)} exited {result.returncode} without a response "
            f"frame: {result.stderr[-500:]}"
        ) from None
    assert response.ok, f"worker-lifecycle.sh {' '.join(argv)}: {response.model_dump_json()}"
    return response


def _active_state(unit: str) -> str:
    result = subprocess.run(  # noqa: S603,S607 - fixed argv  # nosec B603 B607
        ["systemctl", "show", "--property=ActiveState", "--value", unit],
        capture_output=True,
        text=True,
        timeout=30.0,
        check=True,
    )
    return result.stdout.strip()


async def _leave_pin(db_url: str, job_id: str) -> None:
    """Write the row that the finished install ``job_id`` would have left in an older version."""
    async with await psycopg.AsyncConnection.connect(db_url) as conn:
        written = await conn.execute(_LEAVE_PIN, (job_id,))
        assert written.rowcount == 1, f"install job {job_id} has {written.rowcount} changes"


@dataclass(frozen=True)
class Seams:
    """The host and database effects a stranded pin needs; tests replace them."""

    sudo: Callable[..., None] = _sudo
    lifecycle: Callable[..., LifecycleResponse] = _lifecycle
    active_state: Callable[[str], str] = _active_state
    rows: Callable[[str, LiteralString, Sequence[object]], Awaitable[Rows]] = rows
    leave_pin: Callable[[str, str], Awaitable[None]] = _leave_pin
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


async def worker_unit(seams: Seams, db_url: str, worker: str) -> str:
    """The fixed systemd unit that runs ``worker``."""
    found = await seams.rows(db_url, INCARNATION, (worker,))
    unit = str(found[0]["authority_binding"]["unit"]) if found else ""
    # The unit name reaches `sudo systemctl`: only the eight fixed worker units qualify.
    assert _WORKER_UNIT.fullmatch(unit), f"holder {worker} has no worker unit"
    return unit


async def kill_worker(seams: Seams, unit: str) -> None:
    """Kill every process of ``unit`` and wait until systemd has seen it end."""
    seams.sudo("systemctl", "kill", "--signal=SIGKILL", unit)
    deadline = time.monotonic() + _DEATH_DEADLINE_S
    while (state := seams.active_state(unit)) not in {"failed", "inactive"}:
        assert time.monotonic() < deadline, f"{unit} still {state} after SIGKILL"
        await seams.sleep(0.2)


def replaceable_slots(seams: Seams) -> int:
    """How many slots are started; block unless all are and their units can be killed."""
    seams.sudo("systemctl", "--version")
    response = seams.lifecycle("status")
    slots, known = started_slots(response), len(response.slots)
    if not slots or slots != known:
        raise ScenarioStop(Outcome.BLOCKED, f"{slots} of {known} worker slots are started")
    return slots


def restart_fleet(seams: Seams, slots: int) -> None:
    """Replace the fleet after a kill; only ``recover`` resets the ``failed`` unit's identity."""
    try:
        for operation in ("stop", "recover"):
            seams.lifecycle(operation)
    finally:
        response = seams.lifecycle("start", str(slots))
    assert started_slots(response) == slots, f"fleet restart: {response.model_dump_json()}"


@dataclass
class Stranded:
    """A pin whose holder is alive until :meth:`kill`."""

    db_url: str
    project: str
    pin: dict[str, Any]
    unit: str
    seams: Seams
    killed: bool = False

    @property
    def holder(self) -> str:
        return str(self.pin["holder_worker_id"])

    async def incarnation(self) -> dict[str, Any]:
        found = await self.seams.rows(self.db_url, INCARNATION, (self.holder,))
        assert len(found) == 1, f"holder {self.holder} has {len(found)} incarnation rows"
        return found[0]

    async def kill(self) -> dict[str, Any]:
        """Kill the holder and have the lifecycle witness publish its termination."""
        self.killed = True
        await kill_worker(self.seams, self.unit)
        await asyncio.to_thread(self.seams.lifecycle, "status")
        incarnation = await self.incarnation()
        assert incarnation["state"] == "terminated" and incarnation["outcome"], (
            f"the witness published no termination for {self.holder}: {incarnation}"
        )
        return incarnation


StrandedBody = Callable[[Stranded], Awaitable[dict[str, object]]]


def _fixture() -> tuple[Path, dict[str, Any]]:
    root = os.environ.get(FIXTURE_ROOT_ENV)
    if not root:
        raise ScenarioStop(
            Outcome.BLOCKED, f"{FIXTURE_ROOT_ENV} unset; build the {_BASELINE} fixture"
        )
    try:
        return load_fixture(Path(root), _BASELINE, platform.machine())
    except ValueError as exc:
        raise ScenarioStop(Outcome.BLOCKED, f"{_BASELINE} fixture: {exc}") from None


def started_slots(response: LifecycleResponse) -> int:
    """How many slots of the fleet run a started worker."""
    return sum(slot.phase is SlotPhase.STARTED for slot in response.slots)


async def strand(
    db_url: str, project: str, investigation: str, job_id: str, seams: Seams
) -> Stranded:
    """Leave a pin of the finished install ``job_id``, held by the live worker that ran it."""
    await seams.leave_pin(db_url, job_id)
    (pin,) = await seams.rows(db_url, PINS, ([investigation],))
    unit = await worker_unit(seams, db_url, pin["holder_worker_id"])
    return Stranded(db_url, project, pin, unit, seams)


async def restore(
    seams: Seams,
    stranded: Stranded,
    *,
    recover: Callable[[Stranded], Awaitable[None]],
    investigation: str,
    slots: int,
) -> None:
    """Clear the pin that the body left and replace the fleet, whose holder is dead by then.

    A pin can be recovered only after its holder's death, so a holder that the body left alive is
    killed first. The fleet is stopped, recovered (only ``recover`` resets the killed unit's
    ``failed`` identity) and started again even when the pin could not be cleared.
    """
    try:
        if await seams.rows(stranded.db_url, PINS, ([investigation],)):
            if not stranded.killed:
                await stranded.kill()
            incarnation = await stranded.incarnation()
            assert incarnation["state"] == "terminated", (
                f"pin {stranded.pin['use_id']} of {stranded.holder} is orphaned and its "
                f"holder is {incarnation['state']}; recover it with ops.recover_build_use "
                "once the lifecycle witness publishes the termination"
            )
            await recover(stranded)
    finally:
        await asyncio.to_thread(restart_fleet, seams, slots)
    left = await seams.rows(stranded.db_url, PINS, ([investigation],))
    assert not left, f"{len(left)} pin(s) left"


async def on_stranded_pin(
    run: CellRun,
    base_url: str,
    issuer: OidcIssuer,
    db_url: str,
    *,
    project: str,
    body: StrandedBody,
    recover: Callable[[Stranded], Awaitable[None]],
    seams: Seams | None = None,
) -> None:
    """Leave a pin in ``project``, prove ``effect`` with ``body``, then prove the cleanup.

    ``recover`` recovers a killed holder's pin through ``ops.recover_build_use`` when the body
    did not; it is cleanup, not evidence.

    The System frame runs under its own :class:`CellRun`, so the guest it observes never enters
    this service cell's context; its cleanup proof becomes this cell's ``cleanup``.
    """
    seams = seams or Seams()
    tree, manifest = _fixture()
    slots = await asyncio.to_thread(replaceable_slots, seams)
    frame = CellRun(run.cell, run.writer)
    lane = lane_for(run.cell)

    async def framed(op: LiveStackClient, system_id: str, owned: list[str]) -> None:
        investigation = ok(
            await scalar(op, "investigations.open", project=project, title="build-use recovery"),
            "open",
        ).object_id
        run_id = ok(
            await scalar(
                op,
                "runs.create",
                investigation_id=investigation,
                system_id=system_id,
                build_profile=build_profile(manifest["arch"]),
            ),
            "create-run",
        ).object_id
        stranded: Stranded | None = None
        try:
            await build_and_upload_kernel(
                op,
                run_id=run_id,
                arch=manifest["arch"],
                kernel_tree=tree,
                with_vmlinux=False,
                require_network=True,
                root_fs="ext4",
            )
            job_id = ok(await scalar(op, "runs.install", run_id=run_id), "install").object_id
            await drain_job(op, "install", job_id)
            kernel = ET.fromstring(lane.xml(system_id)).findtext("./os/kernel")  # noqa: S314  # nosec B314
            owned.extend([kernel] if kernel else [])
            stranded = await strand(db_url, project, investigation, job_id, seams)
            observed = await body(stranded)
        finally:
            if stranded is not None:
                await restore(
                    seams, stranded, recover=recover, investigation=investigation, slots=slots
                )
            closed = await scalar(
                op, "investigations.close", investigation_id=investigation, summary="recovered"
            )
            assert closed.status == "closed", f"investigation not closed: {closed.status}"
        run.prove("effect", {"exposure": run.cell.exposure, **observed})

    try:
        await lane.frame(
            frame,
            base_url,
            issuer,
            db_url,
            project=project,
            body=framed,
            provision=provision_catalog,
        )
    finally:
        run.artifacts.extend(frame.artifacts)
    run.assertions["cleanup"] = frame.assertions["cleanup"]
