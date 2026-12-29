"""Recovery closes an unfinished change only with both proofs (#3940)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from uuid import UUID

import pytest
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from kdive.domain.catalog.resources import ResourceKind
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import ChangeRecovery, ProviderRuntime
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.work import AcceptedWork, FaultInjectWork
from kdive.providers.infra.reaping import NullReaper
from kdive.providers.ports.work_status import (
    ChangeTarget,
    RecordedChange,
    WorkAnswer,
    WorkFound,
    WorkState,
    WorkStatusPort,
)
from kdive.reconciler import loop
from kdive.reconciler.repairs.effects import recover_unfinished_effects
from kdive.services.effects import EffectOperation
from tests.reconcile_helpers import make_reconcile_config
from tests.reconciler.conftest import connect, seed_system
from tests.support.effects import (
    BOOT_1,
    BOOT_2,
    add_incarnation,
    end_owner,
    hold_system,
    local_binding,
)

type Prove = Callable[["_Case"], Awaitable[None]]


@dataclass
class _Presence:
    defined: bool | Exception

    def is_defined(self, domain_name: str) -> bool:
        if isinstance(self.defined, Exception):
            raise self.defined
        return self.defined


@dataclass
class _Case:
    owner: AsyncConnection
    system: UUID
    effect: UUID
    worker: str
    change: RecordedChange
    name: str
    inventory: FaultInjectInventory = field(default_factory=FaultInjectInventory)
    accepted: dict[UUID, AcceptedWork] = field(default_factory=dict)
    presence: _Presence | None = None
    status: WorkStatusPort | None = None
    # What the reconciler itself reaches, and the boot it runs in.
    endpoint: str = "qemu:///system"
    own_boot: str = BOOT_1

    async def end_worker(self) -> None:
        await end_owner(self.owner, self.worker)

    async def reboot(self) -> None:
        await self.end_worker()
        await add_incarnation(self.owner, "after-reboot", local_binding(boot_id=BOOT_2))

    def runtime(self) -> ProviderRuntime:
        runtime = build_runtime(
            inventory=self.inventory,
            work=FaultInjectWork(self.inventory, accepted=self.accepted),
            invocation=ProviderInvocation.synchronous(),
        )
        if self.status is not None:
            runtime = replace(runtime, work_status=self.status)
        # Unbound, like local-libvirt, so that resolving the System keeps the presence port.
        return replace(
            runtime,
            domain_presence=self.presence,
            binding=None,
            change_recovery=ChangeRecovery(self.endpoint, lambda _exc: False),
        )

    def accept(self, steps: int | None) -> None:
        """Let the fake accept the change; end it after ``steps``, or leave it running."""
        work = FaultInjectWork(self.inventory, accepted=self.accepted, delayed=True)
        with ThreadPoolExecutor(1) as pool:
            call = pool.submit(work.run, self.change, self.system, self.name, ("destroy",))
            while not self.accepted:
                assert not call.done()
            running = dict(self.accepted)
            work.finish(self.change, steps=steps or 0)
            call.exception(timeout=10)
        if steps is None:
            self.accepted.update(running)

    async def result(self) -> tuple[str | None, str | None]:
        row = await (
            await self.owner.execute(
                "SELECT result, closed_by FROM effects WHERE id = %s", (self.effect,)
            )
        ).fetchone()
        assert row is not None
        return row[0], row[1]


def _recover(
    url: str,
    reconciler_dsn: str,
    prepare: Prove,
    *,
    operation: str = "teardown",
    local_endpoint: str | None = "qemu:///system",
) -> tuple[str | None, str | None]:
    kind = ResourceKind.FAULT_INJECT

    async def drive(boot_id: Path) -> tuple[str | None, str | None]:
        async with (
            await connect(url) as owner,
            AsyncConnectionPool(reconciler_dsn, min_size=1, max_size=1) as pool,
        ):
            system = await seed_system(owner)
            await owner.execute("UPDATE resources SET kind = %s", (kind.value,))
            effect, worker = await hold_system(
                owner, system, operation=operation, local_endpoint=local_endpoint
            )
            row = await (await owner.execute("SELECT job_id, domain_name FROM effects")).fetchone()
            assert row is not None
            change = (
                RecordedChange.without_job(effect, operation)
                if row[0] is None
                else RecordedChange(row[0], 1, operation)
            )
            case = _Case(owner, system, effect, worker, change, row[1])
            await prepare(case)
            boot_id.write_text(f"{case.own_boot}\n")
            resolver = ProviderResolver({kind: case.runtime()})
            async with pool.connection() as conn:
                closed = await recover_unfinished_effects(conn, resolver, boot_id_path=boot_id)
            result = await case.result()
            assert closed == (result[0] is not None)
            audits = await (
                await owner.execute(
                    "SELECT principal, transition FROM audit_log WHERE object_id = %s", (system,)
                )
            ).fetchall()
            recovered = [("system:reconciler", f"held->recovered:{result[0]}")]
            assert audits == (recovered if closed else [])
            async with pool.connection() as conn:
                again = await recover_unfinished_effects(conn, resolver, boot_id_path=boot_id)
            assert again == 0
            return result

    with TemporaryDirectory() as directory:
        return asyncio.run(drive(Path(directory, "boot_id")))


@pytest.fixture
def dsn(authority_role_dsns: Callable[[str], str]) -> str:
    return authority_role_dsns("kdive_reconciler")


@pytest.mark.parametrize("steps", [0, 1])
@pytest.mark.parametrize("returned", [False, True], ids=["worker-ended", "worker-returned"])
def test_a_finished_change_is_closed_with_what_the_provider_found(
    migrated_url: str, dsn: str, steps: int, returned: bool
) -> None:
    async def prepare(case: _Case) -> None:
        case.accept(steps)
        if returned:
            await case.owner.execute("UPDATE effects SET returned_at = clock_timestamp()")
        else:
            await case.end_worker()

    found = WorkFound.COMPLETED if steps else WorkFound.NOTHING
    assert _recover(migrated_url, dsn, prepare) == (found.value, "recovery")


def test_finished_work_does_not_release_a_hold_whose_worker_may_still_act(
    migrated_url: str, dsn: str
) -> None:
    async def prepare(case: _Case) -> None:
        case.accept(1)
        # The witness is silent about this worker, even though its host has rebooted since.
        await add_incarnation(case.owner, "after-reboot", local_binding(boot_id=BOOT_2))

    assert _recover(migrated_url, dsn, prepare) == (None, None)


@pytest.mark.parametrize("operation", list(EffectOperation))
def test_a_dead_worker_releases_only_the_hold_of_a_key_change(
    migrated_url: str, dsn: str, operation: EffectOperation
) -> None:
    """The provider may still act on every other change (ADR 0902, amendment of 2026-12-26)."""
    released = operation == EffectOperation.AUTHORIZE_SSH_KEY
    found = _recover(migrated_url, dsn, _Case.end_worker, operation=operation.value)
    assert found == (("partial", "recovery") if released else (None, None))


def test_a_key_change_whose_worker_may_still_act_stays_open(migrated_url: str, dsn: str) -> None:
    async def prepare(case: _Case) -> None:
        await add_incarnation(case.owner, "after-reboot", local_binding(boot_id=BOOT_2))

    key_change = EffectOperation.AUTHORIZE_SSH_KEY.value
    assert _recover(migrated_url, dsn, prepare, operation=key_change) == (None, None)


@pytest.mark.parametrize("cause", ["running", "wrong_target"])
def test_a_reboot_does_not_overrule_a_provider_that_can_answer(
    migrated_url: str, dsn: str, cause: str
) -> None:
    async def prepare(case: _Case) -> None:
        await case.reboot()
        if cause == "running":
            case.accept(None)
        else:
            case.inventory.record(case.effect, case.name)

    assert _recover(migrated_url, dsn, prepare) == (None, None)


@pytest.mark.parametrize(
    ("local_endpoint", "expected"),
    [("qemu:///system", ("unknown", "recovery")), (None, (None, None))],
    ids=["on-the-workers-host", "elsewhere"],
)
def test_a_reboot_proves_only_a_provider_on_the_workers_host_idle(
    migrated_url: str,
    dsn: str,
    local_endpoint: str | None,
    expected: tuple[str | None, str | None],
) -> None:
    found = _recover(migrated_url, dsn, _Case.reboot, local_endpoint=local_endpoint)
    assert found == expected


@pytest.mark.parametrize(
    ("operation", "defined", "expected"),
    [
        ("teardown", False, ("partial", "recovery")),
        ("teardown", True, (None, None)),
        ("provision", False, (None, None)),
    ],
)
def test_a_missing_domain_proves_only_a_teardown_idle(
    migrated_url: str,
    dsn: str,
    operation: str,
    defined: bool,
    expected: tuple[str | None, str | None],
) -> None:
    async def prepare(case: _Case) -> None:
        await case.end_worker()
        case.presence = _Presence(defined)

    assert _recover(migrated_url, dsn, prepare, operation=operation) == expected


@pytest.mark.parametrize(
    "asked", [{"endpoint": "qemu:///session uid=1000"}, {"own_boot": "boot-of-another-host"}]
)
def test_a_missing_domain_proves_nothing_when_another_daemon_was_asked(
    migrated_url: str, dsn: str, asked: dict[str, str]
) -> None:
    async def prepare(case: _Case) -> None:
        await case.end_worker()
        case.presence = _Presence(False)
        for name, value in asked.items():
            setattr(case, name, value)

    assert _recover(migrated_url, dsn, prepare) == (None, None)


class _Status:
    def __init__(self, answer: WorkAnswer) -> None:
        self._answer = answer

    def check_work(self, change: RecordedChange, target: ChangeTarget) -> WorkAnswer:
        del change, target
        return self._answer


@pytest.mark.parametrize(
    ("elsewhere", "expected"),
    [
        ({}, ("unknown", "recovery")),
        ({"endpoint": "qemu:///session uid=1000"}, (None, None)),
        ({"own_boot": "boot-of-another-host"}, (None, None)),
    ],
)
def test_an_end_without_a_result_is_believed_only_on_the_host_of_the_call(
    migrated_url: str, dsn: str, elsewhere: dict[str, str], expected: tuple[str | None, str | None]
) -> None:
    """Such an answer says only that nothing is running where it was asked."""

    async def prepare(case: _Case) -> None:
        await case.end_worker()
        case.status = _Status(WorkAnswer(WorkState.FINISHED, WorkFound.UNKNOWN))
        for name, value in elsewhere.items():
            setattr(case, name, value)

    assert _recover(migrated_url, dsn, prepare, operation="debug_continue") == expected


def test_the_reason_why_nothing_is_proved_is_logged(
    migrated_url: str, dsn: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def prepare(case: _Case) -> None:
        await case.end_worker()
        case.status = _Status(WorkAnswer(WorkState.UNKNOWN, detail="port 5 is still open"))

    assert _recover(migrated_url, dsn, prepare, operation="debug_continue") == (None, None)
    assert "stays held by its debug_continue: port 5 is still open" in caplog.text


def test_a_target_that_cannot_be_reached_stays_held(
    migrated_url: str, dsn: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def prepare(case: _Case) -> None:
        await case.reboot()
        case.presence = _Presence(ConnectionError("no route"))

    assert _recover(migrated_url, dsn, prepare) == (None, None)
    assert "stays held" in caplog.text


def test_recovery_runs_after_dead_jobs_are_settled_and_before_other_repairs() -> None:
    config = make_reconcile_config(provider_resolver=cast(ProviderResolver, object()))
    plan = loop._repair_plan(
        reaper=NullReaper(), config=config, image_publish_grace=timedelta(seconds=1)
    )
    names = [spec.name for spec in plan]
    at = names.index("recovered_effects")
    assert names.index("abandoned_jobs") < at < names.index("settled_systems")
    assert names.index("settled_systems") < names.index("stalled_tearing_down_systems")
