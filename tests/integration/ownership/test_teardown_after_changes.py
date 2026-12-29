"""A guest is removed once, and its slot reused, only after an interrupted change (#3945).

#3933 asks for a teardown after each retained operation of cases 3 to 8. Snapshots, devices,
traffic capture, drgn-live and ``resume`` record nothing yet (#3951).
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import pytest

from kdive.artifacts.storage import ArtifactWriteRequest, StoredArtifact
from kdive.domain.capacity.state import RunState
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.operations.jobs import JobKind, dispatch_lane_for_kind
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.store.objectstore import ObjectStore
from tests.integration.ownership.converted import Scene, recorded
from tests.integration.ownership.current_install import job_row, request_reprovision
from tests.integration.ownership.evidence import require_object
from tests.integration.ownership.guests import Guests
from tests.integration.ownership.interrupted import (
    BOOT,
    CAPTURE,
    CRASH,
    DEBUGGER,
    DETACH,
    INSTALL,
    KEY,
    POWER,
    RETAINED,
    Change,
    Dsns,
    each,
    end_call,
    expire_lease,
    install_refused,
    killed_during,
    lose_result,
    open_change,
    run_change,
)
from tests.integration.ownership.resources import Bucket
from tests.integration.ownership.slots import Slot
from tests.reconciler.conftest import seed_run

_REPORT = b"what the Run saved"
# The end of these calls is all that their job needs, so it succeeds.
_KNOWN_BY_ITS_CALL = [*POWER, CRASH]


@dataclass(frozen=True)
class _Saved:
    """An artifact of a Run on the System, in the bucket that workers and reconciler clean."""

    run: UUID
    store: ObjectStore
    stored: StoredArtifact

    @classmethod
    async def on(cls, world: Scene, bucket: Bucket) -> _Saved:
        world.bucket = store = bucket.open()
        run = await seed_run(world.owner, world.system, run_state=RunState.SUCCEEDED)
        stored = store.put_artifact(
            ArtifactWriteRequest(
                tenant="local",
                owner_kind="runs",
                owner_id=str(run),
                name="report",
                data=_REPORT,
                sensitivity=Sensitivity.REDACTED,
                retention_class="report",
            )
        )
        await world.owner.execute(
            "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
            "retention_class) VALUES ('runs', %s, %s, %s, 'redacted', 'report')",
            (run, stored.key, stored.etag),
        )
        return cls(run, store, stored)

    async def remains(self, world: Scene) -> None:
        rows = await world.rows("SELECT object_key FROM artifacts WHERE owner_id = %s", self.run)
        assert rows == [{"object_key": self.stored.key}]
        require_object(self.store, self.stored, _REPORT)


async def _waits(world: Scene, slot: Slot, change: Change, teardown: str) -> None:
    """Expect that neither a reconciler pass nor a worker begins the teardown."""
    await world.reconcile()
    assert await world.work() is None, "a job began while the System was held"
    await open_change(world, change)
    (job,) = await world.rows("SELECT state, attempt FROM jobs WHERE id = %s", UUID(teardown))
    assert job == {"state": "queued", "attempt": 0}
    assert dict(world.domains) == {domain_name(world.system): world.system}
    await slot.retained()


async def _removed_once(
    world: Scene,
    slot: Slot,
    change: Change,
    result: str,
    teardown: str,
    saved: _Saved,
    *,
    then: list[tuple[str, str]],
    job: str,
) -> None:
    """Let the workers do what is left; expect one destroy, and no other change but ``then``."""
    await slot.retained()
    for _ in range(2):  # the interrupted job, if it did not end yet, and the teardown
        await world.work()
    await world.reconcile()
    assert await world.work() is None, "work was left after the teardown"
    done = [*change.before, (change.call.value, result), *then, ("teardown", "completed")]
    assert await recorded(world) == done
    destroys = [w for w in world.accepted.values() if w.change.operation == "teardown"]
    assert len(destroys) == 1
    assert dict(world.domains) == {}
    states = await world.rows("SELECT id, state FROM jobs WHERE kind = 'teardown'")
    assert states == [{"id": UUID(teardown), "state": "succeeded"}]
    (row,) = await world.rows("SELECT state FROM jobs WHERE id = %s", world.job.id)
    assert row["state"] == job
    await slot.reused()
    await saved.remains(world)


@pytest.mark.parametrize("first", ["caller", "call"])
@each(RETAINED)
def test_a_teardown_waits_for_both_proofs_of_the_change_before_it(
    migrated_url: str,
    authority_role_dsns: Dsns,
    guests: Guests,
    bucket: Bucket,
    change: Change,
    first: str,
) -> None:
    """Whether the ``first`` to end is the caller or its call, one proof is not enough.

    The hold of a key change needs only the end of its caller.
    """

    async def drive(world: Scene) -> None:
        saved, slot = await _Saved.on(world, bucket), await Slot.of(world, queued=False)
        async with killed_during(world, change, guests) as witness_end:
            teardown = await world.request_teardown()
            await slot.end_lease()
            await _waits(world, slot, change, teardown)
            if first == "call":
                await end_call(world, change, guests)
                await _waits(world, slot, change, teardown)
                await witness_end()
            else:
                await witness_end()
                if not change.ends_with_its_worker:
                    await _waits(world, slot, change, teardown)
                    await end_call(world, change, guests)
            await open_change(world, change)
            await world.reconcile()
            result = "partial" if change is KEY else "completed"
            # ADR 0902 does not make an install give way to a waiting teardown, because a failed
            # install ends its Run.
            then = [("install", "completed")] if change in (INSTALL, DETACH) else []
            job = "succeeded" if then or change in _KNOWN_BY_ITS_CALL else "failed"
            await _removed_once(world, slot, change, result, teardown, saved, then=then, job=job)
            if change in DEBUGGER:
                await install_refused(world)

    run_change(migrated_url, authority_role_dsns, guests, change, drive)


@each([change for change in RETAINED if change is not KEY])
def test_a_teardown_removes_a_guest_in_an_unknown_state(
    migrated_url: str, authority_role_dsns: Dsns, guests: Guests, bucket: Bucket, change: Change
) -> None:
    """A key change never ends as unknown: its hold ends with its worker."""

    async def drive(world: Scene) -> None:
        saved, slot = await _Saved.on(world, bucket), await Slot.of(world, queued=False)
        await lose_result(world, change)
        teardown = await world.request_teardown()
        await slot.end_lease()
        await expire_lease(world)
        await _removed_once(world, slot, change, "unknown", teardown, saved, then=[], job="failed")

    run_change(migrated_url, authority_role_dsns, guests, change, drive)


@each([change for change in RETAINED if change not in (KEY, INSTALL, BOOT, CAPTURE)])
def test_a_reprovision_replaces_a_guest_in_an_unknown_state(
    migrated_url: str, authority_role_dsns: Dsns, guests: Guests, bucket: Bucket, change: Change
) -> None:
    """``test_current_install.py`` has the install and the boot. A crashed System is refused."""

    async def drive(world: Scene) -> None:
        saved = await _Saved.on(world, bucket)
        await lose_result(world, change)
        response = await request_reprovision(world)
        lane = dispatch_lane_for_kind(JobKind.REPROVISION)
        assert await world.work(lane=lane) is not None
        assert (await job_row(world, response))["state"] == "succeeded"
        assert (await recorded(world))[-3:] == [
            (change.call.value, "unknown"),
            ("teardown", "completed"),
            ("provision", "completed"),
        ]
        assert dict(world.domains) == {domain_name(world.system): world.system}
        (system,) = await world.rows("SELECT state FROM systems")
        assert system["state"] == "ready"
        await saved.remains(world)

    run_change(migrated_url, authority_role_dsns, guests, change, drive)
