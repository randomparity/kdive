"""The shared change service, on real Postgres and as the worker's own database role (#3940)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from itertools import product
from typing import cast
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from kdive.domain.capacity.state import RunState, SystemState
from kdive.domain.errors import CategorizedError
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs import queue
from kdive.jobs.payloads import Authorizing, SystemPayload, TeardownPayload
from kdive.services import effects
from kdive.services.effects import EffectOperation, EffectResult
from tests.conftest import _RoleDsns
from tests.reconciler.conftest import connect, seed_run, seed_system
from tests.support.effects import (
    BOOT_1,
    BOOT_2,
    add_incarnation,
    add_service_run,
    end_incarnation,
    hold_system,
    local_binding,
    release_hold,
)
from tests.support.worker_fence import (
    dequeue_as_current_worker,
    incarnation_credential,
    register_worker,
)

_AUTH = Authorizing(principal="user-1", agent_session="s", project="proj")
_CREDENTIAL = incarnation_credential("worker")
type Check = Callable[[AsyncConnection, AsyncConnection, Job, UUID], Awaitable[None]]


async def _claimed(conn: AsyncConnection, system: UUID, *, kind: JobKind) -> Job:
    await queue.enqueue(conn, kind, SystemPayload(system_id=str(system)), _AUTH, str(uuid4()))
    job = await dequeue_as_current_worker(conn, "worker")
    assert job is not None
    return job


async def _begin(
    conn: AsyncConnection,
    job: Job,
    system: UUID,
    *,
    operation: EffectOperation = EffectOperation.PROVISION,
    credential: SecretStr = _CREDENTIAL,
) -> effects.Effect:
    return await effects.begin(
        conn, job, system, "domain", operation, local_endpoint=None, credential=credential
    )


def _run(url: str, dsns: _RoleDsns, check: Check) -> None:
    """Run ``check`` with an owner connection, a worker-role connection and a claimed job."""

    async def drive() -> None:
        async with (
            await connect(url) as owner,
            await AsyncConnection.connect(dsns("kdive_worker")) as worker,
        ):
            system = await seed_system(owner, system_state=SystemState.PROVISIONING)
            job = await _claimed(owner, system, kind=JobKind.PROVISION)
            await check(owner, worker, job, system)

    asyncio.run(drive())


async def _state(conn: AsyncConnection, system: UUID) -> str:
    row = await (
        await conn.execute("SELECT state FROM systems WHERE id = %s", (system,))
    ).fetchone()
    assert row is not None
    return row[0]


async def _row(conn: AsyncConnection, effect: effects.Effect) -> tuple[bool, str | None]:
    row = await (
        await conn.execute(
            "SELECT returned_at IS NOT NULL, result FROM effects WHERE id = %s", (effect.id,)
        )
    ).fetchone()
    assert row is not None
    return row[0], row[1]


def _make_ready(conn: AsyncConnection, system: UUID) -> Callable[[], Awaitable[None]]:
    async def settle() -> None:
        await conn.execute("UPDATE systems SET state = 'ready' WHERE id = %s", (system,))

    return settle


def test_a_change_holds_its_system_until_it_is_finished_with_its_settlement(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    async def check(owner: AsyncConnection, worker: AsyncConnection, job: Job, system: UUID):
        effect = await _begin(worker, job, system)
        assert worker.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        with pytest.raises(effects.SystemHeld):
            await effects.require_free(owner, system)

        settle = _make_ready(worker, system)
        args = (worker, effect, EffectResult.COMPLETED, settle)
        assert await effects.finish(*args, credential=_CREDENTIAL)

        assert await _row(owner, effect) == (True, "completed")
        assert await _state(owner, system) == "ready"
        await effects.require_free(owner, system)
        assert not await effects.finish(*args, credential=_CREDENTIAL), "finished twice"

    _run(migrated_url, authority_role_dsns, check)


def test_a_lost_reply_to_the_end_does_not_change_what_was_saved(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    """The database committed the end, and the worker saves its return again."""

    async def check(owner: AsyncConnection, worker: AsyncConnection, job: Job, system: UUID):
        effect = await _begin(worker, job, system)
        settle = _make_ready(worker, system)
        assert await effects.finish(
            worker, effect, EffectResult.COMPLETED, settle, credential=_CREDENTIAL
        )

        unsaved = effects.ReturnUnsaved(effect, EffectResult.NOTHING)
        await unsaved.save(worker, credential=_CREDENTIAL)

        assert await _row(owner, effect) == (True, "completed")

    _run(migrated_url, authority_role_dsns, check)


def test_a_failed_settlement_leaves_the_change_unfinished(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    async def check(owner: AsyncConnection, worker: AsyncConnection, job: Job, system: UUID):
        effect = await _begin(worker, job, system)
        settle = _make_ready(worker, system)

        async def fail() -> None:
            await settle()
            raise RuntimeError("settlement failed")

        with pytest.raises(RuntimeError, match="settlement failed"):
            await effects.finish(
                worker, effect, EffectResult.COMPLETED, fail, credential=_CREDENTIAL
            )
        assert await _row(owner, effect) == (False, None)
        assert await _state(owner, system) == "provisioning"

    _run(migrated_url, authority_role_dsns, check)


@pytest.mark.parametrize("result", [None, EffectResult.PARTIAL])
def test_a_worker_whose_lease_expired_may_only_record_its_own_return(
    migrated_url: str, authority_role_dsns: _RoleDsns, result: EffectResult | None
) -> None:
    async def check(owner: AsyncConnection, worker: AsyncConnection, job: Job, system: UUID):
        effect = await _begin(worker, job, system)
        await owner.execute(
            "UPDATE jobs SET lease_expires_at = now() - interval '1 second' WHERE id = %s",
            (job.id,),
        )
        settle = _make_ready(worker, system)

        assert not await effects.finish(
            worker, effect, EffectResult.COMPLETED, settle, credential=_CREDENTIAL
        )
        assert await _row(owner, effect) == (False, None)
        assert await _state(owner, system) == "provisioning"

        assert await effects.record_return(worker, effect, result, credential=_CREDENTIAL)
        assert await _row(owner, effect) == (True, result and result.value)
        assert await effects.is_held(owner, system) is (result is None)

    _run(migrated_url, authority_role_dsns, check)


@pytest.mark.parametrize(
    "loss", ["lease", "claim", "credential", "another worker's job", "ended worker"]
)
def test_a_worker_that_lost_its_job_cannot_start_a_change(
    migrated_url: str, authority_role_dsns: _RoleDsns, loss: str
) -> None:
    async def check(owner: AsyncConnection, worker: AsyncConnection, job: Job, system: UUID):
        credential = _CREDENTIAL
        if loss == "lease":
            await owner.execute(
                "UPDATE jobs SET lease_expires_at = now() - interval '1 second' WHERE id = %s",
                (job.id,),
            )
        elif loss == "claim":
            job = job.model_copy(update={"claim_number": job.claim_number + 1})
        elif loss == "another worker's job":
            credential = await register_worker(owner, "second")
            job = job.model_copy(update={"worker_id": "second"})
        elif loss == "ended worker":
            await end_incarnation(owner, "worker")
        else:
            credential = incarnation_credential("another worker")
        with pytest.raises(effects.ClaimLost):
            await _begin(worker, job, system, credential=credential)
        assert not await effects.is_held(owner, system)

    _run(migrated_url, authority_role_dsns, check)


@pytest.mark.parametrize("loss", ["claim", "credential", None])
def test_only_the_claim_that_holds_a_job_gives_it_back_to_the_queue(
    migrated_url: str, authority_role_dsns: _RoleDsns, loss: str | None
) -> None:
    async def check(owner: AsyncConnection, worker: AsyncConnection, job: Job, system: UUID):
        claim, credential = job, _CREDENTIAL
        if loss == "claim":
            claim = job.model_copy(update={"claim_number": job.claim_number + 1})
        elif loss == "credential":
            credential = incarnation_credential("another worker")

        requeued = await queue.requeue_held(worker, claim, incarnation_credential=credential)

        assert requeued is (loss is None)
        row = await (
            await owner.execute("SELECT state FROM jobs WHERE id = %s", (job.id,))
        ).fetchone()
        assert row == ("running" if loss else "queued",)

    _run(migrated_url, authority_role_dsns, check)


@pytest.mark.parametrize("loss", ["lease", "claim", None])
def test_only_a_current_claim_settles_a_change_that_was_already_completed(
    migrated_url: str, authority_role_dsns: _RoleDsns, loss: str | None
) -> None:
    async def check(owner: AsyncConnection, worker: AsyncConnection, job: Job, system: UUID):
        if loss == "lease":
            await owner.execute(
                "UPDATE jobs SET lease_expires_at = now() - interval '1 second' WHERE id = %s",
                (job.id,),
            )
        elif loss == "claim":
            await owner.execute("UPDATE jobs SET claim_number = 2 WHERE id = %s", (job.id,))
        settled = await effects.finish_without_change(
            worker, job, system, _make_ready(worker, system), credential=_CREDENTIAL
        )
        assert settled is (loss is None)
        assert await _state(owner, system) == ("provisioning" if loss else "ready")

    _run(migrated_url, authority_role_dsns, check)


def test_a_later_claim_shuts_out_the_earlier_one(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    async def check(owner: AsyncConnection, worker: AsyncConnection, job: Job, system: UUID):
        effect = await _begin(worker, job, system)
        current = await register_worker(owner, "second")
        await owner.execute(
            "UPDATE jobs SET claim_number = 2, worker_id = 'second' WHERE id = %s", (job.id,)
        )
        # The current claim cannot write the earlier claim's row either.
        for credential in (_CREDENTIAL, current):
            assert not await effects.record_return(
                worker, effect, EffectResult.NOTHING, credential=credential
            )
        later = job.model_copy(update={"claim_number": 2, "worker_id": "second"})
        with pytest.raises(effects.SystemHeld):
            await _begin(worker, later, system, credential=current)
        assert await _row(owner, effect) == (False, None)

    _run(migrated_url, authority_role_dsns, check)


def test_a_claim_does_not_miss_a_change_saved_while_it_runs(migrated_url: str) -> None:
    """The lease ends while the change is being saved, so the job looks free to a second claim."""

    async def drive() -> None:
        async with (
            await connect(migrated_url) as first,
            await connect(migrated_url) as second,
            await connect(migrated_url) as owner,
            await connect(migrated_url) as blocker,
        ):
            system = await seed_system(owner, system_state=SystemState.PROVISIONING)
            job = await _claimed(owner, system, kind=JobKind.PROVISION)
            # Reading this later job makes the claim wait, after it has looked at the first one.
            slow = await queue.enqueue(
                owner, JobKind.PROVISION, SystemPayload(system_id=str(system)), _AUTH, "slow"
            )
            await owner.execute("UPDATE jobs SET attempt = max_attempts WHERE id = %s", (slow.id,))
            free = await queue.enqueue(
                owner,
                JobKind.PROVISION,
                SystemPayload(system_id=str(await seed_system(owner))),
                _AUTH,
                "free",
            )
            await owner.execute(
                "UPDATE jobs SET lease_expires_at = clock_timestamp() + interval '3 seconds' "
                "WHERE id = %s",
                (job.id,),
            )
            before = await _job(owner, job.id)
            async with blocker.transaction():
                await blocker.execute("LOCK TABLE external_boot_authorities")
                async with first.transaction():
                    effect = await _begin(first, job, system)
                    await owner.execute(
                        "SELECT pg_sleep(GREATEST(0, EXTRACT(EPOCH FROM lease_expires_at - "
                        "clock_timestamp()) + 0.01)) FROM jobs WHERE id = %s",
                        (job.id,),
                    )
                    claim = asyncio.create_task(dequeue_as_current_worker(second, "second"))
                    await _wait_for_lock(owner, second)
            assert await claim is None, "a held System's job was claimed"
            assert await _job(owner, job.id) == before
            following = await dequeue_as_current_worker(second, "second")
            assert following is not None and following.id == free.id
            await owner.execute("SELECT 1 FROM jobs FOR UPDATE NOWAIT")
            assert await effects.record_return(
                first, effect, EffectResult.COMPLETED, credential=_CREDENTIAL
            )

    asyncio.run(drive())


async def _job(conn: AsyncConnection, job_id: UUID) -> tuple[object, ...] | None:
    return await (await conn.execute("SELECT * FROM jobs WHERE id = %s", (job_id,))).fetchone()


async def _wait_for_lock(conn: AsyncConnection, waiter: AsyncConnection) -> None:
    async with asyncio.timeout(10):
        while True:
            row = await (
                await conn.execute(
                    "SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = %s",
                    (waiter.info.backend_pid,),
                )
            ).fetchone()
            if row == (True,):
                return
            await asyncio.sleep(0.01)


def test_a_worker_cannot_write_a_change_that_is_not_its_own(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    async def check(owner: AsyncConnection, worker: AsyncConnection, job: Job, system: UUID):
        await worker.set_autocommit(True)
        other = await seed_system(owner)
        effect_id, _ = await hold_system(owner, other)
        denied = pytest.raises(psycopg.errors.InsufficientPrivilege)
        with denied:
            await release_hold(worker, effect_id)
        with pytest.raises(psycopg.errors.InsufficientPrivilege, match="table effects"):
            await worker.execute(
                "INSERT INTO effects (system_id, job_id, claim_number, worker, operation, "
                "domain_name) VALUES (%s, %s, %s, %s, 'provision', 'domain')",
                (system, job.id, job.claim_number, job.worker_id),
            )
        with denied:
            await _begin(worker, job, await seed_system(owner))
        with denied:
            await _begin(worker, job, system, operation=EffectOperation.TEARDOWN)
        hold = await effects.last_change(worker, other)
        assert hold is not None
        assert not await effects.record_return(
            worker, hold, EffectResult.NOTHING, credential=_CREDENTIAL
        )
        assert await effects.is_held(owner, other)
        assert not await effects.is_held(owner, system)

    _run(migrated_url, authority_role_dsns, check)


@pytest.mark.parametrize("ordinary", [True, False])
def test_a_running_change_is_not_a_stalled_one(
    migrated_url: str, authority_role_dsns: _RoleDsns, ordinary: bool
) -> None:
    async def check(owner: AsyncConnection, worker: AsyncConnection, job: Job, system: UUID):
        await _begin(worker, job, system)
        if not ordinary:
            await owner.execute(
                "UPDATE jobs SET lease_expires_at = now() - interval '1 second' WHERE id = %s",
                (job.id,),
            )
        assert (await effects.read_stalled_hold(owner, system) is None) is ordinary
        assert await effects.read_hold(owner, system) is not None

    _run(migrated_url, authority_role_dsns, check)


@pytest.mark.parametrize("operation", ["teardown", "debug_detach"])
def test_a_change_is_tied_to_the_boot_it_was_made_in(
    migrated_url: str, authority_role_dsns: _RoleDsns, operation: str
) -> None:
    async def drive() -> None:
        async with (
            await connect(migrated_url) as owner,
            await AsyncConnection.connect(authority_role_dsns("kdive_reconciler")) as reconciler,
        ):
            system = await seed_system(owner)
            await hold_system(owner, system, operation=operation)
            hold = await effects.read_hold(reconciler, system)
            assert hold is not None
            change = hold.effect
            assert await effects.made_in_boot(reconciler, change, BOOT_1)
            assert not await effects.made_in_boot(reconciler, change, BOOT_2)

    asyncio.run(drive())


@pytest.mark.parametrize("operation", ["teardown", "debug_detach"])
def test_only_one_unfinished_change_fits_a_system(migrated_url: str, operation: str) -> None:
    async def drive() -> None:
        async with await connect(migrated_url) as conn:
            system, other = await seed_system(conn), await seed_system(conn)
            effect_id, _ = await hold_system(conn, system, operation=operation)
            await hold_system(conn, other)
            with pytest.raises(psycopg.errors.UniqueViolation):
                await hold_system(conn, system)
            await release_hold(conn, effect_id)
            await hold_system(conn, system)

    asyncio.run(drive())


@pytest.mark.parametrize("operation", ["teardown", "debug_detach"])
def test_a_held_systems_job_waits_without_using_an_attempt(
    migrated_url: str, operation: str
) -> None:
    async def drive() -> None:
        async with await connect(migrated_url) as conn:
            held, free = await seed_system(conn), await seed_system(conn)
            effect_id, _ = await hold_system(conn, held, operation=operation)
            for system in (held, free):
                payload = TeardownPayload(system_id=str(system))
                await queue.enqueue(conn, JobKind.TEARDOWN, payload, _AUTH, str(uuid4()))
            claimed = await dequeue_as_current_worker(conn, "worker", lease=timedelta(minutes=5))
            assert claimed is not None and claimed.payload["system_id"] == str(free)
            assert await dequeue_as_current_worker(conn, "worker") is None
            waiting = await (
                await conn.execute("SELECT attempt, claim_number FROM jobs WHERE state = 'queued'")
            ).fetchone()
            assert waiting == (0, 0)

            await release_hold(conn, effect_id)
            claimed = await dequeue_as_current_worker(conn, "worker")
            assert claimed is not None and claimed.payload["system_id"] == str(held)

    asyncio.run(drive())


# Every kind is listed on one side, so a new kind must be placed before this passes.
_WAITS = {
    JobKind.PROVISION,
    JobKind.REPROVISION,
    JobKind.TEARDOWN,
    JobKind.INSTALL,
    JobKind.BOOT,
    JobKind.POWER,
    JobKind.FORCE_CRASH,
    JobKind.DIAGNOSTIC_SYSRQ,
    JobKind.SNAPSHOT,
    JobKind.RESTORE,
    JobKind.DELETE_SNAPSHOT,
    JobKind.PLUG_DEVICE,
    JobKind.UNPLUG_DEVICE,
    JobKind.FORCE_UNPLUG_DEVICE,
    JobKind.AUTHORIZE_SSH_KEY,
    JobKind.CAPTURE_VMCORE,
    JobKind.CAPTURE_TRAFFIC,
}
_DOES_NOT_CHANGE_A_SYSTEM = {
    JobKind.BUILD,
    JobKind.IMAGE_BUILD,
    JobKind.BUILD_INSTALL_BOOT,
    JobKind.DIAGNOSTICS_WORKER_CHECK,
    JobKind.CONSOLE_ROTATE,
    JobKind.CHECK_SSH_REACHABLE,
    JobKind.WATCH_FOR_CRASH,
    JobKind.RECLAIM_INVESTIGATION_ROOTFS,
    JobKind.REMOTE_MODULE_VOLUME_REAP,
    JobKind.RESOLVE_RECOVERY_ORPHAN,
    JobKind.OBSERVE_STRANDED_ACTIVATION,
}


def test_every_job_kind_that_changes_a_system_waits(migrated_url: str) -> None:
    assert set(JobKind) == _WAITS | _DOES_NOT_CHANGE_A_SYSTEM

    async def drive() -> None:
        async with await connect(migrated_url) as conn:
            system = await seed_system(conn)
            await hold_system(conn, system)
            for marker in ("", "external_boot_authority_v1", "authority_system_v1"):
                rows = await conn.execute(
                    "SELECT kind FROM unnest(%s::text[]) AS kind WHERE public.job_hold(kind, "
                    "jsonb_build_object('system_id', %s::text, %s::text, true)) IS NOT NULL",
                    ([kind.value for kind in JobKind], str(system), marker or "other"),
                )
                waiting = {JobKind(row[0]) for row in await rows.fetchall()}
                assert waiting == (set() if marker else _WAITS)

    asyncio.run(drive())


@pytest.mark.parametrize(
    ("host", "boot", "rebooted"),
    [
        (None, "", False),
        ("host-a", BOOT_1, False),
        ("host-b", BOOT_2, False),
        ("host-a", BOOT_2, True),
    ],
    ids=["no-later-run", "same-boot", "another-host", "same-host-rebooted"],
)
@pytest.mark.parametrize("later", ["worker", "reconciler"])
@pytest.mark.parametrize("operation", ["teardown", "debug_detach"])
def test_a_reboot_is_proved_only_by_a_later_run_on_the_same_host(
    migrated_url: str,
    authority_role_dsns: _RoleDsns,
    operation: str,
    later: str,
    host: str | None,
    boot: str,
    rebooted: bool,
) -> None:
    async def drive() -> None:
        async with (
            await connect(migrated_url) as owner,
            await AsyncConnection.connect(authority_role_dsns("kdive_server")) as server,
        ):
            system = await seed_system(owner)
            # A run that is already there when the change begins proves nothing.
            await add_incarnation(owner, "earlier", local_binding(boot_id="boot-0"))
            await hold_system(owner, system, operation=operation)
            if host is not None and later == "worker":
                await add_incarnation(owner, "later", local_binding(host=host, boot_id=boot))
            elif host is not None:
                await add_service_run(owner, later, host=host, boot_id=boot)
            hold = await effects.read_hold(server, system)
            assert hold is not None
            assert (hold.worker_ended, hold.host_rebooted) == (False, rebooted)

    asyncio.run(drive())


@pytest.mark.parametrize("empty", ["host", "boot_id"])
def test_a_worker_without_a_host_or_boot_id_neither_proves_nor_has_a_reboot(
    migrated_url: str, empty: str
) -> None:
    async def drive() -> None:
        async with await connect(migrated_url) as owner:
            system = await seed_system(owner)
            _change, worker = await hold_system(owner, system)
            # Every other fact would prove a reboot.
            nameless = {**local_binding(boot_id=BOOT_2), empty: ""}
            await add_incarnation(owner, "nameless", nameless)
            held = [await effects.read_hold(owner, system)]
            await add_incarnation(owner, "later", local_binding(boot_id="boot-3"))
            held.append(await effects.read_hold(owner, system))
            await owner.execute(
                "UPDATE worker_incarnations SET authority_binding = authority_binding || %s "
                "WHERE incarnation = %s",
                (Jsonb({empty: ""}), worker),
            )
            held.append(await effects.read_hold(owner, system))
            assert [hold and hold.host_rebooted for hold in held] == [False, True, False]

    asyncio.run(drive())


def test_a_reboot_proves_nothing_about_a_provider_elsewhere(migrated_url: str) -> None:
    async def drive() -> None:
        async with await connect(migrated_url) as owner:
            system = await seed_system(owner)
            await hold_system(owner, system, local_endpoint=None)
            await add_incarnation(owner, "later", local_binding(boot_id=BOOT_2))
            hold = await effects.read_hold(owner, system)
            assert hold is not None and not hold.host_rebooted
            assert "provider_idle" in cast(list[str], hold.recovery()["missing_evidence"])

    asyncio.run(drive())


def test_the_hold_of_a_key_change_waits_only_for_the_end_of_its_worker(migrated_url: str) -> None:
    async def drive() -> None:
        async with await connect(migrated_url) as owner:
            system = await seed_system(owner)
            _change, worker = await hold_system(
                owner, system, operation="authorize_ssh_key", local_endpoint=None
            )
            shown = []
            for _ in range(2):
                hold = await effects.read_hold(owner, system)
                assert hold is not None
                recovery = hold.recovery()
                shown.append((recovery["missing_evidence"], recovery["next_step"]))
                await end_incarnation(owner, worker)
            assert shown[0][0] == ["worker_ended"]
            assert "worker recovery" in cast(str, shown[0][1])
            assert shown[1] == ([], "Wait for the reconciler to release the hold.")

    asyncio.run(drive())


def test_a_hold_is_a_conflict_that_names_only_the_system() -> None:
    system = uuid4()
    error: CategorizedError = effects.SystemHeld(system)
    assert error.category.value == "conflict"
    assert error.details == {"reason": "system_held", "system_id": str(system)}


def test_a_database_error_while_beginning_is_not_taken_as_a_refusal(migrated_url: str) -> None:
    async def drive() -> None:
        async with await connect(migrated_url) as conn:
            system = await seed_system(conn, system_state=SystemState.PROVISIONING)
            job = await _claimed(conn, system, kind=JobKind.PROVISION)
            with pytest.raises(effects.BeginUnconfirmed) as raised:
                async with effects.before_call(conn, job, system):
                    raise psycopg.OperationalError("reply lost")
            assert isinstance(raised.value.__cause__, psycopg.OperationalError)
            with pytest.raises(effects.SystemHeld):
                async with effects.before_call(conn, job, system):
                    raise effects.SystemHeld(system)

    asyncio.run(drive())


def test_an_unconfirmed_begin_waits_for_a_commit_that_is_still_running(migrated_url: str) -> None:
    async def drive() -> None:
        async with await connect(migrated_url) as late, await connect(migrated_url) as conn:
            system = await seed_system(late, system_state=SystemState.PROVISIONING)
            job = await _claimed(late, system, kind=JobKind.PROVISION)
            unsure = effects.BeginUnconfirmed(job, system)
            async with effects.before_call(late, job, system):
                effect = await _begin(late, job, system)
                check = asyncio.create_task(unsure.save(conn, credential=_CREDENTIAL))
                done, _ = await asyncio.wait({check}, timeout=0.5)
                assert not done, "the check did not wait for the commit"
            await check
            assert await _row(late, effect) == (True, "nothing")

    asyncio.run(drive())


def test_the_change_functions_resolve_names_in_the_system_catalog_first(migrated_url: str) -> None:
    with psycopg.connect(migrated_url) as conn:
        rows = conn.execute(
            "SELECT proname, proconfig FROM pg_proc WHERE proname = ANY(%s)",
            (
                [
                    "claim_worker_job",
                    "begin_effect",
                    "record_effect_return",
                    "effect_proofs",
                    "effect_made_in_boot",
                    "requeue_held_worker_job",
                    "record_service_start",
                    "record_service_end",
                    "lock_service_run",
                    "begin_service_effect",
                    "record_service_effect_return",
                ],
            ),
        ).fetchall()
    assert len(rows) == 11
    path = "search_path=pg_catalog, pg_temp"
    extra = {"record_service_end": ["lock_timeout=5s"]}
    assert dict(rows) == {name: [path, *extra.get(name, [])] for name, _ in rows}


def test_a_job_starts_only_its_own_changes_on_its_own_system(
    migrated_url: str, authority_role_dsns: _RoleDsns
) -> None:
    """A reprovision job makes two kinds of change; a job of any other kind makes its own."""

    async def check(owner: AsyncConnection, worker: AsyncConnection, job: Job, system: UUID):
        other = await seed_system(owner)
        run = await seed_run(owner, system, run_state=RunState.SUCCEEDED)
        await owner.execute(
            "UPDATE jobs SET payload = payload || %s", (Jsonb({"run_id": str(run)}),)
        )
        allowed = set()
        for kind, operation, target in product(JobKind, EffectOperation, (system, other)):
            await owner.execute("UPDATE jobs SET kind = %s WHERE id = %s", (kind.value, job.id))
            try:
                effect = await _begin(worker, job, target, operation=operation)
            except psycopg.errors.InsufficientPrivilege as refused:
                assert "a worker may only start the change that its job names" in str(refused)
                continue
            await release_hold(owner, effect.id)
            allowed.add((kind, operation, target == system))
        assert allowed == {
            (JobKind.PROVISION, EffectOperation.PROVISION, True),
            (JobKind.TEARDOWN, EffectOperation.TEARDOWN, True),
            (JobKind.REPROVISION, EffectOperation.PROVISION, True),
            (JobKind.REPROVISION, EffectOperation.TEARDOWN, True),
            (JobKind.AUTHORIZE_SSH_KEY, EffectOperation.AUTHORIZE_SSH_KEY, True),
            (JobKind.INSTALL, EffectOperation.INSTALL, True),
            (JobKind.BOOT, EffectOperation.BOOT, True),
            (JobKind.FORCE_CRASH, EffectOperation.FORCE_CRASH, True),
            (JobKind.DIAGNOSTIC_SYSRQ, EffectOperation.DIAGNOSTIC_SYSRQ, True),
            (JobKind.CAPTURE_VMCORE, EffectOperation.CAPTURE_VMCORE, True),
        }

    _run(migrated_url, authority_role_dsns, check)


def test_the_last_change_of_a_request_is_not_one_of_an_earlier_request(migrated_url: str) -> None:
    async def drive() -> None:
        async with await connect(migrated_url) as conn:
            system = await seed_system(conn, system_state=SystemState.PROVISIONING)
            job = await _claimed(conn, system, kind=JobKind.PROVISION)
            assert await effects.last_change_of_request(conn, job.id) is None
            first = await _begin(conn, job, system)
            await release_hold(conn, first.id)
            other, _worker = await hold_system(conn, system)
            await release_hold(conn, other)
            found = await effects.last_change_of_request(conn, job.id)
            assert found is not None and found.id == first.id

            await conn.execute("UPDATE jobs SET state = 'canceled' WHERE id = %s", (job.id,))
            again, restarted = await queue.enqueue_with_status(
                conn,
                JobKind.PROVISION,
                SystemPayload(system_id=str(system)),
                _AUTH,
                job.dedup_key,
                recycle=queue.JobRecyclePolicy.TERMINAL_OR_CANCELED,
            )
            assert (again.id, restarted) == (job.id, True)
            assert await effects.last_change_of_request(conn, job.id) is None

    asyncio.run(drive())
