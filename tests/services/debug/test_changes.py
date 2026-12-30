"""Saving a debugger call before it is made, and closing it after it (#3989)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.db.repositories import DEBUG_SESSIONS
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.runtime import DebugCapabilities, ProviderRuntime
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.ports.debug import DebuggerStalled
from kdive.providers.ports.work_status import (
    ChangeTarget,
    RecordedChange,
    WorkAnswer,
    WorkFound,
    WorkState,
)
from kdive.security.authz.context import RequestContext
from kdive.services.debug import changes as debug_changes
from kdive.services.debug.changes import DebugChanges, DebugRequest, Leave
from kdive.services.effects import EffectOperation, EffectResult, SystemHeld, is_held
from tests.mcp.debug.session_support import request_context
from tests.reconciler.conftest import connect, seed_debug_session, seed_run, seed_system
from tests.support.effects import add_service_run, hold_system, release_hold

BREAKPOINT = EffectOperation.DEBUG_BREAKPOINT
REQUEST = DebugRequest("user-1", "s", "debug.set_breakpoint", "set_breakpoint")


@dataclass
class _Case:
    owner: psycopg.AsyncConnection
    changes: DebugChanges
    runtime: ProviderRuntime
    system: UUID
    session: UUID
    calls: int = 0
    gdb_gone: bool = True

    async def make(self, call: Callable[[], Any] | None = None) -> Any:
        session = await DEBUG_SESSIONS.get(self.owner, self.session)
        assert session is not None

        def count() -> Any:
            self.calls += 1
            return "answer" if call is None else call()

        return await self.changes.make(self.runtime, session, BREAKPOINT, count, REQUEST)

    async def results(self) -> list[tuple[Any, ...]]:
        cursor = await self.owner.execute(
            "SELECT operation, result, closed_by FROM effects ORDER BY begun_at"
        )
        return await cursor.fetchall()

    async def held(self) -> bool:
        return await is_held(self.owner, self.system)


@asynccontextmanager
async def _case(url: str, dsn: str) -> AsyncGenerator[_Case]:
    async with (
        asyncio.timeout(60),
        await connect(url) as owner,
        AsyncConnectionPool(dsn, min_size=1, max_size=4, open=False) as pool,
    ):
        system = await seed_system(owner)
        session = await seed_debug_session(owner, await seed_run(owner, system))
        await owner.execute("UPDATE debug_sessions SET created_at = clock_timestamp()")
        inventory = FaultInjectInventory()
        inventory.record(system, domain_name(system))
        run, credential = await add_service_run(owner, "server")
        await owner.execute("UPDATE debug_sessions SET service_run = %s", (run,))
        runtime = build_runtime(inventory=inventory, invocation=ProviderInvocation.synchronous())
        yield _Case(owner, DebugChanges(pool, credential), runtime, system, session)


def _run(url: str, dsns: Callable[[str], str], drive: Callable[[_Case], Awaitable[None]]) -> None:
    async def run() -> None:
        async with _case(url, dsns("kdive_server")) as case:
            await drive(case)

    asyncio.run(run())


def test_a_call_holds_its_system_only_while_it_runs(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def drive(case: _Case) -> None:
        def look() -> bool:
            with psycopg.connect(migrated_url) as conn:
                row = conn.execute("SELECT closed_at IS NULL FROM effects").fetchone()
                assert row is not None
                return row[0]

        assert await case.make(look) is True
        assert not await case.held()
        assert await case.results() == [("debug_breakpoint", "completed", "service")]

    _run(migrated_url, authority_role_dsns, drive)


def test_an_error_of_the_debugger_closes_the_change_as_partial(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def drive(case: _Case) -> None:
        stall = CategorizedError("no answer", category=ErrorCategory.INFRASTRUCTURE_FAILURE)

        def fail() -> None:
            raise stall

        with pytest.raises(CategorizedError) as raised:
            await case.make(fail)
        assert raised.value is stall
        assert await case.results() == [("debug_breakpoint", "partial", "service")]
        assert await _entries(case) == [_entry("set_breakpoint:partial")]
        assert await case.make() == "answer"  # the state of the guest does not count as unknown

    _run(migrated_url, authority_role_dsns, drive)


async def _detached(case: _Case) -> None:
    await case.owner.execute("UPDATE debug_sessions SET state = 'detached'")


async def _crashing(case: _Case) -> None:
    await case.owner.execute("UPDATE systems SET state = 'crashing'")


async def _leaving(case: _Case) -> None:
    await case.owner.execute(
        "INSERT INTO jobs (kind, state, max_attempts, authorizing, dedup_key) "
        "VALUES ('teardown', 'queued', 1, '{}', %s)",
        (f"{case.system}:teardown",),
    )


async def _after(case: _Case, operation: str, result: str) -> None:
    change, _owner = await hold_system(case.owner, case.system, operation=operation)
    await release_hold(case.owner, change, result=result)


async def _unknown(case: _Case) -> None:
    await _after(case, "debug_continue", "unknown")


async def _other_run(case: _Case) -> None:
    run, _credential = await add_service_run(case.owner, "server")
    await case.owner.execute("UPDATE debug_sessions SET service_run = %s", (run,))


async def _old(case: _Case) -> None:
    await case.owner.execute("UPDATE debug_sessions SET service_run = NULL")


async def _own_run_ended(case: _Case) -> None:
    await case.owner.execute("SELECT record_service_end(id) FROM service_runs")


async def _no_run(case: _Case) -> None:
    case.changes._credential = None


async def _no_recovery(case: _Case) -> None:
    case.runtime = replace(case.runtime, change_recovery=None, binding=None)


async def _no_recording(case: _Case) -> None:
    debug = case.runtime.debug
    assert debug is not None
    plain = DebugCapabilities(attach_seam=debug.attach_seam, engine=debug.engine)
    case.runtime = replace(case.runtime, debug=plain, binding=None)


@pytest.mark.parametrize(
    ("prepare", "code"),
    [
        (_detached, "not_live"),
        (_crashing, "system_not_ready"),
        (_leaving, "system_not_ready"),
        (_unknown, "debugger_result_unknown"),
        (_other_run, "session_outdated"),
        (_old, "session_outdated"),
        (_own_run_ended, "service_run_refused"),
        (_no_run, "service_run_missing"),
        (_no_recovery, "provider_change_not_recoverable"),
        (_no_recording, "provider_change_not_recoverable"),
    ],
)
def test_a_refused_call_is_neither_made_nor_saved(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    prepare: Callable[[_Case], Awaitable[None]],
    code: str,
) -> None:
    async def drive(case: _Case) -> None:
        await prepare(case)
        before = await case.results()
        with pytest.raises(CategorizedError) as refused:
            await case.make()
        details = refused.value.details
        assert details.get("code", details.get("reason")) == code
        assert case.calls == 0 and await case.results() == before

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize(
    "operation",
    ["provision", "teardown", "install", "boot", "force_crash"]
    + ["power_on", "power_off", "power_cycle", "power_reset"],
)
@pytest.mark.parametrize("result", ["completed", "partial", "nothing"])
def test_a_session_ends_with_the_guest_that_it_was_started_for(
    migrated_url: str, authority_role_dsns: Callable[[str], str], operation: str, result: str
) -> None:
    async def drive(case: _Case) -> None:
        await _after(case, operation, result)
        if result == "nothing":
            assert await case.make() == "answer"
            return
        with pytest.raises(CategorizedError) as refused:
            await case.make()
        assert refused.value.details["code"] == "session_outdated"
        await case.owner.execute("UPDATE debug_sessions SET created_at = clock_timestamp()")
        assert await case.make() == "answer"  # as a session that was started since

    _run(migrated_url, authority_role_dsns, drive)


def test_a_restart_that_was_running_when_the_session_started_makes_it_outdated(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def drive(case: _Case) -> None:
        change, _owner = await hold_system(case.owner, case.system, operation="power_reset")
        await case.owner.execute("UPDATE debug_sessions SET created_at = clock_timestamp()")
        await release_hold(case.owner, change, result="completed")
        with pytest.raises(CategorizedError) as refused:
            await case.make()
        assert refused.value.details["code"] == "session_outdated"

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("operation", ["authorize_ssh_key", "diagnostic_sysrq"])
def test_a_change_that_leaves_the_guest_running_keeps_the_session(
    migrated_url: str, authority_role_dsns: Callable[[str], str], operation: str
) -> None:
    async def drive(case: _Case) -> None:
        await _after(case, operation, "completed")
        assert await case.make() == "answer"

    _run(migrated_url, authority_role_dsns, drive)


def test_a_held_system_refuses_the_call(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def drive(case: _Case) -> None:
        await hold_system(case.owner, case.system)
        with pytest.raises(SystemHeld):
            await case.make()
        assert case.calls == 0

    _run(migrated_url, authority_role_dsns, drive)


def _losing_begin(saved: bool) -> Callable[..., Awaitable[Any]]:
    """Return a ``begin_for_service`` that loses its connection before or after it has saved."""
    begin = debug_changes.begin_for_service

    async def lose(conn: psycopg.AsyncConnection, *args: Any, **kwargs: Any) -> Any:
        if saved:
            await begin(conn, *args, **kwargs)
            await conn.execute("COMMIT")
        raise psycopg.OperationalError("connection lost")

    return lose


@pytest.mark.parametrize("saved", [True, False])
def test_a_lost_reply_to_the_save_makes_no_call_and_leaves_no_hold(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
    saved: bool,
) -> None:
    async def drive(case: _Case) -> None:
        monkeypatch.setattr(debug_changes, "begin_for_service", _losing_begin(saved))
        with pytest.raises(CategorizedError) as failed:
            await case.make()
        assert failed.value.details["reason"] == "change_not_saved"
        assert case.calls == 0
        expected = [("debug_breakpoint", "nothing", "service")] if saved else []
        assert await case.results() == expected and not await case.held()
        assert await _entries(case) == ([_entry("set_breakpoint:nothing")] if saved else [])

    _run(migrated_url, authority_role_dsns, drive)


def test_an_end_that_was_not_saved_is_saved_later(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def drive(case: _Case) -> None:
        settle, broken = debug_changes.settle_service_change, True

        async def fail(*args: Any, **kwargs: Any) -> bool:
            if broken:
                raise psycopg.OperationalError("connection lost")
            return await settle(*args, **kwargs)

        monkeypatch.setattr(debug_changes, "settle_service_change", fail)
        assert await case.make() == "answer"
        await case.changes.save_unsaved()
        assert await case.held()
        with pytest.raises(SystemHeld):
            await case.make()

        broken = False
        await case.changes.save_unsaved()
        assert await case.results() == [("debug_breakpoint", "completed", "service")]
        assert case.calls == 1 and not case.changes._unsaved

    _run(migrated_url, authority_role_dsns, drive)


async def _entries(case: _Case) -> list[tuple[Any, ...]]:
    cursor = await case.owner.execute(
        "SELECT a.principal, a.transition, a.on_behalf_of, e.requested_by, "
        "e.requested_agent_session, e.debug_session = a.object_id "
        "FROM audit_log a LEFT JOIN effects e ON e.id = a.change_id ORDER BY a.ts"
    )
    return await cursor.fetchall()


def _entry(transition: str) -> tuple[Any, ...]:
    return ("user-1", transition, None, "user-1", "s", True)


@pytest.mark.parametrize("error", [psycopg.OperationalError, ValueError])
def test_a_change_stays_open_as_long_as_its_audit_entry_is_not_saved(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
    error: type[Exception],
) -> None:
    async def drive(case: _Case) -> None:
        save = debug_changes._End.save_entry

        async def broken(*args: Any) -> None:
            await save(*args)
            raise error("not saved")

        with monkeypatch.context() as patch:
            patch.setattr(debug_changes._End, "save_entry", broken)
            assert await case.make() == "answer"
            assert await case.held() and await _entries(case) == []
        await case.changes.save_unsaved()
        assert not await case.held() and await _entries(case) == [_entry("set_breakpoint")]

    _run(migrated_url, authority_role_dsns, drive)


def test_a_lost_reply_to_the_end_does_not_repeat_the_audit_entry(
    migrated_url: str, authority_role_dsns: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def drive(case: _Case) -> None:
        save = debug_changes._End.save_entry

        async def saved_but_lost(end: Any, conn: psycopg.AsyncConnection, change: UUID) -> None:
            await save(end, conn, change)
            await conn.execute("COMMIT")
            raise psycopg.OperationalError("connection lost")

        monkeypatch.setattr(debug_changes._End, "save_entry", saved_but_lost)
        assert await case.make() == "answer"
        assert case.changes._unsaved and await _entries(case) == [_entry("set_breakpoint")]
        await case.changes.save_unsaved()
        assert not case.changes._unsaved and len(await _entries(case)) == 1
        assert await case.results() == [("debug_breakpoint", "completed", "service")]

    _run(migrated_url, authority_role_dsns, drive)


def test_a_server_from_before_the_caller_was_saved_makes_no_call(
    migrated_url: str, authority_role_dsns: Callable[[str], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def drive(case: _Case) -> None:
        async def old(conn: psycopg.AsyncConnection, *args: Any, **_kwargs: Any) -> Any:
            await conn.execute(
                "SELECT * FROM begin_service_effect(%s, ''::bytea, %s, %s, %s, NULL)",
                (args[0], args[1], args[3].value, args[2]),
            )

        monkeypatch.setattr(debug_changes, "begin_for_service", old)
        with pytest.raises(CategorizedError) as refused:
            await case.make()
        assert isinstance(refused.value.__cause__, psycopg.errors.UndefinedFunction)
        assert refused.value.details["reason"] == "change_not_saved"
        assert case.calls == 0 and await case.results() == [] and not await case.held()

    _run(migrated_url, authority_role_dsns, drive)


def test_a_recorded_caller_does_not_keep_its_session_from_being_removed(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def drive(case: _Case) -> None:
        await case.make()
        await case.owner.execute("DELETE FROM debug_sessions")
        assert await _entries(case) == [_entry("set_breakpoint")]

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("projects", [("proj",), ("another",)])
def test_only_a_member_of_the_project_is_named_as_the_caller_of_a_detach(
    migrated_url: str, authority_role_dsns: Callable[[str], str], projects: tuple[str, ...]
) -> None:
    """An entry under a project that the user is not in could never be saved."""

    async def drive(case: _Case) -> None:
        guest, _asked = await _leave(case, ctx=request_context(projects=projects))
        assert guest == "running" and not await case.held()
        assert await _entries(case) == ([_entry("detach")] if projects == ("proj",) else [])

    _run(migrated_url, authority_role_dsns, drive)


def test_the_entry_of_an_earlier_detach_does_not_say_who_ended_the_session(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def drive(case: _Case) -> None:
        for name in ("user-1", "second"):
            await _leave(case, ctx=replace(request_context(), principal=name))
        assert [entry[0] for entry in await _entries(case)] == ["user-1", "second"]

    _run(migrated_url, authority_role_dsns, drive)


def test_unsaved_ends_do_not_wait_for_each_other(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """So a lost database delays the shutdown of a server only once."""

    async def drive(case: _Case) -> None:
        together = asyncio.Barrier(3)

        async def settle(*_args: Any, **_kwargs: Any) -> bool:
            async with together:
                return True

        monkeypatch.setattr(debug_changes, "settle_service_change", settle)
        session = await DEBUG_SESSIONS.get(case.owner, case.session)
        assert session is not None
        by_server = debug_changes._Call(session, None)
        end = debug_changes._End(case.system, EffectResult.COMPLETED, by_server)
        for _ in range(3):
            case.changes._unsaved[uuid4()] = end
        await case.changes.save_unsaved()
        assert not case.changes._unsaved

    _run(migrated_url, authority_role_dsns, drive)


def _stall(case: _Case, *, reached_guest: bool = True, gone: bool = True) -> DebuggerStalled:
    cause = CategorizedError("no answer", category=ErrorCategory.INFRASTRUCTURE_FAILURE)
    case.gdb_gone = gone
    return DebuggerStalled(cause, reached_guest=reached_guest, end_gdb=lambda: case.gdb_gone)


async def _make_stalled(case: _Case, **stall: Any) -> str:
    """Make a call that gdb does not answer, and return what the caller is told."""

    def call() -> None:
        raise _stall(case, **stall)

    with pytest.raises(CategorizedError) as raised:
        await case.make(call)
    assert raised.value.details["code"] == "transport_stall"
    return str(raised.value)


def test_a_stalled_call_is_closed_as_unknown_once_the_provider_is_done(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def drive(case: _Case) -> None:
        assert "stays held" not in await _make_stalled(case)
        assert await case.results() == [("debug_breakpoint", "unknown", "service")]
        with pytest.raises(CategorizedError) as refused:
            await case.make()
        assert refused.value.details["reason"] == "debugger_result_unknown"

    _run(migrated_url, authority_role_dsns, drive)


def test_a_stalled_call_holds_its_system_until_the_provider_is_done(
    migrated_url: str, authority_role_dsns: Callable[[str], str], caplog: pytest.LogCaptureFixture
) -> None:
    async def drive(case: _Case) -> None:
        answers = [
            WorkAnswer(WorkState.UNKNOWN, detail="port 5 is still open"),
            WorkAnswer(WorkState.RUNNING),
            WorkAnswer(WorkState.WRONG_TARGET),
        ]
        asked: list[tuple[RecordedChange, ChangeTarget]] = []

        class Status:
            def check_work(self, change: RecordedChange, target: ChangeTarget) -> WorkAnswer:
                asked.append((change, target))
                if answers:
                    return answers.pop(0)
                return WorkAnswer(WorkState.FINISHED, WorkFound.UNKNOWN)

        case.runtime = replace(case.runtime, work_status=Status())
        told = await _make_stalled(case)
        assert "stays held" in told and "port 5 is still open" in told
        assert await case.results() == [("debug_breakpoint", None, None)]
        with pytest.raises(SystemHeld):
            await case.make()

        for _ in range(2):
            await case.changes.save_unsaved()
            assert await case.held()
        await case.changes.save_unsaved(shutdown=True)  # the reconciler goes on from here
        assert len(asked) == 3 and await case.held() and await _entries(case) == []

        for _ in range(2):
            await case.changes.save_unsaved()
        assert await _entries(case) == [_entry("set_breakpoint:unknown")]
        assert await case.results() == [("debug_breakpoint", "unknown", "service")]
        assert len(set(asked)) == 1 and asked[0][1].system_id == case.system
        assert asked[0][0].operation == "debug_breakpoint" and case.calls == 1
        assert not case.changes._unsaved

    _run(migrated_url, authority_role_dsns, drive)
    assert "stays held" in caplog.text


@pytest.mark.parametrize("reached_guest", [False, True])
def test_a_gdb_that_cannot_be_ended_holds_its_system(
    migrated_url: str, authority_role_dsns: Callable[[str], str], reached_guest: bool
) -> None:
    async def drive(case: _Case) -> None:
        told = await _make_stalled(case, reached_guest=reached_guest, gone=False)
        assert "gdb process could not be ended" in told
        await case.changes.save_unsaved()
        assert await case.held()
        case.gdb_gone = True
        await case.changes.save_unsaved()
        result = "unknown" if reached_guest else "partial"
        assert await case.results() == [("debug_breakpoint", result, "service")]

    _run(migrated_url, authority_role_dsns, drive)


def test_a_gdb_that_stalled_before_it_connected_needs_no_other_proof(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def drive(case: _Case) -> None:
        status = Mock(spec=["check_work"])
        case.runtime = replace(case.runtime, work_status=status)
        assert "stays held" not in await _make_stalled(case, reached_guest=False)
        assert await case.results() == [("debug_breakpoint", "partial", "service")]
        status.check_work.assert_not_called()
        assert await case.make() == "answer"

    _run(migrated_url, authority_role_dsns, drive)


def test_a_check_that_fails_proves_nothing_and_ends_neither_sweep_nor_shutdown(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def drive(case: _Case) -> None:
        status = Mock(spec=["check_work"])
        status.check_work.side_effect = RuntimeError("surprise")
        case.runtime = replace(case.runtime, work_status=status)
        assert "the check failed (RuntimeError)" in await _make_stalled(case)
        await case.changes.save_unsaved()
        assert await case.held()

    _run(migrated_url, authority_role_dsns, drive)


async def _leave(
    case: _Case,
    let_go: Callable[[Leave], None] | None = None,
    ctx: RequestContext | None = None,
) -> tuple[str, list[Leave]]:
    """End the session as the server does, and return the answer and how gdb was let go."""
    asked: list[Leave] = []

    def call(how: Leave) -> None:
        asked.append(how)
        if let_go is not None:
            let_go(how)

    return await case.changes.leave(case.runtime, case.session, call, ctx), asked


async def _ready(_case: _Case) -> None:
    """Keep the System as it was seeded."""


async def _paused(case: _Case) -> None:
    await case.owner.execute("UPDATE systems SET state = 'paused'")


async def _restoring(case: _Case) -> None:
    await case.owner.execute("UPDATE systems SET state = 'restoring'")


async def _reprovisioning(case: _Case) -> None:
    await case.owner.execute("UPDATE systems SET state = 'reprovisioning'")


async def _torn_down(case: _Case) -> None:
    await case.owner.execute("UPDATE systems SET state = 'torn_down'")


async def _lease_ended(case: _Case) -> None:
    await case.owner.execute("UPDATE allocations SET state = 'expired'")


async def _reset(case: _Case) -> None:
    await _after(case, "power_reset", "completed")


async def _powered_off(case: _Case) -> None:
    await _after(case, "power_off", "completed")


async def _booted(case: _Case) -> None:
    await _after(case, "boot", "completed")


async def _installed(case: _Case) -> None:
    await _after(case, "install", "completed")


@pytest.mark.parametrize(
    ("prepare", "how"),
    [
        (_ready, Leave.RESUME),
        (_detached, Leave.RESUME),  # the session row ends before gdb leaves
        (_other_run, Leave.RESUME),
        (_crashing, Leave.RESUME),
        (_reset, Leave.RESUME),  # the process, and so gdb's connection, is the same
        (_paused, Leave.HALTED),
        (_restoring, Leave.UNTOUCHED),
        (_reprovisioning, Leave.UNTOUCHED),
        (_torn_down, Leave.UNTOUCHED),
        (_leaving, Leave.UNTOUCHED),
        (_lease_ended, Leave.UNTOUCHED),
        (_powered_off, Leave.UNTOUCHED),
        (_booted, Leave.UNTOUCHED),
        (_installed, Leave.UNTOUCHED),
        (_unknown, Leave.UNTOUCHED),
    ],
)
def test_gdb_leaves_the_guest_as_its_system_needs_it(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    prepare: Callable[[_Case], Awaitable[None]],
    how: Leave,
) -> None:
    async def drive(case: _Case) -> None:
        await prepare(case)
        before = await case.results()
        guest, asked = await _leave(case)
        after = await case.results()
        if how is Leave.UNTOUCHED:
            assert (guest, asked, after) == ("unknown", [], before)
        else:
            assert guest == ("halted" if how is Leave.HALTED else "running") and asked == [how]
            assert after == [*before, ("debug_detach", "completed", "service")]

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("prepare", [_ready, _reprovisioning])
def test_gdb_does_not_leave_the_guest_of_a_held_system(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    prepare: Callable[[_Case], Awaitable[None]],
) -> None:
    """Also where gdb would otherwise be killed, because nobody may rely on the guest."""

    async def drive(case: _Case) -> None:
        await prepare(case)
        await hold_system(case.owner, case.system)
        with pytest.raises(SystemHeld):
            await _leave(case, Mock(side_effect=AssertionError))

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("saved", [True, False])
def test_gdb_stays_if_its_end_could_not_be_saved(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
    saved: bool,
) -> None:
    async def drive(case: _Case) -> None:
        with monkeypatch.context() as broken:
            broken.setattr(debug_changes, "begin_for_service", _losing_begin(saved))
            with pytest.raises(CategorizedError) as failed:
                await _leave(case, Mock(side_effect=AssertionError))
        assert failed.value.details["reason"] == "change_not_saved"
        assert not await case.held()
        assert (await _leave(case))[0] == "running"
        lost = [("debug_detach", "nothing", "service")] if saved else []
        assert await case.results() == [*lost, ("debug_detach", "completed", "service")]

    _run(migrated_url, authority_role_dsns, drive)


@pytest.mark.parametrize("proved", [True, False])
def test_a_gdb_that_failed_to_leave_makes_the_guest_unknown(
    migrated_url: str, authority_role_dsns: Callable[[str], str], proved: bool
) -> None:
    async def drive(case: _Case) -> None:
        def fail(_how: Leave) -> None:
            raise _stall(case, gone=proved)

        assert (await _leave(case, fail))[0] == "unknown"
        assert await case.held() is not proved
        case.gdb_gone = True
        await case.changes.save_unsaved()
        assert await case.results() == [("debug_detach", "unknown", "service")]
        with pytest.raises(CategorizedError) as refused:
            await case.make()
        assert refused.value.details["reason"] == "debugger_result_unknown"

    _run(migrated_url, authority_role_dsns, drive)


def test_a_login_without_the_role_of_the_server_starts_no_session(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def drive(case: _Case) -> None:
        async with (
            await connect(authority_role_dsns("kdive_reconciler")) as conn,
            conn.transaction(),
        ):
            with pytest.raises(CategorizedError, match="the role kdive_server") as refused:
                await case.changes.own_run(conn, case.runtime)
            # The start of a drgn-live session goes on in the same transaction.
            assert await (await conn.execute("SELECT 1")).fetchone() == (1,)
        assert refused.value.details["code"] == "service_run_refused"

    _run(migrated_url, authority_role_dsns, drive)
