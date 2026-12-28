"""A job claimed just before its System was held leaves the System alone and waits (#3940).

Each case runs twice from the same rows. Without a hold it reaches the provider, which shows that
nothing else would have stopped it; with a hold it must stop before that and change nothing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from kdive.db.repositories import JOBS
from kdive.domain.capacity.state import JobState, SystemDeviceState, SystemState
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.operations.jobs import Job, JobKind
from kdive.domain.operations.sysrq import SysRqCommand
from kdive.jobs import payloads, queue
from kdive.jobs.handlers import devices, systems
from kdive.jobs.handlers.artifacts import vmcore
from kdive.jobs.handlers.connectivity import ssh_authorize
from kdive.jobs.handlers.control import capture_traffic, control, diagnostic_sysrq
from kdive.jobs.handlers.runs import boot, install
from kdive.jobs.models import HandlerRegistry, JobHandlerResult
from kdive.jobs.worker import Worker
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.effects import SystemHeld
from tests.reconciler.conftest import connect, seed_run, seed_system
from tests.support.effects import hold_system, release_hold, save_install
from tests.support.worker_fence import (
    dequeue_as_current_worker,
    incarnation_credential,
    register_worker,
)

_AUTH = payloads.Authorizing(principal="user-1", agent_session="s", project="proj")
_CREDENTIAL = incarnation_credential("worker")
_ANY = cast(Any, None)


class _Reached(BaseException):
    """The handler got as far as the provider; no handler may swallow this."""


class _Provider:
    """Stops a handler when it asks for the provider, or at the first call to one of its ports."""

    def __init__(self, *, bind: bool) -> None:
        self._bind = bind

    async def binding_for_system(self, *_args: object, **_kwargs: object) -> object:
        if not self._bind:
            raise _Reached
        return SimpleNamespace(
            kind=ResourceKind.LOCAL_LIBVIRT,
            runtime=SimpleNamespace(controller=self, system_handle=lambda *_: "domain"),
        )

    binding_for_run = binding_for_system

    def force_crash(self, _domain: str) -> None:
        raise _Reached


@dataclass(frozen=True)
class _Case:
    """One handler, its extra arguments, and the payload fields besides the target."""

    kind: JobKind
    handler: Callable[..., Awaitable[object]]
    model: type[BaseModel]
    state: SystemState = SystemState.READY
    args: Mapping[str, Any] = field(default_factory=dict)
    fields: Mapping[str, Any] = field(default_factory=dict)
    row: str | None = None  # the payload field that names the seeded snapshot or device
    bind: bool = False


_SECRETS = SecretRegistry()
_DEVICE = {"secret_registry": _SECRETS, "incarnation_credential": _CREDENTIAL}
_REDACT = {"secret_registry": _SECRETS}
_STORE = {"artifact_store": None}
_CHANGE = {"secret_registry": _SECRETS, "credential": _CREDENTIAL}
_CAPTURE = {"publication": None, "supervisor": None}
_ATTACHED = {"from_state": SystemDeviceState.ATTACHED}
_K, _P, _S = JobKind, payloads, SystemState
_CASES = (
    _Case(
        _K.PROVISION,
        systems.provision_handler,
        _P.SystemPayload,
        _S.PROVISIONING,
        args=_CHANGE,
    ),
    _Case(
        _K.REPROVISION,
        systems.reprovision_handler,
        _P.ReprovisionPayload,
        _S.REPROVISIONING,
        fields={"profile_digest": "d"},
        args=_CHANGE,
    ),
    _Case(_K.TEARDOWN, systems.teardown_handler, _P.TeardownPayload, args={**_STORE, **_CHANGE}),
    _Case(
        _K.SNAPSHOT,
        systems.snapshot_handler,
        _P.SnapshotPayload,
        fields={"name": "s", "include_memory": False},
        row="snapshot_id",
    ),
    _Case(
        _K.RESTORE,
        systems.restore_handler,
        _P.RestorePayload,
        _S.RESTORING,
        fields={"name": "s", "start_paused": False},
    ),
    _Case(
        _K.DELETE_SNAPSHOT,
        systems.snapshot_delete_handler,
        _P.SnapshotDeletePayload,
        fields={"name": "s"},
        row="snapshot_id",
    ),
    _Case(_K.POWER, control.power_handler, _P.PowerPayload, args=_DEVICE, fields={"action": "off"}),
    _Case(
        _K.POWER,
        control.power_handler,
        _P.PowerPayload,
        _S.PAUSED,
        args=_DEVICE,
        fields={"action": "resume"},
    ),
    _Case(_K.FORCE_CRASH, control.force_crash_handler, _P.SystemPayload, bind=True),
    _Case(
        _K.DIAGNOSTIC_SYSRQ,
        diagnostic_sysrq.diagnostic_sysrq_handler,
        _P.SysRqPayload,
        args={**_REDACT, **_STORE},
        fields={"command": next(iter(SysRqCommand))},
    ),
    _Case(
        _K.PLUG_DEVICE,
        devices.plug_device_handler,
        _P.PlugDevicePayload,
        args=_DEVICE,
        row="device_id",
    ),
    *(
        _Case(
            kind,
            devices.unplug_device_handler,
            _P.UnplugDevicePayload,
            args=_DEVICE,
            fields=_ATTACHED,
            row="device_id",
        )
        for kind in (_K.UNPLUG_DEVICE, _K.FORCE_UNPLUG_DEVICE)
    ),
    _Case(
        _K.AUTHORIZE_SSH_KEY,
        ssh_authorize.authorize_ssh_key_handler,
        _P.AuthorizeSshKeyPayload,
        args=_CHANGE,
        fields={"public_key": "k"},
    ),
    _Case(
        _K.INSTALL,
        install.install_handler,
        _P.InstallPayload,
        args={"incarnation_credential": _CREDENTIAL, "secret_registry": _SECRETS},
    ),
    _Case(
        _K.BOOT,
        boot.boot_handler,
        _P.BootPayload,
        args={**_STORE, "incarnation_credential": _CREDENTIAL, "secret_registry": _SECRETS},
    ),
    _Case(
        _K.CAPTURE_VMCORE,
        vmcore.capture_handler,
        _P.CaptureVmcorePayload,
        _S.CRASHED,
        args=_STORE,
        fields={"method": "host_dump"},
    ),
    _Case(
        _K.CAPTURE_TRAFFIC,
        capture_traffic.capture_traffic_handler,
        _P.CaptureTrafficPayload,
        args=_CAPTURE,
        fields={"duration_s": 1, "max_bytes": 1000, "snaplen": 64},
    ),
)


async def _seed(conn: AsyncConnection, case: _Case) -> tuple[UUID, Job]:
    system = await seed_system(conn, system_state=case.state)
    run = await seed_run(conn, system)
    row = uuid4()
    await conn.execute("UPDATE runs SET kernel_ref = 'k' WHERE id = %s", (run,))
    if case.kind is JobKind.BOOT:
        await save_install(conn, run)
    await conn.execute(
        "INSERT INTO system_devices (id, system_id, kind, state) VALUES (%s, %s, 'nic', %s)",
        (row, system, "plugging" if case.kind is JobKind.PLUG_DEVICE else "attached"),
    )
    await conn.execute(
        "INSERT INTO snapshots (id, system_id, name, state, include_memory, principal, project) "
        "VALUES (%s, %s, 's', %s, false, 'alice', 'proj')",
        (row, system, "creating" if case.kind is JobKind.SNAPSHOT else "available"),
    )
    target = {"run_id": str(run)} if "run_id" in case.model.model_fields else {}
    target |= {"system_id": str(system)} if "system_id" in case.model.model_fields else {}
    target |= {case.row: str(row)} if case.row else {}
    payload = cast(Any, case.model(**target, **case.fields))
    await queue.enqueue(conn, case.kind, payload, _AUTH, str(uuid4()))
    job = await dequeue_as_current_worker(conn, "worker")
    assert job is not None
    return system, job


async def _records(conn: AsyncConnection) -> list[tuple[Any, ...]]:
    rows = await conn.execute(
        "SELECT (SELECT jsonb_agg(to_jsonb(s)) FROM systems s), "
        "(SELECT jsonb_agg(to_jsonb(s)) FROM snapshots s), "
        "(SELECT jsonb_agg(to_jsonb(d)) FROM system_devices d), "
        "(SELECT count(*) FROM run_steps), (SELECT count(*) FROM vmcore_capture_executions), "
        "(SELECT count(*) FROM audit_log)"
    )
    return await rows.fetchall()


@pytest.mark.parametrize("case", _CASES, ids=lambda case: f"{case.kind}-{case.state}")
@pytest.mark.parametrize("held", [False, True], ids=["free", "held"])
def test_a_claimed_job_does_not_touch_a_held_system(
    migrated_url: str, authority_role_dsns: Callable[[str], str], case: _Case, held: bool
) -> None:
    async def drive() -> None:
        async with (
            await connect(migrated_url) as conn,
            await connect(authority_role_dsns("kdive_worker")) as worker,
        ):
            system, job = await _seed(conn, case)
            call = partial(
                case.handler, worker, job, resolver=_Provider(bind=case.bind), **case.args
            )
            if not held:
                with pytest.raises(_Reached):
                    await call()
                return
            await hold_system(conn, system)
            before = await _records(conn)
            with pytest.raises(SystemHeld):
                await call()
            assert await _records(conn) == before

    asyncio.run(drive())


def test_the_worker_returns_a_job_it_could_not_start(
    migrated_url: str, authority_role_dsns: Callable[[str], str]
) -> None:
    async def drive() -> None:
        async with (
            await connect(migrated_url) as conn,
            AsyncConnectionPool(
                authority_role_dsns("kdive_worker"), min_size=1, max_size=5
            ) as pool,
        ):
            system = await seed_system(conn)
            holds: list[UUID] = []

            async def handler(handler_conn: AsyncConnection, job: Job) -> JobHandlerResult:
                if not holds:
                    holds.append((await hold_system(conn, system))[0])
                return await systems.teardown_handler(
                    handler_conn,
                    job,
                    resolver=cast(Any, _Provider(bind=False)),
                    artifact_store=_ANY,
                    secret_registry=_SECRETS,
                    credential=_CREDENTIAL,
                )

            registry = HandlerRegistry()
            registry.register(JobKind.TEARDOWN, handler)
            payload = payloads.TeardownPayload(system_id=str(system))
            job = await queue.enqueue(conn, JobKind.TEARDOWN, payload, _AUTH, "t")
            await conn.execute("UPDATE jobs SET max_attempts = 1 WHERE id = %s", (job.id,))
            worker = Worker(
                pool,
                registry,
                worker_id="worker",
                incarnation_credential=await register_worker(conn, "worker"),
                secret_registry=_SECRETS,
            )
            await worker.run_once(job.dispatch_lane)
            waiting = await JOBS.get(conn, job.id)
            assert waiting is not None and waiting.state is JobState.QUEUED
            assert waiting.attempt == 0, "waiting used up the only attempt"
            assert waiting.claim_number == 1, "a claim number may not be used twice"

            for _ in range(3):
                await worker.run_once(job.dispatch_lane)
                still = await JOBS.get(conn, job.id)
                assert still == waiting, "a held job was claimed again"

            await release_hold(conn, holds[0])
            with pytest.raises(_Reached):
                await worker.run_once(job.dispatch_lane)
            again = await JOBS.get(conn, job.id)
            assert again is not None and (again.attempt, again.claim_number) == (1, 2)

    asyncio.run(drive())
