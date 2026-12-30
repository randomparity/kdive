"""No guest is created on a host that is no longer known to be the accepted machine (#3941).

The host may close after the request, so the job asks once more under the lock of its System.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from uuid import UUID, uuid4

import pytest

from kdive.domain.operations.jobs import JobKind, dispatch_lane_for_kind
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.services.effects import EffectOperation
from tests.integration.ownership.converted import Scene, run_scene

type _Dsns = Callable[[str], str]
_CREATES = pytest.mark.parametrize("operation", [JobKind.PROVISION, JobKind.REPROVISION])


@_CREATES
@pytest.mark.parametrize("block", ["missing", "changed"])
def test_the_job_fails_before_any_call(
    migrated_url: str, authority_role_dsns: _Dsns, operation: JobKind, block: str
) -> None:
    """A reprovision keeps its old guest, which only a teardown may remove now."""

    async def drive(world: Scene) -> None:
        await world.block_host(block)
        assert await world.work() is not None
        await world.expect(
            job="failed",
            system="failed",
            results=[],
            calls=0,
            domain=operation is JobKind.REPROVISION,
        )
        (row,) = await world.rows(
            "SELECT s.failure_category, j.failure_context FROM systems s, jobs j"
        )
        assert row["failure_category"] == "configuration_error"
        assert "host_id_not_accepted" in str(row["failure_context"])
        # The way out: the teardown still runs, and gives the slot back. A host that reported
        # another ID first has to report the accepted one again (#3947).
        if block == "changed":
            await world.owner.execute(
                "UPDATE resources SET host_id = accepted_host_id WHERE name = 'ownership'"
            )
        await world.request_teardown()
        assert await world.work(lane=dispatch_lane_for_kind(JobKind.TEARDOWN)) is not None
        (job,) = await world.rows("SELECT state FROM jobs WHERE kind = 'teardown'")
        assert (job["state"], dict(world.domains)) == ("succeeded", {})

    run_scene(migrated_url, authority_role_dsns, operation, drive)


@_CREATES
@pytest.mark.parametrize(
    ("block", "accepted"),
    [("duplicate", True), ("not_read", True), ("not_read", False), ("missing", False)],
)
def test_a_host_that_still_is_the_accepted_machine_goes_on(
    migrated_url: str, authority_role_dsns: _Dsns, operation: JobKind, block: str, accepted: bool
) -> None:
    """So does one that never had an ID, as every host right after the upgrade."""

    async def drive(world: Scene) -> None:
        await world.block_host(block, accepted=accepted)
        assert await world.work() is not None
        (system,) = await world.rows("SELECT state FROM systems")
        assert (system["state"], len(world.domains)) == ("ready", 1)

    run_scene(migrated_url, authority_role_dsns, operation, drive)


def test_a_host_that_closes_between_the_calls_gets_no_new_guest(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.reached(EffectOperation.TEARDOWN)
            await world.block_host("changed")
            world.end_call()
        await world.expect(
            job="failed", system="failed", results=["completed"], calls=1, domain=False
        )

    run_scene(migrated_url, authority_role_dsns, JobKind.REPROVISION, drive)


def test_a_guest_that_was_created_before_the_host_closed_is_published(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            await world.block_host("changed")
            world.end_call()
        await world.expect(
            job="succeeded", system="ready", results=["completed"], calls=1, domain=True
        )

    run_scene(migrated_url, authority_role_dsns, JobKind.PROVISION, drive)


_ACCEPTED, _OTHER = uuid4(), uuid4()


async def _read(world: Scene, block: str | None, host_id: UUID | None) -> None:
    await world.owner.execute(
        "UPDATE resources SET host_block = %s, accepted_host_id = %s, host_id = %s "
        "WHERE name = 'ownership'",
        (block, _ACCEPTED, host_id),
    )


@pytest.mark.parametrize(
    ("block", "read"), [("changed", _OTHER), ("changed", None), ("missing", _OTHER)]
)
def test_no_teardown_while_the_address_shows_another_machine(
    migrated_url: str, authority_role_dsns: _Dsns, block: str, read: UUID | None
) -> None:
    """Nothing is recorded or released; the teardown runs when the machine is back (#3947)."""

    async def drive(world: Scene) -> None:
        await _read(world, block, read)
        assert await world.work() is not None
        await world.expect(job="failed", system="crashed", results=[], calls=0, domain=True)
        (row,) = await world.rows("SELECT failure_context FROM jobs WHERE id = %s", world.job.id)
        assert "host_id_changed" in str(row["failure_context"])
        # The way out: the address leads to the accepted machine again.
        await _read(world, "changed", _ACCEPTED)
        await world.restart_teardown()
        assert await world.work() is not None
        await world.expect(
            job="succeeded", system="torn_down", results=["completed"], calls=1, domain=False
        )

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


@pytest.mark.parametrize(
    ("block", "read"), [("missing", None), ("duplicate", _ACCEPTED), ("changed", _ACCEPTED)]
)
def test_a_teardown_runs_while_nothing_shows_another_machine(
    migrated_url: str, authority_role_dsns: _Dsns, block: str, read: UUID | None
) -> None:
    async def drive(world: Scene) -> None:
        await _read(world, block, read)
        assert await world.work() is not None
        await world.expect(
            job="succeeded", system="torn_down", results=["completed"], calls=1, domain=False
        )

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


def test_a_teardown_leaves_a_domain_of_another_system_alone(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        name, other = domain_name(world.system), uuid4()
        world.domains[name] = other
        assert await world.work() is not None
        (row,) = await world.rows(
            "SELECT s.state AS system, j.state AS job, j.failure_context "
            "FROM systems s, jobs j WHERE j.id = %s",
            world.job.id,
        )
        assert (row["system"], row["job"]) == ("tearing_down", "failed")
        assert "domain_ownership_unproved" in str(row["failure_context"])
        assert dict(world.domains) == {name: other}

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


@pytest.mark.parametrize("block", ["changed", "missing"])
def test_a_forced_teardown_runs_although_the_address_shows_another_machine(
    migrated_url: str, authority_role_dsns: _Dsns, block: str
) -> None:
    """The refused job starts again with what the platform administrator asked for (#3947)."""

    async def drive(world: Scene) -> None:
        await _read(world, block, _OTHER)
        assert await world.work() is not None
        await world.expect(job="failed", system="crashed", results=[], calls=0, domain=True)

        await world.restart_teardown(force=True)

        assert await world.work() is not None
        await world.expect(
            job="succeeded", system="torn_down", results=["completed"], calls=1, domain=False
        )
        (audit,) = await world.rows("SELECT scope FROM platform_audit_log")
        assert audit["scope"].endswith(f"{world.system}:past-host-id-change")

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


def test_a_forced_teardown_leaves_a_queued_job_as_it_is(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """The job was not asked for with force, so it is refused; the next request replaces it."""

    async def drive(world: Scene) -> None:
        await _read(world, "changed", _OTHER)
        await world.restart_teardown(force=True)
        assert await world.work() is not None
        await world.expect(job="failed", system="crashed", results=[], calls=0, domain=True)

        await world.restart_teardown(force=True)

        assert await world.work() is not None
        await world.expect(
            job="succeeded", system="torn_down", results=["completed"], calls=1, domain=False
        )

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)


def test_an_ordinary_teardown_after_a_forced_one_is_refused_again(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        name, other = domain_name(world.system), uuid4()
        world.domains[name] = other  # ends the forced job before it removes anything
        await _read(world, "changed", _OTHER)
        assert await world.work() is not None
        await world.restart_teardown(force=True)
        assert await world.work() is not None
        (row,) = await world.rows("SELECT failure_context FROM jobs WHERE id = %s", world.job.id)
        # Force does not skip the ownership check.
        assert "domain_ownership_unproved" in str(row["failure_context"])
        assert dict(world.domains) == {name: other}
        world.domains[name] = world.system

        await world.restart_teardown()

        assert await world.work() is not None
        (row,) = await world.rows(
            "SELECT payload, failure_context FROM jobs WHERE id = %s", world.job.id
        )
        assert "host_id_changed" in str(row["failure_context"])
        assert row["payload"] == {"system_id": str(world.system)}

    run_scene(migrated_url, authority_role_dsns, JobKind.TEARDOWN, drive)
