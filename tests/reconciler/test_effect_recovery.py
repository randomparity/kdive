"""Recovery closes an unfinished change only with both proofs (#3940)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import cast
from uuid import UUID

import pytest
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from kdive.domain.catalog.resources import ResourceKind
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.work import AcceptedWork, FaultInjectWork
from kdive.providers.infra.reaping import NullReaper
from kdive.providers.ports.work_status import RecordedChange, WorkFound
from kdive.reconciler import loop
from kdive.reconciler.repairs.effects import recover_unfinished_effects
from tests.reconcile_helpers import make_reconcile_config
from tests.reconciler.conftest import connect, seed_system
from tests.support.effects import (
    add_incarnation,
    end_incarnation,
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

    async def end_worker(self) -> None:
        await end_incarnation(self.owner, self.worker)

    async def reboot(self) -> None:
        await self.end_worker()
        await add_incarnation(self.owner, "after-reboot", local_binding(boot_id="boot-2"))

    def runtime(self) -> ProviderRuntime:
        runtime = build_runtime(
            inventory=self.inventory,
            work=FaultInjectWork(self.inventory, accepted=self.accepted),
            invocation=ProviderInvocation.synchronous(),
        )
        # Unbound, like local-libvirt, so that resolving the System keeps the presence port.
        return replace(runtime, domain_presence=self.presence, binding=None)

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
    kind: ResourceKind = ResourceKind.FAULT_INJECT,
) -> tuple[str | None, str | None]:
    async def drive() -> tuple[str | None, str | None]:
        async with (
            await connect(url) as owner,
            AsyncConnectionPool(reconciler_dsn, min_size=1, max_size=1) as pool,
        ):
            system = await seed_system(owner)
            await owner.execute("UPDATE resources SET kind = %s", (kind.value,))
            effect, worker = await hold_system(owner, system, operation=operation)
            row = await (await owner.execute("SELECT job_id, domain_name FROM effects")).fetchone()
            assert row is not None
            change = RecordedChange(row[0], 1, operation)
            case = _Case(owner, system, effect, worker, change, row[1])
            await prepare(case)
            resolver = ProviderResolver({kind: case.runtime()})
            async with pool.connection() as conn:
                closed = await recover_unfinished_effects(conn, resolver)
            result = await case.result()
            assert closed == (result[0] is not None)
            async with pool.connection() as conn:
                assert await recover_unfinished_effects(conn, resolver) == 0
            return result

    return asyncio.run(drive())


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
        await add_incarnation(case.owner, "after-reboot", local_binding(boot_id="boot-2"))

    assert _recover(migrated_url, dsn, prepare) == (None, None)


def test_a_dead_worker_does_not_release_a_hold_the_provider_may_still_act_on(
    migrated_url: str, dsn: str
) -> None:
    async def prepare(case: _Case) -> None:
        await case.end_worker()

    assert _recover(migrated_url, dsn, prepare) == (None, None)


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
    ("kind", "expected"),
    [
        (ResourceKind.FAULT_INJECT, ("unknown", "recovery")),
        (ResourceKind.LOCAL_LIBVIRT, ("unknown", "recovery")),
        (ResourceKind.REMOTE_LIBVIRT, (None, None)),
    ],
)
def test_a_reboot_proves_only_a_provider_on_the_workers_host_idle(
    migrated_url: str, dsn: str, kind: ResourceKind, expected: tuple[str | None, str | None]
) -> None:
    assert _recover(migrated_url, dsn, _Case.reboot, kind=kind) == expected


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
    assert names.index("abandoned_jobs") < at < names.index("stalled_tearing_down_systems")
