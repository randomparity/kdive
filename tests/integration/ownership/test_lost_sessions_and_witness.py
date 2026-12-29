"""Recorded operations through a loss of all database sessions, and a witness outage (#3945).

``test_converted.py`` has both for a provision and a teardown.
"""

from __future__ import annotations

from kdive.services.effects import EffectOperation
from tests.integration.conftest import request_context
from tests.integration.ownership.converted import Scene, recorded
from tests.integration.ownership.debugger import TOOLS
from tests.integration.ownership.guests import Guests
from tests.integration.ownership.interrupted import (
    BOOT,
    CAPTURE,
    DEBUGGER,
    DETACH,
    INSTALL,
    KEY,
    REPROVISION,
    RETAINED,
    SYSRQ,
    Change,
    Dsns,
    each,
    end_call,
    install_refused,
    killed_during,
    open_change,
    run_change,
    running,
)

_TEARDOWN = REPROVISION[0]


async def _goes_on(world: Scene, guests: Guests, change: Change, *, killed: bool) -> None:
    """Expect that the hold is over, and that the next worker does only what is still needed.

    ``killed`` says that the caller is gone, and not only its database sessions.
    """
    result = "partial" if killed and change is KEY else "completed"
    gdb_lost = killed and change in DEBUGGER
    done = [*change.before, (change.call.value, result)]
    assert await recorded(world) == done
    assert await world.work() is not None, "the job was not released"
    # An install, a boot and a capture are safe to repeat, and their job was not saved as done.
    if change in (INSTALL, BOOT, CAPTURE) or (change is KEY and result == "partial"):
        done.append((change.call.value, "completed"))
    elif change is _TEARDOWN:
        done.append(("provision", "completed"))
    elif change is DETACH or (change in DEBUGGER and not gdb_lost):
        done.append(("install", "completed"))  # it waited for the debugger
    assert await recorded(world) == done
    if change is KEY:
        assert guests.count("connected") == len(done)
    else:
        # The scene of a boot forgets the call of the install before it.
        assert len(world.accepted) == len(done) - (change is BOOT), "a call was not recorded"
    (job,) = await world.rows("SELECT state FROM jobs WHERE id = %s", world.job.id)
    # Nobody read the output of the SysRq command, and it is not sent twice.
    if gdb_lost:
        await install_refused(world)
    else:
        assert job["state"] == ("failed" if change is SYSRQ else "succeeded")
    assert await world.work() is None


async def _audited_once(world: Scene) -> None:
    """Expect one entry for each change of the debugger, with the user who caused it (#4088)."""
    tools = TOOLS | {
        EffectOperation.DEBUG_ATTACH: "debug.attach",
        EffectOperation.DEBUG_DETACH: "debug.end_session",
    }
    entries = await world.rows(
        "SELECT e.operation, a.tool, a.principal, a.object_id FROM effects e "
        "LEFT JOIN audit_log a ON a.change_id = e.id "
        "WHERE e.operation LIKE 'debug_%%' ORDER BY e.begun_at"
    )
    (session,) = await world.rows("SELECT id FROM debug_sessions")
    named = {"principal": request_context().principal, "object_id": session["id"]}
    changes = [operation for operation, _result in await recorded(world)]
    assert entries == [
        {"operation": operation, "tool": tools[EffectOperation(operation)], **named}
        for operation in changes
        if operation.startswith("debug_")
    ]
    others = await world.rows(
        "SELECT tool FROM audit_log WHERE change_id IS NULL "
        "AND object_id IN (SELECT id FROM debug_sessions)"
    )
    # Only the end of the session has another entry.
    assert others == ([{"tool": "debug.end_session"}] if "debug_detach" in changes else [])


@each([*RETAINED, *REPROVISION])
def test_losing_every_database_session_during_the_call(
    migrated_url: str, authority_role_dsns: Dsns, guests: Guests, change: Change
) -> None:
    """The caller's sessions are gone, and its change stays open until the call ends."""
    caller = "kdive_eba_server_" if change.by_server else "kdive_eba_worker_"

    async def drive(world: Scene) -> None:
        async with running(world, change, guests) as end:
            lost = await world.rows(
                "SELECT usename, pg_terminate_backend(pid) AS ended FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )
            assert any(row["usename"].startswith(caller) and row["ended"] for row in lost), lost
            await world.reconcile()
            await world.held(job=change.job_state)
            await open_change(world, change)
            end()
        if change.by_server:
            await _audited_once(world)
        await _goes_on(world, guests, change, killed=False)

    run_change(migrated_url, authority_role_dsns, guests, change, drive)


@each([*RETAINED, *REPROVISION])
def test_a_reboot_during_a_witness_outage_keeps_the_hold(
    migrated_url: str, authority_role_dsns: Dsns, guests: Guests, change: Change
) -> None:
    """The provider is done and its host has started again, but nobody has seen the caller end.

    The hold of a key change does not depend on the host, so its case shows only the outage.
    """

    async def drive(world: Scene) -> None:
        async with killed_during(world, change, guests) as witness_end:
            await end_call(world, change, guests)
            await world.reboot()
            await world.reconcile()
            await world.held(job=change.job_state)
            await open_change(world, change)
            await witness_end()
            await world.reconcile()
            await _goes_on(world, guests, change, killed=True)

    run_change(migrated_url, authority_role_dsns, guests, change, drive)
