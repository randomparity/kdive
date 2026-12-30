"""A held slot counts on its machine, whatever changes on the host meanwhile (#3944)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID, uuid4

from kdive.domain.errors import ErrorCategory
from kdive.mcp.auth import RequestContext
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.lifecycle.allocations.lifecycle import release_allocation
from kdive.mcp.tools.ops.resources.host_ops import set_resource_scheduling
from kdive.mcp.tools.ops.tuning import set_host_capacity
from kdive.providers.fault_inject.inventory import synthetic_host_id
from kdive.security.authz.rbac import PlatformRole
from tests.integration.conftest import request_context
from tests.integration.ownership.cases import competing
from tests.integration.ownership.metered import ONCE, PLACEMENTS, Dsns, Metered, run_metered
from tests.integration.ownership.resources import Bucket

OPERATOR = RequestContext(
    principal="operator",
    agent_session="s",
    projects=(),
    platform_roles=frozenset({PlatformRole.PLATFORM_OPERATOR}),
)


async def _held_by_its_cleanup(case: Metered) -> None:
    """The lease and its bill are over, and the teardown waits for a worker."""
    await case.become_ready()
    await case.end_lease()
    await case.world.reconcile()
    await case.follow_teardown()


async def _set_cap(case: Metered, cap: int) -> None:
    response = await set_host_capacity(
        case.world.pool, OPERATOR, resource_id=str(case.resource), concurrent_allocation_cap=cap
    )
    assert response.status != "error", response


def _full(response: ToolResponse, *, cap: int, in_use: int, held_only: int) -> None:
    data = response.data
    assert data.get("reason") == "at_capacity", response
    assert (data["cap"], data["in_use"], data["in_use_held_only"]) == (
        str(cap),
        str(in_use),
        held_only,
    )


async def _release_competitor(case: Metered) -> None:
    (row,) = await case.world.rows("SELECT id FROM allocations WHERE project = 'competitor'")
    context = request_context(principal="other", projects=("competitor",))
    response = await release_allocation(case.world.pool, context, str(row["id"]))
    assert response.status == "released", response


def test_a_competitor_that_left_the_queue_is_neither_charged_nor_promoted(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket
) -> None:
    async def drive(case: Metered) -> None:
        await _held_by_its_cleanup(case)
        await case.queue_competitor()
        await case.refused()
        await _release_competitor(case)

        async def gone() -> None:
            await case.promote()
            assert await case.competitors() == ["released"]

        await case.tear_down(gone)
        await case.world.reconcile()
        await gone()
        assert await case.competitor_charges() == []
        await case.finished(effects=ONCE)
        assert (await case.ask_again()).status == "granted", "the slot was lost"

    run_metered(migrated_url, authority_role_dsns, bucket, drive)


@PLACEMENTS
def test_a_slot_added_during_a_cleanup_is_the_only_one_granted(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket, queued: bool
) -> None:
    async def drive(case: Metered) -> None:
        await _held_by_its_cleanup(case)
        if queued:
            await case.queue_competitor()
        await case.refused()
        await _set_cap(case, 2)
        await case.granted()
        if queued:
            await case.queue_waiter()

        async def full() -> None:
            if queued:
                assert await case.waiter() == "requested", "early promotion"
            else:
                _full(await case.ask_again(), cap=2, in_use=2, held_only=1)

        await case.tear_down(full)
        if queued:
            assert await case.waiter() == "granted", "the freed slot was not reused"
        await case.finished(effects=ONCE)
        if not queued:
            assert (await case.ask_again()).status == "granted"

    run_metered(migrated_url, authority_role_dsns, bucket, drive)


@PLACEMENTS
def test_a_host_closed_during_a_cleanup_grants_nothing_after_it(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket, queued: bool
) -> None:
    async def drive(case: Metered) -> None:
        await _held_by_its_cleanup(case)
        if queued:
            await case.queue_competitor()
        await _set_cap(case, 0)

        async def full() -> None:
            if queued:
                await case.refused()
            else:
                response = await competing(case.world.pool, case.resource)
                _full(response, cap=0, in_use=1, held_only=1)

        await case.tear_down(full)
        if queued:
            await case.world.reconcile()
            await case.refused()
        else:
            response = await competing(case.world.pool, case.resource)
            _full(response, cap=0, in_use=0, held_only=0)
        await _set_cap(case, 1)
        await case.granted()
        await case.finished(effects=ONCE)

    run_metered(migrated_url, authority_role_dsns, bucket, drive)


@PLACEMENTS
def test_a_slot_removed_during_a_cleanup_is_not_the_one_that_it_frees(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket, queued: bool
) -> None:
    """One lease is live and one slot is held; the host then has a single slot for both.

    The live lease alone already refuses the queued waiter: other cases prove the hold for it.
    """

    async def drive(case: Metered) -> None:
        await _set_cap(case, 2)
        await _held_by_its_cleanup(case)
        await case.granted()
        await _set_cap(case, 1)
        if queued:
            await case.queue_waiter()

        async def full() -> None:
            if queued:
                assert await case.waiter() == "requested", "early promotion"
            else:
                _full(await case.ask_again(), cap=1, in_use=2, held_only=1)

        await case.tear_down(full)
        if queued:
            assert await case.waiter() == "requested", "the removed slot was granted"
        else:
            _full(await case.ask_again(), cap=1, in_use=1, held_only=0)
        await _release_competitor(case)
        if queued:
            assert await case.waiter() == "granted", "the slot was not reused"
        await case.finished(effects=ONCE)
        if not queued:
            assert (await case.ask_again()).status == "granted"

    run_metered(migrated_url, authority_role_dsns, bucket, drive)


async def _twin(case: Metered) -> UUID:
    """Add a second, closed row for the same machine, as a second address of it would."""
    owner, machine = case.world.owner, synthetic_host_id("ownership")
    await owner.execute("UPDATE resources SET host_id = %s", (machine,))
    cursor = await owner.execute(
        "INSERT INTO resources (kind, name, pool, cost_class, status, host_uri, capabilities, "
        "accepted_host_id, host_id, host_block) SELECT kind, 'twin', pool, cost_class, status, "
        "host_uri, capabilities, accepted_host_id, host_id, 'duplicate' FROM resources "
        "RETURNING id"
    )
    row = await cursor.fetchone()
    assert row is not None
    return row[0]


async def _during_the_first_stop(case: Metered, act: Callable[[], Awaitable[None]]) -> None:
    """Tear down; ``act`` once before the destroy, and expect the slot to be held at every stop."""
    acted = False

    async def ask() -> None:
        nonlocal acted
        if not acted:
            acted = True
            await act()
        await case.refused()

    await case.tear_down(ask)


@PLACEMENTS
def test_the_slot_stays_held_when_the_machine_moves_to_another_resource(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket, queued: bool
) -> None:
    """A queued request for the kind moves along; one for the first row stays queued.

    The first row is cordoned and then closed as a duplicate: either alone keeps the request queued.
    """

    async def drive(case: Metered) -> None:
        pool, first = case.world.pool, case.resource
        await _held_by_its_cleanup(case)
        twin = await _twin(case)
        if queued:
            await case.queue_competitor(by_kind=True)
            await case.queue_waiter()

        async def move() -> None:
            response = await set_resource_scheduling(
                pool, OPERATOR, resource_id=str(first), state="cordoned"
            )
            assert response.status != "error", response
            machine = str(synthetic_host_id("ownership"))
            response = await set_resource_scheduling(
                pool, OPERATOR, resource_id=str(twin), accept_host_id=machine
            )
            assert response.status != "error", response
            case.resource = twin

        await _during_the_first_stop(case, move)
        await case.granted()
        assert await case.granted_on() == twin
        if queued:
            await _release_competitor(case)
            assert await case.waiter() == "requested", "the closed row was granted"
        await case.finished(effects=ONCE)

    run_metered(migrated_url, authority_role_dsns, bucket, drive)


def test_a_second_row_of_the_machine_adds_no_slot_to_a_queued_request(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket
) -> None:
    """Both rows are there for a request of their kind; the machine still has one slot.

    The twin is closed as a duplicate, and both rows count as one machine: either alone suffices.
    """

    async def drive(case: Metered) -> None:
        await _held_by_its_cleanup(case)
        await _twin(case)
        await case.queue_competitor(by_kind=True)
        await case.tear_down(case.refused)
        await case.granted()
        assert await case.granted_on() == case.resource
        await case.queue_waiter(by_kind=True)
        assert await case.waiter() == "requested", "the second row added a slot"
        await case.finished(effects=ONCE)

    run_metered(migrated_url, authority_role_dsns, bucket, drive)


def test_a_resource_cannot_change_its_machine_while_a_cleanup_holds_a_slot(
    migrated_url: str, authority_role_dsns: Dsns, bucket: Bucket
) -> None:
    async def drive(case: Metered) -> None:
        other = uuid4()

        async def accept() -> ToolResponse:
            return await set_resource_scheduling(
                case.world.pool,
                OPERATOR,
                resource_id=str(case.resource),
                accept_host_id=str(other),
            )

        async def read(host_id: UUID | None) -> None:
            """Store what the address reports; ``None`` is the accepted machine."""
            await case.world.owner.execute(
                "UPDATE resources SET host_id = COALESCE(%s, accepted_host_id), "
                "host_block = 'changed'",
                (host_id,),
            )

        async def refused() -> None:
            await read(other)  # also while the teardown's call runs
            response = await accept()
            assert response.error_category == ErrorCategory.CONFLICT, response
            assert response.data["held_slots"] == 1

        await _held_by_its_cleanup(case)
        await refused()
        await read(None)  # a teardown starts only on the accepted machine (#3947)
        await case.tear_down(refused)
        response = await accept()
        assert response.status != "error", response
        await case.granted()
        await case.finished(effects=ONCE)

    run_metered(migrated_url, authority_role_dsns, bucket, drive)
