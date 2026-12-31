"""What must hold for a recorded SysRq command, before a real provider may run one (#3989)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
import pytest

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import JobKind, PowerAction
from kdive.domain.operations.sysrq import SysRqCommand
from kdive.jobs.handlers.change_guard import PROVED_ON_FAKE, FakeCase
from kdive.jobs.handlers.control import diagnostic_sysrq
from kdive.providers.fault_inject import work
from kdive.providers.fault_inject.guest import FakeGuest
from kdive.providers.fault_inject.lifecycle.control import FaultInjectControl
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from tests.integration.ownership.converted import (
    Scene,
    cancel,
    request_power,
    request_sysrq,
    run_scene,
)
from tests.support.effects import hold_system, release_hold

type _Dsns = Callable[[str], str]
type _Drive = Callable[[Scene], Awaitable[None]]

_MEMORY = b"sysrq: Show Memory\n"
_BLOCKED = b"sysrq: Show Blocked State\n"


@pytest.fixture(autouse=True)
def _short_polls(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(diagnostic_sysrq, "POLL_INTERVAL_SECONDS", 0.05)
    yield


def _run(url: str, dsns: _Dsns, drive: _Drive) -> None:
    run_scene(url, dsns, JobKind.DIAGNOSTIC_SYSRQ, drive)


def _printed(world: Scene, text: bytes) -> int:
    guest = world.guests.get(domain_name(world.system), FakeGuest())
    return sum(log == text for _generation, log in guest.logs)


def _write(world: Scene, text: bytes) -> None:
    """Let the guest print ``text``."""
    name = domain_name(world.system)
    world.guests[name] = world.guests.get(name, FakeGuest()).wrote(text)


async def _outputs(world: Scene) -> dict[UUID, bytes]:
    """Return the stored output of each job, and expect no object without a row."""
    rows = await world.rows(
        "SELECT j.id, a.object_key FROM artifacts a JOIN jobs j ON j.result_ref = a.id::text"
    )
    stored = {row["id"]: row["object_key"] for row in rows}
    assert sorted(world.store.objects) == sorted(stored.values())
    return {job: world.store.objects[key] for job, key in stored.items()}


async def _settled(world: Scene, *, results: list[str | None], calls: int) -> None:
    """Expect that the guest got the command once and that its output and audit were saved."""
    await _expect(world, job="succeeded", results=results, calls=calls)
    assert _printed(world, _MEMORY) == 1
    assert await _outputs(world) == {world.job.id: _MEMORY}
    assert await _audited(world) == ["sysrq:show_memory"] * 2, "the request and its end"


async def _expect(world: Scene, *, job: str, results: list[str | None], calls: int) -> None:
    await world.expect(job=job, system="ready", results=results, calls=calls, domain=True)


async def _audited(world: Scene) -> list[str]:
    rows = await world.rows(
        "SELECT transition FROM audit_log WHERE tool = 'control.diagnostic_sysrq' "
        "AND transition NOT LIKE 'held->%%'"
    )
    return [row["transition"] for row in rows]


async def _failed(world: Scene, reason: str, job: str | None = None) -> str:
    (row,) = await world.rows("SELECT * FROM jobs WHERE id = %s", job or world.job.id)
    assert row["state"] == "failed"
    assert row["failure_context"]["failure_detail_reason"] == reason
    return row["failure_context"]["failure_message"]


async def _not_repeated(world: Scene) -> None:
    """Expect that the job ended without output, and that a new request works."""
    assert "control.diagnostic_sysrq" in await _failed(world, "sysrq_not_repeated")
    assert await _outputs(world) == {}
    again = await request_sysrq(world.pool, world.system, world.resolver())
    assert again.status == "queued", again
    assert await world.work() is not None
    assert await _outputs(world) == {UUID(again.object_id): _MEMORY}


async def _goes_last(world: Scene) -> None:
    await world.owner.execute("UPDATE jobs SET created_at = now() WHERE id = %s", (world.job.id,))


async def _worker_killed(world: Scene) -> None:
    killed = await world.kill_worker_during_the_call()
    await world.lease_expired()
    await world.reconcile()
    await world.held()
    await world.witness_end(killed)
    await world.reconcile()
    await world.held()  # the worker is dead, but the provider is not done
    world.end_call()
    await world.reconcile()
    assert await world.work() is not None
    await _expect(world, job="failed", results=["completed"], calls=1)
    await _not_repeated(world)


async def _late_completion(world: Scene) -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True, renew=False))
        await world.called()
        await world.lease_expired()
        await world.reconcile()
        await world.held()
        world.end_call()
    assert await world.work() is not None
    await _expect(world, job="failed", results=["completed"], calls=1)
    await _not_repeated(world)


async def _canceled(world: Scene) -> None:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(world.work(delayed=True))
        await world.called()
        await cancel(world)
        await world.reconcile()
        await world.held(job="canceled")
        world.end_call()
    await _expect(world, job="canceled", results=["completed"], calls=1)
    assert await _outputs(world) == {}
    assert await _audited(world) == ["sysrq:show_memory"], "only the request"
    assert await world.work() is None, "a canceled command was repeated"


async def _unknown_result(world: Scene) -> None:
    await world.lose_call()
    assert await world.work() is None, "an unknown command was repeated by itself"
    await _expect(world, job="failed", results=["unknown"], calls=0)
    message = await _failed(world, "change_result_unknown")
    assert "systems.reprovision" in message and "systems.teardown" in message
    for refused in (
        await request_sysrq(world.pool, world.system, world.resolver()),
        await request_power(world.pool, world.system, PowerAction.ON),
    ):
        assert refused.data["reason"] == "change_result_unknown", refused
        assert refused.suggested_next_actions == ["systems.reprovision", "systems.teardown"]


_CASES: dict[FakeCase, _Drive] = {
    FakeCase.WORKER_KILLED: _worker_killed,
    FakeCase.LATE_COMPLETION: _late_completion,
    FakeCase.CANCELED: _canceled,
    FakeCase.UNKNOWN_RESULT: _unknown_result,
}


@pytest.mark.parametrize("case", sorted(PROVED_ON_FAKE[JobKind.DIAGNOSTIC_SYSRQ]))
def test_case_that_a_real_provider_requires(
    migrated_url: str, authority_role_dsns: _Dsns, case: FakeCase
) -> None:
    _run(migrated_url, authority_role_dsns, _CASES[case])


def test_an_undisturbed_command(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        assert await world.work() is not None
        await _settled(world, results=["completed"], calls=1)

    _run(migrated_url, authority_role_dsns, drive)


def test_a_command_that_never_reached_the_guest_is_repeated(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        await world.witness_end(await world.kill_worker_during_the_call())
        world.end_call(steps=0)
        await world.reconcile()
        await world.lease_expired()
        assert await world.work() is not None
        await _settled(world, results=["nothing", "completed"], calls=2)

    _run(migrated_url, authority_role_dsns, drive)


def test_a_failed_call_is_not_repeated(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(world.work(delayed=True))
            await world.called()
            world.end_call(steps=0)
        await _expect(world, job="failed", results=["partial"], calls=1)
        await _not_repeated(world)

    _run(migrated_url, authority_role_dsns, drive)


def test_a_failure_with_its_own_reason_is_not_repeated_either(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        unanswered = CategorizedError(
            "the guest did not answer",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"reason": "no_console_output"},
        )
        with patch.object(FaultInjectControl, "diagnostic_sysrq", side_effect=unanswered):
            assert await world.work() is not None
        await _expect(world, job="failed", results=["partial"], calls=0)
        assert "did not answer" in await _failed(world, "sysrq_not_repeated")

    _run(migrated_url, authority_role_dsns, drive)


def test_two_answers_are_not_saved(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    """The first may be a late answer to an earlier request."""

    async def drive(world: Scene) -> None:
        real = diagnostic_sysrq.capture_console_delta

        async def answered_twice(*args: Any, **kwargs: Any) -> Any:
            _write(world, _MEMORY)
            return await real(*args, **kwargs)

        with patch.object(diagnostic_sysrq, "capture_console_delta", answered_twice):
            assert await world.work() is not None
        await _expect(world, job="failed", results=["completed"], calls=1)
        await _failed(world, "sysrq_not_repeated")
        assert await _outputs(world) == {}

    _run(migrated_url, authority_role_dsns, drive)


def test_a_lost_reply_does_not_end_the_call(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        with patch.object(work, "_DELAY_LIMIT_S", 0.1):
            assert await world.work(delayed=True) is not None
        await world.reconcile()
        await world.held(job="queued")
        world.end_call()
        await world.reconcile()
        assert await world.work() is not None
        await _expect(world, job="failed", results=["completed"], calls=1)
        await _not_repeated(world)

    _run(migrated_url, authority_role_dsns, drive)


def test_output_that_could_not_be_stored_is_lost(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        with patch.object(
            diagnostic_sysrq, "_put_artifact", side_effect=ConnectionError("store is down")
        ):
            assert await world.work() is not None
        await _expect(world, job="queued", results=["completed"], calls=1)
        assert await world.work() is not None
        await _expect(world, job="failed", results=["completed"], calls=1)
        await _not_repeated(world)

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("during", ["capture", "upload"])
def test_a_later_change_spoils_the_output(
    migrated_url: str, authority_role_dsns: _Dsns, during: str
) -> None:
    async def drive(world: Scene) -> None:
        reached, go_on = asyncio.Event(), asyncio.Event()
        name = {"capture": "capture_console_delta", "upload": "_store_capture"}[during]
        real = getattr(diagnostic_sysrq, name)

        async def paused(*args: Any, **kwargs: Any) -> Any:
            reached.set()
            await go_on.wait()
            return await real(*args, **kwargs)

        with patch.object(diagnostic_sysrq, name, paused):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(world.work())
                await reached.wait()
                power = await request_power(world.pool, world.system, PowerAction.RESET)
                done = await world.work()
                assert done is not None and str(done.id) == power.object_id, "nothing holds it"
                go_on.set()
        await _expect(world, job="failed", results=["completed", "completed"], calls=2)
        await _failed(world, "system_changed_state")
        assert await _outputs(world) == {}, "output that may belong to another boot was saved"

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("command", [SysRqCommand.SHOW_MEMORY, SysRqCommand.SHOW_BLOCKED_TASKS])
def test_a_command_waits_for_the_output_of_the_one_before(
    migrated_url: str, authority_role_dsns: _Dsns, command: SysRqCommand
) -> None:
    """The first guest output comes late, when the second command could already have been sent."""

    async def drive(world: Scene) -> None:
        second = await request_sysrq(world.pool, world.system, world.resolver(), command)
        reached, go_on = asyncio.Event(), asyncio.Event()
        real = diagnostic_sysrq.capture_console_delta

        async def slow_first(*args: Any, **kwargs: Any) -> Any:
            if not reached.is_set():
                reached.set()
                await go_on.wait()
                _write(world, b"details of the first\n")
            return await real(*args, **kwargs)

        with patch.object(diagnostic_sysrq, "capture_console_delta", slow_first):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(world.work())
                await reached.wait()
                tasks.create_task(world.work())
                await asyncio.sleep(0.5)
                assert len(world.accepted) == 1, "both outputs were read at the same time"
                go_on.set()
        text = _MEMORY if command is SysRqCommand.SHOW_MEMORY else _BLOCKED
        assert await _outputs(world) == {
            world.job.id: _MEMORY + b"details of the first\n",
            UUID(second.object_id): text,
        }

    _run(migrated_url, authority_role_dsns, drive)


def test_a_command_does_not_wait_for_ever(migrated_url: str, authority_role_dsns: _Dsns) -> None:
    async def drive(world: Scene) -> None:
        second = await request_sysrq(world.pool, world.system, world.resolver())
        reached, go_on = asyncio.Event(), asyncio.Event()
        real = diagnostic_sysrq._store_capture

        async def paused(*args: Any, **kwargs: Any) -> Any:
            reached.set()
            await go_on.wait()
            return await real(*args, **kwargs)

        with (
            patch.object(diagnostic_sysrq, "_store_capture", paused),
            patch.object(diagnostic_sysrq, "WAIT_FOR_OTHER_S", 0.2),
        ):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(world.work())
                await reached.wait()
                assert await world.work() is not None
                await _failed(world, "sysrq_in_progress", second.object_id)
                go_on.set()
        await _settled_first(world)

    async def _settled_first(world: Scene) -> None:
        await _expect(world, job="succeeded", results=["completed"], calls=1)
        assert await _outputs(world) == {world.job.id: _MEMORY}

    _run(migrated_url, authority_role_dsns, drive)


def test_a_command_does_not_wait_for_a_dead_worker(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        second = await request_sysrq(world.pool, world.system, world.resolver())
        reached, go_on = asyncio.Event(), asyncio.Event()
        real = diagnostic_sysrq.capture_console_delta

        async def paused(*args: Any, **kwargs: Any) -> Any:
            if not reached.is_set():
                reached.set()
                await go_on.wait()
            return await real(*args, **kwargs)

        with patch.object(diagnostic_sysrq, "capture_console_delta", paused):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(world.work(renew=False))
                await reached.wait()
                await world.lease_expired()
                await _goes_last(world)
                done = await world.work()
                assert done is not None and str(done.id) == second.object_id
                go_on.set()
        assert await _outputs(world) == {UUID(second.object_id): _MEMORY}

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize(
    ("operation", "result"), [("authorize_ssh_key", "completed"), ("power_reset", "nothing")]
)
def test_a_change_that_leaves_the_guest_alone_keeps_the_output(
    migrated_url: str, authority_role_dsns: _Dsns, operation: str, result: str
) -> None:
    async def drive(world: Scene) -> None:
        real = diagnostic_sysrq.capture_console_delta

        async def changed(*args: Any, **kwargs: Any) -> Any:
            async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
                change, _ = await hold_system(conn, world.system, operation=operation)
                await release_hold(conn, change, result=result)
            return await real(*args, **kwargs)

        with patch.object(diagnostic_sysrq, "capture_console_delta", changed):
            assert await world.work() is not None
        assert await _outputs(world) == {world.job.id: _MEMORY}

    _run(migrated_url, authority_role_dsns, drive)


def test_commands_whose_console_could_not_be_read_are_sent_later(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    """Their first attempts changed nothing, so the two do not wait for each other."""

    async def drive(world: Scene) -> None:
        second = await request_sysrq(world.pool, world.system, world.resolver())
        real = diagnostic_sysrq._console_reader

        def failing(*args: Any) -> Callable[[], Awaitable[bytes]]:
            read, reads = real(*args), iter([True])

            async def once() -> bytes:
                if next(reads, False):
                    return await read()
                raise ConnectionError("console is away")

            return once

        with patch.object(diagnostic_sysrq, "_console_reader", failing):
            assert await world.work() is not None
            await _goes_last(world)
            assert await world.work() is not None
        await _expect(world, job="queued", results=["nothing"] * 2, calls=0)
        with patch.object(diagnostic_sysrq, "WAIT_FOR_OTHER_S", 5):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(world.work())
                tasks.create_task(world.work())
        await world.work()  # the one that met the open call of the other
        assert set(await _outputs(world)) == {world.job.id, UUID(second.object_id)}

    _run(migrated_url, authority_role_dsns, drive)


def test_a_cancel_while_the_output_is_read_saves_none(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        real = diagnostic_sysrq._store_capture

        async def canceled(*args: Any, **kwargs: Any) -> Any:
            await cancel(world)
            return await real(*args, **kwargs)

        with patch.object(diagnostic_sysrq, "_store_capture", canceled):
            await world.work()
        await _expect(world, job="canceled", results=["completed"], calls=1)
        assert await _outputs(world) == {}

    _run(migrated_url, authority_role_dsns, drive)


def test_a_waiting_teardown_goes_before_the_command(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        teardown = await world.request_teardown()
        assert await world.work() is not None
        await _expect(world, job="failed", results=[], calls=0)
        await _failed(world, "system_not_ready")
        done = await world.work()
        assert done is not None and str(done.id) == teardown

    _run(migrated_url, authority_role_dsns, drive)


def test_a_command_that_waited_for_an_unknown_one_fails(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        waiting = await request_sysrq(world.pool, world.system, world.resolver())
        assert waiting.status == "queued"
        await world.lose_call()
        assert await world.work() is not None
        await _failed(world, "change_result_unknown", waiting.object_id)
        assert len(world.accepted) == 0

    _run(migrated_url, authority_role_dsns, drive)


def test_a_guest_of_another_system_gets_no_command(
    migrated_url: str, authority_role_dsns: _Dsns
) -> None:
    async def drive(world: Scene) -> None:
        name = domain_name(world.system)
        world.domains[name] = uuid4()
        assert await world.work() is not None
        assert await world.work() is None, "a refused command was repeated"
        assert _printed(world, _MEMORY) == 0 and not world.accepted
        (row,) = await world.rows("SELECT state, failure_context AS f FROM jobs")
        assert row["state"] == "failed"
        assert row["f"]["failure_detail_reason"] == "domain_ownership_unproved"
        assert "not repeated" not in row["f"]["failure_message"]
        world.domains[name] = world.system
        response = await request_sysrq(world.pool, world.system, world.resolver())
        assert response.status == "queued", response

    _run(migrated_url, authority_role_dsns, drive)
