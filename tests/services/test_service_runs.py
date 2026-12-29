"""One run of the server or reconciler as the owner of a change without a job (#3989)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import AsyncConnection, sql
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from kdive.domain.operations.jobs import JobKind
from kdive.jobs import queue
from kdive.jobs.payloads import Authorizing, SystemPayload
from kdive.services import effects
from kdive.services.effects import EffectOperation, EffectResult
from kdive.worker_lifecycle.authority_store import CURRENT_WORKER_FENCE_PROTOCOL
from tests.conftest import _RoleDsns
from tests.reconciler.conftest import connect, seed_system
from tests.support.effects import (
    BOOT_1,
    BOOT_2,
    add_incarnation,
    add_service_run,
    credential_hash,
    hold_system,
    local_binding,
    release_hold,
)

DETACH = EffectOperation.DEBUG_DETACH
OF_SERVICES = {operation for operation in EffectOperation if operation.startswith("debug_")}
SERVICES = pytest.mark.parametrize("service", ["server", "reconciler"])
_START = "SELECT record_service_start(%s, %s, %s, %s, %s)"
_END = "SELECT record_service_end(%s)"


async def _begin(
    conn: AsyncConnection,
    system: UUID,
    credential: SecretStr,
    operation: EffectOperation = DETACH,
    change: UUID | None = None,
) -> effects.Effect:
    return await effects.begin_for_service(
        conn,
        change or uuid4(),
        system,
        "domain",
        operation,
        local_endpoint=None,
        credential=credential,
    )


def _run(
    url: str, drive: Callable[[AsyncConnection, UUID], Awaitable[None]], timeout: int = 60
) -> None:
    async def run() -> None:
        async with asyncio.timeout(timeout), await connect(url) as owner:
            await drive(owner, await seed_system(owner))

    asyncio.run(run())


async def _nothing() -> None:
    return None


async def _ended(owner: AsyncConnection, run: UUID) -> object:
    cursor = await owner.execute("SELECT ended_at FROM service_runs WHERE id = %s", (run,))
    row = await cursor.fetchone()
    assert row is not None
    return row[0]


@SERVICES
def test_a_run_owns_its_change_until_it_finishes_it_with_its_settlement(
    migrated_url: str, authority_role_dsns: _RoleDsns, service: str
) -> None:
    async def drive(owner: AsyncConnection, system: UUID) -> None:
        run, credential = await add_service_run(owner, service)
        async with await connect(authority_role_dsns(f"kdive_{service}")) as conn:
            change = await _begin(conn, system, credential)
            assert (change.service_run, change.job_id, change.claim_number, change.worker) == (
                run,
                None,
                None,
                None,
            )
            with pytest.raises(effects.SystemHeld):
                await _begin(conn, system, credential)

            async def fails() -> None:
                raise RuntimeError("settlement failed")

            with pytest.raises(RuntimeError, match="settlement failed"):
                await effects.finish(
                    conn, change, EffectResult.COMPLETED, fails, credential=credential
                )
            assert await effects.is_held(owner, system)

            async def settle() -> None:
                await conn.execute(
                    "UPDATE systems SET domain_name = 'settled' WHERE id = %s", (system,)
                )

            finish = (conn, change, EffectResult.COMPLETED, settle)
            assert await effects.finish(*finish, credential=credential)
            assert not await effects.finish(*finish, credential=credential)
        row = await (
            await owner.execute(
                "SELECT e.result, e.closed_by, s.domain_name FROM effects e, systems s"
            )
        ).fetchone()
        assert row == ("completed", "service", "settled")

    _run(migrated_url, drive)


def test_a_detach_is_not_taken_for_a_change_to_whether_the_guest_exists(migrated_url: str) -> None:
    async def drive(owner: AsyncConnection, system: UUID) -> None:
        provision, _worker = await hold_system(owner, system, operation="provision")
        await release_hold(owner, provision, result="completed")
        await hold_system(owner, system, operation="debug_detach")

        assert await effects.is_held(owner, system)
        last = await effects.last_change(owner, system)
        assert last is not None and last.id == provision
        assert await effects.current_guest(owner, system) == str(provision)
        hold = await effects.read_hold(owner, system)
        assert hold is not None and hold.effect.operation == DETACH

    _run(migrated_url, drive)


@pytest.mark.parametrize("problem", ["unknown", "ended", "other-role", "worker"])
def test_only_the_credential_of_a_running_service_in_its_own_role_starts_a_change(
    migrated_url: str,
    authority_role_dsns: _RoleDsns,
    caplog: pytest.LogCaptureFixture,
    problem: str,
) -> None:
    async def drive(owner: AsyncConnection, system: UUID) -> None:
        run, credential = await add_service_run(owner, "server")
        change = None
        role = "kdive_server"
        if problem != "worker":
            async with await connect(authority_role_dsns(role)) as conn:
                change = await _begin(conn, system, credential)
        if problem == "unknown":
            credential = SecretStr("not-a-recorded-credential")
        elif problem == "ended":
            await owner.execute(_END, (run,))
        elif problem == "other-role":
            role = "kdive_reconciler"
        else:
            credential = SecretStr("credential-of-a-worker")
            await _register_worker(owner, credential)
        async with await connect(authority_role_dsns(role)) as conn:
            with pytest.raises(effects.ServiceRunRefused) as refused:
                await _begin(conn, await seed_system(owner), credential)
            if change is not None:
                assert not await effects.record_return(
                    conn, change, EffectResult.NOTHING, credential=credential
                )
                assert await effects.is_held(owner, system)
        shown = f"{refused.value!r} {refused.value.details} {caplog.text}"
        assert credential.get_secret_value() not in shown

    _run(migrated_url, drive)


def test_a_change_is_finished_only_with_the_credential_of_its_own_run(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    """Another run that may start changes of its own, or a worker, cannot end this one."""

    async def drive(owner: AsyncConnection, system: UUID) -> None:
        _run_id, credential = await add_service_run(owner, "server")
        _other_run, other = await add_service_run(owner, "server")
        _third_run, reconciler = await add_service_run(owner, "reconciler")
        worker = SecretStr("credential-of-a-worker")
        await _register_worker(owner, worker)
        async with await connect(authority_role_dsns("kdive_server")) as conn:
            change = await _begin(conn, system, credential)
            finish = (change, EffectResult.COMPLETED)
            assert await _begin(conn, await seed_system(owner), other)
            assert not await effects.finish(conn, *finish, _nothing, credential=other)
            for result in (None, EffectResult.NOTHING):
                assert not await effects.record_return(conn, change, result, credential=other)
        async with await connect(authority_role_dsns("kdive_reconciler")) as conn:
            assert not await effects.record_return(conn, *finish, credential=reconciler)
        async with await connect(authority_role_dsns("kdive_worker")) as conn:
            query = "SELECT record_effect_return(%s, %s, 'completed')"
            args = (change.id, credential_hash(worker))
            assert await (await conn.execute(query, args)).fetchone() == (False,)
        hold = await effects.read_hold(owner, system)
        assert hold is not None and hold.effect.returned_at is None

    _run(migrated_url, drive)


async def _register_worker(owner: AsyncConnection, credential: SecretStr) -> None:
    await owner.execute(
        "SELECT register_worker_incarnation('worker', 'local', %s, %s, %s)",
        (Jsonb(local_binding()), credential_hash(credential), CURRENT_WORKER_FENCE_PROTOCOL),
    )


def test_a_service_credential_does_not_make_a_worker(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    """Not even with the database role of a worker, which the services do not have."""

    async def drive(owner: AsyncConnection, system: UUID) -> None:
        run, credential = await add_service_run(owner, "server")
        payload = SystemPayload(system_id=str(system))
        auth = Authorizing(principal="user-1", agent_session="s", project="proj")
        job = await queue.enqueue(owner, JobKind.PROVISION, payload, auth, "one")
        digest = credential_hash(credential)
        claim = "SELECT * FROM claim_worker_job(%s, %s, interval '1 minute', %s)"
        claim_args = (str(run), digest, [job.dispatch_lane])
        authenticate = "SELECT * FROM authenticate_worker_incarnation(%s)"
        async with await connect(authority_role_dsns("kdive_worker")) as worker:
            assert await (await worker.execute(authenticate, (digest,))).fetchall() == []
            assert await (await worker.execute(claim, claim_args)).fetchall() == []
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                await _begin(worker, system, credential)
        for role in ("kdive_server", "kdive_reconciler"):
            async with await connect(authority_role_dsns(role)) as service:
                for query, args in ((authenticate, (digest,)), (claim, claim_args)):
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        await service.execute(query, args)
        row = await (await owner.execute("SELECT state, claim_number FROM jobs")).fetchone()
        assert row == ("queued", 0)

    _run(migrated_url, drive)


def test_a_service_makes_only_its_own_kind_of_change(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    async def drive(owner: AsyncConnection, system: UUID) -> None:
        _run_id, credential = await add_service_run(owner, "server")
        async with await connect(authority_role_dsns("kdive_server")) as conn:
            for operation in set(EffectOperation) - OF_SERVICES:
                with pytest.raises(psycopg.errors.CheckViolation, match="effects_one_owner"):
                    await _begin(conn, system, credential, operation)
            for operation in OF_SERVICES:
                change = await _begin(conn, system, credential, operation)
                await release_hold(owner, change.id)

    _run(migrated_url, drive)


@pytest.mark.parametrize("operation", list(EffectOperation))
@pytest.mark.parametrize("owners", ["job", "service", "both", "neither", "half-a-job"])
def test_a_change_has_exactly_the_owner_that_its_operation_needs(
    migrated_url: str, operation: EffectOperation, owners: str
) -> None:
    async def drive(owner: AsyncConnection, system: UUID) -> None:
        job_change, _worker = await hold_system(owner, system)
        await release_hold(owner, job_change)
        run, _credential = await add_service_run(owner, "server")
        with_job, with_run = owners in ("job", "both", "half-a-job"), owners in ("service", "both")
        statement = (
            "INSERT INTO effects (system_id, operation, domain_name, job_id, worker, claim_number, "
            "service_run) SELECT system_id, %s, 'd', CASE WHEN %s THEN job_id END, "
            "CASE WHEN %s THEN worker END, CASE WHEN %s THEN 1 END, CASE WHEN %s THEN %s::uuid END "
            "FROM effects"
        )
        args = (operation.value, with_job, with_job, owners in ("job", "both"), with_run, run)
        if owners == ("service" if operation in OF_SERVICES else "job"):
            await owner.execute(statement, args)
        else:
            with pytest.raises(psycopg.errors.CheckViolation, match="effects_one_owner"):
                await owner.execute(statement, args)

    _run(migrated_url, drive)


def test_an_ended_run_is_final(migrated_url: str, authority_role_dsns: _RoleDsns) -> None:
    async def drive(owner: AsyncConnection, _system: UUID) -> None:
        run, digest = uuid4(), b"d" * 32
        facts = (run, "server", "host-a", BOOT_1, digest)
        async with await connect(authority_role_dsns("kdive_lifecycle_witness")) as witness:

            async def end(which: UUID) -> object:
                return await (await witness.execute(_END, (which,))).fetchone()

            assert await end(run) == (False,)
            await witness.execute(_START, facts)
            await witness.execute(_START, facts)  # the reply to the first was lost
            changed = [
                (run, "reconciler", "host-a", BOOT_1, digest),
                (run, "server", "host-b", BOOT_1, digest),
                (run, "server", "host-a", BOOT_2, digest),
                (run, "server", "host-a", BOOT_1, b"e" * 32),
                (uuid4(), "server", "host-a", BOOT_1, digest),
            ]
            for other in changed:
                with pytest.raises(psycopg.errors.UniqueViolation) as refused:
                    await witness.execute(_START, other)
                assert digest.hex() not in str(refused.value)
            assert await _ended(owner, run) is None

            assert await end(run) == (True,)
            first = await _ended(owner, run)
            assert first is not None
            assert await end(run) == (True,)
            assert await _ended(owner, run) == first
            with pytest.raises(psycopg.errors.UniqueViolation):
                await witness.execute(_START, facts)
            assert await _ended(owner, run) == first

    _run(migrated_url, drive)


@pytest.mark.parametrize(
    "facts",
    [
        ("worker", "host-a", BOOT_1, b"d" * 32),
        ("server", "", BOOT_1, b"d" * 32),
        ("server", "host-a", "", b"d" * 32),
        ("server", "host-a", BOOT_1.replace("-", ""), b"d" * 32),
        ("server", "host-a", BOOT_1.replace("1", "A"), b"d" * 32),
        ("server", "host-a", f"{BOOT_1}\n", b"d" * 32),
        ("server", "host-a", BOOT_1, b"short"),
    ],
    ids=["service", "host", "no-boot", "undashed-boot", "uppercase-boot", "boot-newline", "hash"],
)
def test_a_start_without_usable_facts_is_refused(
    migrated_url: str, facts: tuple[object, ...]
) -> None:
    async def drive(owner: AsyncConnection, _system: UUID) -> None:
        with pytest.raises(psycopg.errors.CheckViolation):
            await owner.execute(_START, (uuid4(), *facts))

    _run(migrated_url, drive)


async def _wait_until_blocked(owner: AsyncConnection, waiter: AsyncConnection) -> None:
    query = "SELECT cardinality(pg_blocking_pids(%s))"
    while (await (await owner.execute(query, (waiter.info.backend_pid,))).fetchone()) == (0,):
        await asyncio.sleep(0.01)


@pytest.mark.parametrize("call", ["begin", "return"])
@pytest.mark.parametrize("first", ["service", "end"])
def test_the_end_of_a_run_and_its_last_write_do_not_pass_each_other(
    migrated_url: str, authority_role_dsns: _RoleDsns, call: str, first: str
) -> None:
    """The write is saved before the end is, or it is refused."""

    async def drive(owner: AsyncConnection, system: UUID) -> None:
        run, credential = await add_service_run(owner, "server")
        async with (
            await connect(authority_role_dsns("kdive_server")) as service,
            await connect(authority_role_dsns("kdive_lifecycle_witness")) as witness,
        ):
            change = await _begin(service, system, credential) if call == "return" else None

            async def write() -> bool:
                async with service.transaction():
                    if change is not None:
                        return await effects.record_return(
                            service, change, EffectResult.COMPLETED, credential=credential
                        )
                    with suppress(effects.ServiceRunRefused):
                        await _begin(service, system, credential)
                        return True
                    return False

            async def end() -> bool:
                async with witness.transaction():
                    await witness.execute(_END, (run,))
                return True

            leader, follower = (service, witness) if first == "service" else (witness, service)
            async with leader.transaction():
                led = await (write() if first == "service" else end())
                waiting = asyncio.create_task(end() if first == "service" else write())
                await _wait_until_blocked(owner, follower)
                assert await _ended(owner, run) is None
            followed = await waiting
            wrote = led if first == "service" else followed
            assert wrote is (first == "service")
            assert await _ended(owner, run) is not None
            saved = await (await owner.execute("SELECT closed_by FROM effects")).fetchall()
            before: list[tuple[str | None]] = [(None,)] if call == "return" else []
            after = [("service",)] if call == "return" else [(None,)]
            assert saved == (after if wrote else before)

    _run(migrated_url, drive)


_FUNCTIONS = {
    "record_service_start(uuid,text,text,text,bytea)": {"kdive_lifecycle_witness"},
    "record_service_end(uuid)": {"kdive_lifecycle_witness"},
    "lock_service_run(bytea)": set(),
    "begin_service_effect(uuid,bytea,uuid,text,text,text,text,text,uuid)": {
        "kdive_server",
        "kdive_reconciler",
    },
    "record_service_effect_return(uuid,bytea,text)": {"kdive_server", "kdive_reconciler"},
    "own_service_run(bytea)": {"kdive_server"},
    "service_run_ended(uuid)": {"kdive_server", "kdive_worker", "kdive_reconciler"},
}
_CLOSE = {("UPDATE", column) for column in ("closed_at", "result", "closed_by")}
_ROLES = ("kdive_server", "kdive_worker", "kdive_reconciler", "kdive_lifecycle_witness")


def test_each_role_may_use_exactly_its_own_part(migrated_url: str) -> None:
    with psycopg.connect(migrated_url) as conn:
        functions = {
            row[0]
            for row in conn.execute(
                "SELECT oid::regprocedure::text FROM pg_proc "
                "WHERE pronamespace = 'public'::regnamespace AND proname LIKE '%service%'"
            )
        }
        assert functions == set(_FUNCTIONS)
        for function, roles in _FUNCTIONS.items():
            allowed = conn.execute(
                "SELECT r FROM unnest(%s::text[] || 'public'::text) AS r "
                "WHERE has_function_privilege(r, %s, 'EXECUTE')",
                (list(_ROLES), function),
            ).fetchall()
            assert {row[0] for row in allowed} == roles, function

        for table in ("service_runs", "effect_owners", "effects"):
            columns = conn.execute(
                sql.SQL("SELECT * FROM {} LIMIT 0").format(sql.Identifier(table))
            ).description
            assert columns is not None
            for role in _ROLES:
                granted = {
                    (privilege, column.name)
                    for privilege in ("SELECT", "INSERT", "UPDATE")
                    for column in columns
                    if conn.execute(
                        "SELECT has_column_privilege(%s, %s, %s, %s)",
                        (role, table, column.name, privilege),
                    ).fetchone()
                    == (True,)
                }
                expected: set[tuple[str, str]] = set()
                if table == "effects" and role != "kdive_lifecycle_witness":
                    expected = {("SELECT", column.name) for column in columns}
                    expected |= _CLOSE if role != "kdive_worker" else set()
                assert granted == expected, (role, table)
                assert conn.execute(
                    "SELECT has_table_privilege(%s, %s, 'DELETE, TRUNCATE')", (role, table)
                ).fetchone() == (False,)


def test_a_change_of_a_service_limits_how_long_a_lost_client_keeps_its_run_open(
    migrated_url: str,
) -> None:
    async def drive(owner: AsyncConnection, system: UUID) -> None:
        async def limit() -> object:
            row = await (await owner.execute("SHOW idle_in_transaction_session_timeout")).fetchone()
            return row and row[0]

        _run_id, credential = await add_service_run(owner, "server")
        usual = await limit()
        async with owner.transaction():
            change = await _begin(owner, system, credential)
            assert await limit() == "10s" != usual
        assert await limit() == usual
        async with owner.transaction():
            await effects.record_return(owner, change, None, credential=credential)
            assert await limit() == "10s"

    _run(migrated_url, drive)


def test_a_call_that_a_service_is_making_is_not_shown_as_stalled(migrated_url: str) -> None:
    async def drive(owner: AsyncConnection, system: UUID) -> None:
        run, credential = await add_service_run(owner, "server")
        change = await _begin(owner, system, credential)
        assert await effects.read_stalled_hold(owner, system) is None
        await owner.execute(
            "UPDATE effects SET begun_at = begun_at - interval '6 minutes' WHERE id = %s",
            (change.id,),
        )
        stalled = await effects.read_stalled_hold(owner, system)
        assert stalled is not None
        recovery = stalled.recovery()
        missing, step = recovery["missing_evidence"], str(recovery["next_step"])
        assert missing == ["service_ended", "provider_idle"]
        assert "start it again" in step and "worker" not in step
        await owner.execute("UPDATE effects SET begun_at = now() WHERE id = %s", (change.id,))
        await owner.execute(_END, (run,))
        ended = await effects.read_stalled_hold(owner, system)
        assert ended is not None
        assert ended.recovery()["missing_evidence"] == ["provider_idle"]

    _run(migrated_url, drive)


@pytest.mark.parametrize("boot_id", [BOOT_1, "", None])
def test_only_a_recorded_boot_id_lets_a_reboot_be_recognized(
    migrated_url: str, boot_id: str | None
) -> None:
    async def drive(owner: AsyncConnection, _system: UUID) -> None:
        binding = local_binding(boot_id=boot_id or "")
        if boot_id is None:
            del binding["boot_id"]
        await add_incarnation(owner, "worker-a", binding)
        found = await effects.worker_has_boot_id(owner, credential=SecretStr("worker-a"))
        assert found is (boot_id == BOOT_1)

    _run(migrated_url, drive)


def test_only_the_services_that_close_a_change_may_name_it_in_an_audit_entry(
    migrated_url: str,
) -> None:
    with psycopg.connect(migrated_url) as conn:
        rows = conn.execute(
            "SELECT role, name FROM unnest(%s::text[]) AS role, "
            "unnest(ARRAY['change_id', 'on_behalf_of']) AS name "
            "WHERE has_column_privilege(role, 'audit_log', name, 'INSERT') "
            "OR has_column_privilege(role, 'audit_log', name, 'UPDATE') ORDER BY 1, 2",
            (list(_ROLES),),
        ).fetchall()
    columns = ("change_id", "on_behalf_of")
    assert rows == [(r, c) for r in ("kdive_reconciler", "kdive_server") for c in columns]
