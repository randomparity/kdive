"""Exercise ordinary teardown replay and explicit recovery on a disposable Compose stack."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest

from kdive.domain.operations.jobs import JobState
from kdive.jobs.queue import get_by_dedup_key
from kdive.mcp.dev_harness import LiveStackClient, mint_token, oidc_issuer_from_env
from tests.integration.live_stack.spine import drain_job, scalar

pytestmark = pytest.mark.live_stack

_FIXTURE_ENV = "KDIVE_TEARDOWN_REPLAY_FIXTURE"
_WORKER_URI = "test:///replay-fixture/node.xml"
_REPLAY_MARKER = "automatic_teardown_replay_v1"
_EXHAUSTED = "teardown_automatic_replay_exhausted"


def _compose(*args: str) -> str:
    return subprocess.run(
        ["docker", "compose", "--profile", "managed-worker", *args],
        check=True,
        timeout=15,
        stdout=subprocess.PIPE,
        text=True,
    ).stdout


async def _seed(conn: psycopg.AsyncConnection, project: str, system: UUID) -> UUID:
    """Seed a synthetic ready System in its own project without creating a guest."""
    resource, allocation = uuid4(), uuid4()
    async with conn.transaction():
        await conn.execute(
            "INSERT INTO resources (id, kind, pool, cost_class, status, host_uri) "
            "VALUES (%s, 'local-libvirt', 'teardown-replay', 'local', 'available', %s)",
            (resource, _WORKER_URI),
        )
        await conn.execute(
            "INSERT INTO allocations (id, principal, project, resource_id, state) "
            "VALUES (%s, %s, %s, %s, 'active')",
            (allocation, project, project, resource),
        )
        await conn.execute(
            "INSERT INTO systems "
            "(id, principal, project, allocation_id, state, provisioning_profile) "
            "VALUES (%s, %s, %s, %s, 'ready', '{}'::jsonb)",
            (system, project, project, allocation),
        )
    return allocation


def _system_logs(log: str, identifier: str) -> list[dict[str, str]]:
    return [
        json.loads(line)
        for line in log.splitlines()
        if line.startswith("{") and line.endswith("}") and identifier in line
    ]


async def _await_exhaustion(log: Path, system: UUID, job_id: str) -> None:
    """Wait for the dedicated reconciler to consider and refuse a second replay."""
    expected = f"system {system} is stuck in tearing_down behind teardown job {job_id} (failed)"
    async with asyncio.timeout(150):
        while True:
            records = _system_logs(log.read_text(), str(system))
            if any(
                row["level"] in {"WARN", "WARNING"}
                and row["logger"] == "kdive.reconciler.repairs.systems"
                and expected in row["msg"]
                and _EXHAUSTED in row["msg"]
                and "re-run systems.teardown with a new or omitted idempotency key" in row["msg"]
                for row in records
            ):
                return
            await asyncio.sleep(1)


async def _exercise(db_url: str, base_url: str, fixture: Path) -> None:
    system = uuid4()
    system_id = str(system)
    project = f"teardown-replay-{system.hex}"
    token = mint_token(
        oidc_issuer_from_env(), subject=project, projects=[project], roles={project: "admin"}
    )
    log, node = fixture / "reconciler.log", fixture / "node.xml"
    dedup_key = f"{system}:teardown"
    async with (
        await psycopg.AsyncConnection.connect(
            db_url, autocommit=True, application_name=project
        ) as conn,
        LiveStackClient.over_http(base_url, token) as client,
    ):
        # The bootstrap DSN must name this Compose database before any test rows are inserted.
        application = _compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-XAt",
            "-U",
            "kdive",
            "-d",
            "kdive",
            "-c",
            "SELECT application_name FROM pg_stat_activity WHERE datname=current_database() "
            f"AND pid={conn.info.backend_pid}",
        ).strip()
        assert application == project, "KDIVE_DATABASE_URL must target the proof stack database"
        allocation = await _seed(conn, project, system)
        request = {"system_id": system_id, "idempotency_key": "initial"}
        initial = await scalar(client, "systems.teardown", **request)
        assert initial.status == "queued", initial
        assert initial.data["system_id"] == system_id, initial
        job_id = initial.object_id

        try:
            await _await_exhaustion(log, system, job_id)
        except TimeoutError:
            pytest.fail(f"no reconciler exhaustion warning for System {system} job {job_id}")
        failed = await scalar(client, "jobs.wait", job_id=job_id, timeout_s=0)
        assert (failed.status, failed.error_category) == ("failed", "infrastructure_failure"), (
            failed
        )
        assert (
            failed.data["failure_message"]
            == "libvirt error connecting to libvirt to tear down domain"
        )
        assert failed.data["teardown_recovery_reason"] == _EXHAUSTED, failed
        exhausted = await get_by_dedup_key(conn, dedup_key)
        assert exhausted is not None
        assert str(exhausted.id) == job_id
        assert exhausted.payload[_REPLAY_MARKER] == "consumed"
        assert exhausted.attempt == exhausted.max_attempts == 3
        assert not node.exists(follow_symlinks=False), "node.xml appeared during the fault"

        # Exclusively create the fixture so a concurrent file cannot be overwritten.
        with node.open("x") as xml:
            xml.write("<node/>\n")
        try:
            old_key = await scalar(client, "systems.teardown", **request)
            assert old_key == initial, old_key
            assert await get_by_dedup_key(conn, dedup_key) == exhausted
            assert (
                await scalar(client, "systems.get", system_id=system_id)
            ).status == "tearing_down"

            recovery = await scalar(
                client, "systems.teardown", system_id=system_id, idempotency_key="recovery"
            )
            assert (recovery.status, recovery.object_id) == ("queued", job_id), recovery
            await drain_job(client, "explicit teardown recovery", job_id, deadline_s=90)
            assert (await scalar(client, "systems.get", system_id=system_id)).status == "torn_down"
            succeeded = await get_by_dedup_key(conn, dedup_key)
            assert succeeded is not None
            assert succeeded.state is JobState.SUCCEEDED and succeeded.attempt == 1
            assert succeeded.created_at > exhausted.created_at
            assert _REPLAY_MARKER not in succeeded.payload
            released = await scalar(client, "allocations.release", allocation_id=str(allocation))
            assert released.status == "released", released
        finally:
            node.unlink()

    reconciler = _system_logs(log.read_text(), system_id)
    assert (
        sum(
            row["msg"].startswith(f"recycled job {job_id} (kind teardown, dedup_key {dedup_key})")
            for row in reconciler
        )
        == 1
    )
    worker = _compose("logs", "--no-color", "--no-log-prefix", "worker")
    failures = _system_logs(worker, job_id)
    assert (
        sum(row["msg"] == f"job {job_id} failed: infrastructure_failure" for row in failures) == 6
    )


def test_ordinary_teardown_provider_failure_replay() -> None:
    fixture_env = os.environ.get(_FIXTURE_ENV)
    if fixture_env is None:
        pytest.skip(f"set {_FIXTURE_ENV} on a dedicated Compose stack")
    for name in ("KDIVE_STACK_BASE_URL", "KDIVE_OIDC_ISSUER", "KDIVE_DATABASE_URL"):
        if not os.environ.get(name):
            pytest.fail(f"set {name} for the dedicated Compose stack", pytrace=False)
    fixture = Path(fixture_env)
    assert fixture.is_absolute() and fixture.is_dir(), f"{_FIXTURE_ENV} must be a directory"
    assert (fixture / "reconciler.log").is_file(), (
        "stream Compose reconciler logs to reconciler.log"
    )
    assert not (fixture / "node.xml").exists(follow_symlinks=False), "start with no node.xml"

    _compose(
        "exec",
        "-T",
        "worker",
        "sh",
        "-ec",
        r"""
        test "$(uname -m)" = x86_64
        test "$KDIVE_LOCAL_LIBVIRT_ENABLED" = true
        test "$KDIVE_LIBVIRT_URI" = "$1"
        test -r /replay-fixture/reconciler.log
        test ! -e /replay-fixture/node.xml
        awk '$2 == "/replay-fixture" && $4 ~ /(^|,)ro(,|$)/ {found=1}
             END {exit !found}' /proc/mounts
        """,
        "teardown-replay-worker-check",
        _WORKER_URI,
    )
    asyncio.run(
        _exercise(os.environ["KDIVE_DATABASE_URL"], os.environ["KDIVE_STACK_BASE_URL"], fixture)
    )
