"""An Allocation whose guest was never ready costs nothing, and holds its slot no longer (#3944).

The whole reservation is credited once when the lease ends. The slot is held for as long as the
provision may have left something on the host.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import pytest

from kdive.jobs.handlers import systems
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from tests.integration.ownership.converted import cancel
from tests.integration.ownership.metered import (
    ADMITTED,
    PLACEMENTS,
    READY,
    RECONCILER,
    TEARDOWN_QUEUED,
    TORN_DOWN,
    USER,
    Dsns,
    Entry,
    Gate,
    Metered,
    released,
    run_metered,
)
from tests.integration.ownership.resources import Bucket

CLEANED = ("teardown", "completed")

_FAILED_BY_REPAIR: Entry = ("systems", "systems.provision", "provisioning->failed", *RECONCILER)
# This is today's behaviour, not a guarantee: a new entry only changes these lists.
# A pass queues the teardown of an orphaned System before it settles an ended job. So a canceled
# System is not yet failed when its teardown is queued, and no entry records that. A failed System
# stays failed, so no entry records the end of its cleanup either: the effect row
# (teardown, completed) and the job record it, and free the slot.
_ENDED_BADLY: dict[str, list[Entry]] = {
    "canceled": [
        ("jobs", "jobs.cancel", "provision:running->canceled", *USER),
        *released(USER),
        _FAILED_BY_REPAIR,
    ],
    "failed": [
        ("systems", "systems.provision", "provisioning->failed", *USER),
        *released(USER),
        TEARDOWN_QUEUED,
    ],
    "released": [*released(USER), READY, TORN_DOWN],
}


async def _wanted(case: Metered, *, queued: bool) -> None:
    if queued:
        await case.queue_competitor()
    await case.refused(live=True)


@PLACEMENTS
@pytest.mark.parametrize("end", ["canceled", "failed", "released"])
def test_a_provision_that_ends_badly_is_free_and_holds_the_slot_until_its_cleanup(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket, end: str, queued: bool
) -> None:
    """It is canceled or fails, or its lease ends while the provider is still at work."""

    async def drive(case: Metered) -> None:
        world = case.world
        await _wanted(case, queued=queued)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            if end == "canceled":
                await cancel(world)
            elif end == "released":
                await case.end_lease(billed=False)
            else:
                world.domains[domain_name(world.system)] = world.system  # what the failure leaves
            await case.refused(live=end != "released")
            world.end_call(steps=0 if end == "failed" else None)
        if end != "released":
            await case.refused(live=True)
            await case.end_lease(billed=False)
        await case.quota_returned()
        await case.refused()
        await world.reconcile()
        await case.follow_teardown()
        await case.tear_down(case.refused)
        await case.granted()
        provision = ("provision", "partial" if end == "failed" else "completed")
        await case.finished(
            effects=[provision, CLEANED], system="torn_down" if end == "released" else "failed"
        )
        await case.audited([*ADMITTED, *_ENDED_BADLY[end]])

    run_metered(migrated_url, authority_role_dsns, bucket, drive)


@PLACEMENTS
def test_a_provision_canceled_in_the_queue_frees_the_slot_without_waiting_for_a_teardown(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket, queued: bool
) -> None:
    """No call was ever recorded, so nothing can be on the host once the System has failed."""

    async def drive(case: Metered) -> None:
        await _wanted(case, queued=queued)
        await cancel(case.world)
        await case.refused(live=True)
        await case.end_lease(billed=False)
        await case.quota_returned()
        await case.refused()  # its System is still to be provisioned
        await case.world.reconcile()
        assert await case.system_state() == "failed"
        await case.granted()
        await case.follow_teardown()

        async def unchanged() -> None:
            assert await case.competitors() == ["granted"]
            await case.quota_returned()

        await case.tear_down(unchanged, guest=False)
        await unchanged()
        await case.finished(effects=[CLEANED], system="failed")
        await case.audited(
            [
                *ADMITTED,
                ("jobs", "jobs.cancel", "provision:queued->canceled", *USER),
                *released(USER),
                _FAILED_BY_REPAIR,
            ]
        )

    run_metered(migrated_url, authority_role_dsns, bucket, drive)


@PLACEMENTS
def test_a_provision_that_a_teardown_overtook_is_free(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket, queued: bool
) -> None:
    """The worker has claimed the provision, but not yet recorded its call."""

    async def drive(case: Metered) -> None:
        world, claimed, last_change = case.world, Gate(), systems.last_change
        await _wanted(case, queued=queued)

        async def late(*args: Any) -> Any:
            await claimed.stop()
            return await last_change(*args)

        async def refused() -> None:
            await case.refused(live=True)

        with patch.object(systems, "last_change", late):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(world.work())
                await claimed.reached()
                await world.request_teardown()
                await case.follow_teardown()
                await case.tear_down(refused, guest=False)
                claimed.open()
        await refused()
        await case.reserved()  # no credit before the lease ends
        await case.end_lease(billed=False)
        await case.granted()
        await case.finished(effects=[CLEANED])

    run_metered(migrated_url, authority_role_dsns, bucket, drive)
