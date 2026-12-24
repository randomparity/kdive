"""A job claimed just before its System was held leaves the System alone and waits (#3940).

Each case runs twice from the same rows. Without a hold it reaches the provider, which shows that
nothing else would have stopped it; with a hold it must stop before that and change nothing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from kdive.db.repositories import JOBS
from kdive.domain.capacity.state import JobState, SystemDeviceState, SystemState
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.operations.jobs import Job, JobKind, PowerAction
from kdive.domain.operations.sysrq import SysRqCommand
from kdive.jobs import payloads, queue
from kdive.jobs.handlers import devices, systems
from kdive.jobs.handlers.artifacts import vmcore
from kdive.jobs.handlers.connectivity import ssh_authorize
from kdive.jobs.handlers.control import capture_traffic, control, diagnostic_sysrq
from kdive.jobs.handlers.runs import boot, install
from kdive.jobs.models import HandlerRegistry
from kdive.jobs.worker import Worker
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.effects import SystemHeld
from tests.reconciler.conftest import connect, seed_run, seed_system
from tests.support.effects import hold_system, release_hold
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


type Call = Callable[[AsyncConnection, Job, Any], Awaitable[object]]


@dataclass(frozen=True)
class _Case:
    name: str
    kind: JobKind
    call: Call
    payload: Callable[[str, str, str], payloads.ActivePayloadModel]
    state: SystemState = SystemState.READY


_SECRETS = SecretRegistry()
_CASES = (
    _Case(
        "provision",
        JobKind.PROVISION,
        lambda c, j, r: systems.provision_handler(c, j, resolver=r),
        lambda system, _run, _row: payloads.SystemPayload(system_id=system),
        SystemState.PROVISIONING,
    ),
    _Case(
        "reprovision",
        JobKind.REPROVISION,
        lambda c, j, r: systems.reprovision_handler(c, j, resolver=r),
        lambda system, _run, _row: payloads.ReprovisionPayload(
            system_id=system, profile_digest="d"
        ),
        SystemState.REPROVISIONING,
    ),
    _Case(
        "teardown",
        JobKind.TEARDOWN,
        lambda c, j, r: systems.teardown_handler(c, j, resolver=r, artifact_store=_ANY),
        lambda system, _run, _row: payloads.TeardownPayload(system_id=system),
    ),
    _Case(
        "snapshot",
        JobKind.SNAPSHOT,
        lambda c, j, r: systems.snapshot_handler(c, j, resolver=r),
        lambda system, _run, row: payloads.SnapshotPayload(
            system_id=system, snapshot_id=row, name="s", include_memory=False
        ),
    ),
    _Case(
        "restore",
        JobKind.RESTORE,
        lambda c, j, r: systems.restore_handler(c, j, resolver=r),
        lambda system, _run, _row: payloads.RestorePayload(
            system_id=system, name="s", start_paused=False
        ),
        SystemState.RESTORING,
    ),
    _Case(
        "delete-snapshot",
        JobKind.DELETE_SNAPSHOT,
        lambda c, j, r: systems.snapshot_delete_handler(c, j, resolver=r),
        lambda system, _run, row: payloads.SnapshotDeletePayload(
            system_id=system, snapshot_id=row, name="s"
        ),
    ),
    _Case(
        "power",
        JobKind.POWER,
        lambda c, j, r: control.power_handler(c, j, resolver=r),
        lambda system, _run, _row: payloads.PowerPayload(system_id=system, action=PowerAction.OFF),
    ),
    _Case(
        "resume",
        JobKind.POWER,
        lambda c, j, r: control.power_handler(c, j, resolver=r),
        lambda system, _run, _row: payloads.PowerPayload(
            system_id=system, action=PowerAction.RESUME
        ),
        SystemState.PAUSED,
    ),
    _Case(
        "force-crash",
        JobKind.FORCE_CRASH,
        lambda c, j, _: control.force_crash_handler(c, j, resolver=cast(Any, _Provider(bind=True))),
        lambda system, _run, _row: payloads.SystemPayload(system_id=system),
    ),
    _Case(
        "sysrq",
        JobKind.DIAGNOSTIC_SYSRQ,
        lambda c, j, r: diagnostic_sysrq.diagnostic_sysrq_handler(
            c, j, resolver=r, secret_registry=_SECRETS, artifact_store=_ANY
        ),
        lambda system, _run, _row: payloads.SysRqPayload(
            system_id=system, command=next(iter(SysRqCommand))
        ),
    ),
    _Case(
        "plug-device",
        JobKind.PLUG_DEVICE,
        lambda c, j, r: devices.plug_device_handler(
            c, j, resolver=r, secret_registry=_SECRETS, incarnation_credential=_CREDENTIAL
        ),
        lambda system, _run, row: payloads.PlugDevicePayload(system_id=system, device_id=row),
    ),
    *(
        _Case(
            kind.value,
            kind,
            lambda c, j, r: devices.unplug_device_handler(
                c, j, resolver=r, secret_registry=_SECRETS, incarnation_credential=_CREDENTIAL
            ),
            lambda system, _run, row: payloads.UnplugDevicePayload(
                system_id=system, device_id=row, from_state=SystemDeviceState.ATTACHED
            ),
        )
        for kind in (JobKind.UNPLUG_DEVICE, JobKind.FORCE_UNPLUG_DEVICE)
    ),
    _Case(
        "authorize-ssh-key",
        JobKind.AUTHORIZE_SSH_KEY,
        lambda c, j, r: ssh_authorize.authorize_ssh_key_handler(
            c, j, resolver=r, secret_registry=_SECRETS
        ),
        lambda system, _run, _row: payloads.AuthorizeSshKeyPayload(
            system_id=system, public_key="k"
        ),
    ),
    _Case(
        "install",
        JobKind.INSTALL,
        lambda c, j, r: install.install_handler(
            c, j, resolver=r, incarnation_credential=_CREDENTIAL
        ),
        lambda _system, run, _row: payloads.InstallPayload(run_id=run),
    ),
    _Case(
        "boot",
        JobKind.BOOT,
        lambda c, j, r: boot.boot_handler(c, j, resolver=r),
        lambda _system, run, _row: payloads.BootPayload(run_id=run),
    ),
    _Case(
        "capture-vmcore",
        JobKind.CAPTURE_VMCORE,
        lambda c, j, r: vmcore.capture_handler(c, j, resolver=r, artifact_store=_ANY),
        lambda _system, run, _row: payloads.CaptureVmcorePayload(
            run_id=run, method=CaptureMethod.HOST_DUMP
        ),
        SystemState.CRASHED,
    ),
    _Case(
        "capture-traffic",
        JobKind.CAPTURE_TRAFFIC,
        lambda c, j, r: capture_traffic.capture_traffic_handler(
            c, j, resolver=r, publication=_ANY, supervisor=_ANY
        ),
        lambda _system, run, _row: payloads.CaptureTrafficPayload(
            run_id=run, duration_s=1, max_bytes=1000, snaplen=64
        ),
    ),
)


async def _seed(conn: AsyncConnection, case: _Case) -> tuple[UUID, Job]:
    system = await seed_system(conn, system_state=case.state)
    run = await seed_run(conn, system)
    row = uuid4()
    await conn.execute("UPDATE runs SET kernel_ref = 'k' WHERE id = %s", (run,))
    await conn.execute(
        "INSERT INTO system_devices (id, system_id, kind, state) VALUES (%s, %s, 'nic', %s)",
        (row, system, "plugging" if case.kind is JobKind.PLUG_DEVICE else "attached"),
    )
    await conn.execute(
        "INSERT INTO snapshots (id, system_id, name, state, include_memory, principal, project) "
        "VALUES (%s, %s, 's', %s, false, 'alice', 'proj')",
        (row, system, "creating" if case.kind is JobKind.SNAPSHOT else "available"),
    )
    payload = case.payload(str(system), str(run), str(row))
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


@pytest.mark.parametrize("case", _CASES, ids=lambda case: case.name)
@pytest.mark.parametrize("held", [False, True], ids=["free", "held"])
def test_a_claimed_job_does_not_touch_a_held_system(
    migrated_url: str, case: _Case, held: bool
) -> None:
    async def drive() -> None:
        async with await connect(migrated_url) as conn:
            system, job = await _seed(conn, case)
            provider = _Provider(bind=False)
            if not held:
                with pytest.raises(_Reached):
                    await case.call(conn, job, provider)
                return
            await hold_system(conn, system)
            before = await _records(conn)
            with pytest.raises(SystemHeld):
                await case.call(conn, job, provider)
            assert await _records(conn) == before

    asyncio.run(drive())


def test_the_worker_returns_a_job_it_could_not_start(migrated_url: str) -> None:
    async def drive() -> None:
        async with (
            await connect(migrated_url) as conn,
            AsyncConnectionPool(migrated_url, min_size=1, max_size=5) as pool,
        ):
            system = await seed_system(conn)
            holds: list[UUID] = []

            async def handler(handler_conn: AsyncConnection, job: Job) -> str | None:
                if not holds:
                    holds.append((await hold_system(conn, system))[0])
                return await systems.teardown_handler(
                    handler_conn,
                    job,
                    resolver=cast(Any, _Provider(bind=False)),
                    artifact_store=_ANY,
                )

            registry = HandlerRegistry()
            registry.register(JobKind.TEARDOWN, handler)
            payload = payloads.TeardownPayload(system_id=str(system))
            job = await queue.enqueue(conn, JobKind.TEARDOWN, payload, _AUTH, "t")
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

            await worker.run_once(job.dispatch_lane)
            still = await JOBS.get(conn, job.id)
            assert still == waiting, "a held job was claimed again"

            await release_hold(conn, holds[0])
            with pytest.raises(_Reached):
                await worker.run_once(job.dispatch_lane)

    asyncio.run(drive())
