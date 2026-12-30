"""A metered slot stays occupied until the cleanup of its System is saved (#3944).

The lease ends with one final bill, and the quota with it. The slot does not: until the teardown is
saved, neither a direct request nor a promotion gets it, and afterwards exactly one does.
"""

from __future__ import annotations

import asyncio
from functools import partial
from typing import Any
from unittest.mock import patch

import pytest

from kdive.services.allocation import occupancy
from tests.integration.ownership.metered import (
    ADMIN,
    ADMITTED,
    ONCE,
    PLACEMENTS,
    READY,
    RECONCILER,
    TORN_DOWN,
    USER,
    Dsns,
    End,
    Entry,
    Metered,
    released,
    run_metered,
)
from tests.integration.ownership.resources import Bucket

ENDS = pytest.mark.parametrize("end", ["release", "expiry", "idle", "force"])

_EXPIRED: Entry = ("allocations", "reconciler.sweep_expired", "active->expired", *RECONCILER)
_ENDED: dict[End, list[Entry]] = {
    "release": released(USER),
    "expiry": [_EXPIRED],
    "idle": released(RECONCILER),
    "force": released(ADMIN),
}


async def _ready(case: Metered, *, queued: bool) -> None:
    await case.become_ready()
    if queued:
        await case.queue_competitor()
    await case.refused(live=True)


async def _lease_ends_first(case: Metered, *, end: End, queued: bool) -> None:
    await _ready(case, queued=queued)
    await case.end_lease(end)
    if end in ("release", "force"):
        assert await case.jobs("teardown") == [], "the release itself asked for a teardown"
    await case.refused()
    await case.quota_returned()
    await case.world.reconcile()
    await case.follow_teardown()
    await case.tear_down(case.refused)
    await case.granted()
    await case.finished(effects=ONCE)
    await case.audited(
        [*ADMITTED, READY, *_ENDED[end], TORN_DOWN], forced=2 if end == "force" else 1
    )


@ENDS
@PLACEMENTS
def test_the_slot_outlives_the_bill_until_the_teardown_is_saved(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket, end: End, queued: bool
) -> None:
    drive = partial(_lease_ends_first, end=end, queued=queued)
    run_metered(migrated_url, authority_role_dsns, bucket, drive)


@PLACEMENTS
def test_these_tests_notice_a_slot_that_is_free_too_early(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket, queued: bool
) -> None:
    """The control: the first request after the lease gets a slot that no longer counts."""
    real = occupancy.slot_holders_of_rows

    async def live_only(*args: Any) -> list[occupancy.SlotHolder]:
        return [holder for holder in await real(*args) if holder.live]

    with (
        patch.object(occupancy, "slot_holders_of_rows", live_only),
        pytest.raises(AssertionError, match="early promotion" if queued else "early grant"),
    ):
        drive = partial(_lease_ends_first, end="release", queued=queued)
        run_metered(migrated_url, authority_role_dsns, bucket, drive)


@pytest.mark.parametrize("force", [False, True], ids=["systems.teardown", "ops.force_teardown"])
@PLACEMENTS
def test_the_slot_and_the_bill_outlive_a_teardown_during_the_lease(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket, queued: bool, force: bool
) -> None:
    """The lease then ends by itself after a forced teardown, and by a release after the other."""

    async def drive(case: Metered) -> None:
        await _ready(case, queued=queued)
        await case.world.request_teardown(force=force)
        await case.follow_teardown()
        live = partial(case.refused, live=True)
        await case.tear_down(live)
        await live()
        await case.reserved()  # no credit before the lease ends
        if force:
            await case.age("allocations")
            await case.world.reconcile()
        else:
            assert (await case.release()).status == "released"
        await case.granted()
        await case.lease_ended()
        await case.finished(effects=ONCE)

    run_metered(migrated_url, authority_role_dsns, bucket, drive)


@PLACEMENTS
def test_a_worker_lost_during_the_destroy_keeps_the_billed_slot(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket, queued: bool
) -> None:
    async def drive(case: Metered) -> None:
        world = case.world
        await _ready(case, queued=queued)
        await case.end_lease()
        await world.reconcile()
        await case.follow_teardown()
        killed = await world.kill_worker_during_the_call()
        await world.lease_expired()
        await world.reconcile()
        await case.refused()
        await world.witness_end(killed)
        await world.reconcile()
        await case.refused()  # the worker is dead, but the provider is not done
        world.end_call()
        await world.reconcile()
        await case.refused()  # the guest is gone, but its teardown is not saved
        assert await world.work() is not None
        await case.granted()
        await case.finished(effects=ONCE)

    run_metered(migrated_url, authority_role_dsns, bucket, drive)


@PLACEMENTS
def test_a_destroy_that_returns_late_does_not_free_the_billed_slot(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket, queued: bool
) -> None:
    """The worker lives, but its job lease expired, so another one saves the teardown."""

    async def drive(case: Metered) -> None:
        world = case.world
        await _ready(case, queued=queued)
        await case.end_lease()
        await world.reconcile()
        await case.follow_teardown()
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True, renew=False))
            await world.called()
            await world.lease_expired()
            await world.reconcile()
            await case.refused()
            world.end_call()
        await case.refused()  # the late worker could not save the teardown
        assert await world.work() is not None
        await case.granted()
        await case.finished(effects=ONCE)

    run_metered(migrated_url, authority_role_dsns, bucket, drive)


@PLACEMENTS
def test_an_unknown_teardown_keeps_the_billed_slot_until_it_is_repeated(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket, queued: bool
) -> None:
    """The host restarted, so nobody can tell whether the destroy took place."""

    async def drive(case: Metered) -> None:
        world = case.world
        await _ready(case, queued=queued)
        await case.end_lease()
        await world.reconcile()
        await case.follow_teardown()
        await world.lose_call()
        await case.refused()
        assert await world.work() is None, "an unknown teardown was repeated by itself"
        await world.restart_teardown()
        await case.refused()
        assert await world.work() is not None
        await case.granted()
        effects = [ONCE[0], ("teardown", "unknown"), ONCE[1]]
        await case.finished(effects=effects, forgotten=2)

    run_metered(migrated_url, authority_role_dsns, bucket, drive)


@PLACEMENTS
def test_a_reboot_during_a_witness_outage_keeps_the_billed_slot(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket, queued: bool
) -> None:
    """The guest is gone and its host has started again, but nobody has seen the worker end."""

    async def drive(case: Metered) -> None:
        world = case.world
        await _ready(case, queued=queued)
        await case.end_lease()
        await world.reconcile()
        await case.follow_teardown()
        killed = await world.kill_worker_during_the_call()
        await world.lease_expired()
        world.end_call()
        await world.reboot()
        await world.reconcile()
        await case.refused()
        assert await world.work() is None, "a job began while the System was held"
        await world.witness_end(killed)
        await world.reconcile()
        await case.refused()  # the guest is gone, but its teardown is not saved
        assert await world.work() is not None
        await case.granted()
        await case.finished(effects=ONCE)

    run_metered(migrated_url, authority_role_dsns, bucket, drive)
