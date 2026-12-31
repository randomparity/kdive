"""Seed the unfinished change that holds a System (#3940)."""

from __future__ import annotations

from hashlib import sha256
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from kdive.worker_lifecycle.authority_store import CURRENT_WORKER_FENCE_PROTOCOL

# As the kernel writes a boot ID, and as workers and service runs store it.
BOOT_1 = "11111111-1111-4111-8111-111111111111"
BOOT_2 = "22222222-2222-4222-8222-222222222222"


def local_binding(*, host: str = "host-a", boot_id: str = BOOT_1) -> dict[str, str]:
    return {
        "unit": "kdive-worker@1.service",
        "generation": "g",
        "boot_id": boot_id,
        "invocation_id": uuid4().hex,
        "host": host,
    }


async def add_incarnation(
    conn: psycopg.AsyncConnection[Any], name: str, binding: dict[str, str]
) -> None:
    """Record one local worker service run, as its witness would."""
    await conn.execute(
        "INSERT INTO worker_incarnations (incarnation, authority_kind, authority_binding, "
        "fence_protocol, credential_hash) VALUES (%s, 'local', %s, %s, sha256(%s::bytea))",
        (name, Jsonb(binding), CURRENT_WORKER_FENCE_PROTOCOL, name.encode()),
    )


async def add_service_run(
    conn: psycopg.AsyncConnection[Any],
    service: str,
    *,
    host: str = "host-a",
    boot_id: str = BOOT_1,
) -> tuple[UUID, SecretStr]:
    """Record one start of a service, as its witness would; return its ID and credential."""
    run, credential = uuid4(), SecretStr(uuid4().hex)
    await conn.execute(
        "SELECT record_service_start(%s, %s, %s, %s, %s)",
        (run, service, host, boot_id, credential_hash(credential)),
    )
    return run, credential


def credential_hash(credential: SecretStr) -> bytes:
    return sha256(credential.get_secret_value().encode()).digest()


async def end_owner(conn: psycopg.AsyncConnection[Any], owner: str) -> None:
    """End the worker or service run that :func:`hold_system` returned."""
    await end_incarnation(conn, owner)
    await conn.execute(
        "SELECT record_service_end(id) FROM service_runs WHERE id::text = %s", (owner,)
    )


async def end_incarnation(conn: psycopg.AsyncConnection[Any], name: str) -> None:
    await conn.execute(
        "UPDATE worker_incarnations SET state = 'terminated', terminated_at = clock_timestamp(), "
        "outcome = 'failed' WHERE incarnation = %s",
        (name,),
    )


async def hold_system(
    conn: psycopg.AsyncConnection[Any],
    system_id: UUID,
    *,
    operation: str = "teardown",
    domain_name: str | None = None,
    local_endpoint: str | None = "qemu:///system",
) -> tuple[UUID, str]:
    """Save an unfinished change to the System; return its ID and its worker or service run.

    The change's job names no System and has ended, so only the hold can stop another path. A
    change of the debugger has no job and belongs to a server run.
    """
    if operation.startswith("debug_"):
        run, _credential = await add_service_run(conn, "server")
        change = uuid4()
        await conn.execute(
            "INSERT INTO effects (id, system_id, service_run, operation, domain_name, "
            "local_endpoint) VALUES (%s, %s, %s, %s, %s, %s)",
            (
                change,
                system_id,
                run,
                operation,
                domain_name or f"kdive-{system_id}",
                local_endpoint,
            ),
        )
        return change, str(run)
    worker = f"holder-{uuid4()}"
    await add_incarnation(conn, worker, local_binding())
    cursor = await conn.execute(
        "WITH job AS (INSERT INTO jobs (kind, state, claim_number, max_attempts, worker_id, "
        "authorizing, dedup_key) VALUES (%s, 'failed', 1, 1, %s, '{}', %s) RETURNING id) "
        "INSERT INTO effects (system_id, job_id, claim_number, worker, operation, domain_name, "
        "local_endpoint) SELECT %s, id, 1, %s, %s, %s, %s FROM job RETURNING id",
        (
            "power" if operation.startswith("power_") else operation,
            worker,
            worker,
            system_id,
            worker,
            operation,
            domain_name or f"kdive-{system_id}",
            local_endpoint,
        ),
    )
    row = await cursor.fetchone()
    assert row is not None
    return row[0], worker


async def release_hold(
    conn: psycopg.AsyncConnection[Any], effect_id: UUID, *, result: str = "nothing"
) -> None:
    await conn.execute(
        "UPDATE effects SET closed_at = clock_timestamp(), result = %s, "
        "closed_by = 'recovery' WHERE id = %s",
        (result, effect_id),
    )


async def save_crash_request(
    conn: psycopg.AsyncConnection[Any], system_id: UUID, mark: str
) -> UUID:
    """Save a finished crash call as its job does, without an answer whether the guest crashed."""
    change, _worker = await hold_system(conn, system_id, operation="force_crash")
    await release_hold(conn, change, result="completed")
    await conn.execute(
        "INSERT INTO guest_crashes (id, system_id, mark) VALUES (%s, %s, %s)",
        (change, system_id, mark),
    )
    return change


async def save_seen_crash(conn: psycopg.AsyncConnection[Any], system_id: UUID) -> UUID:
    """Save a crash that was asked for and seen; a capture publishes no core without one."""
    change = await save_crash_request(conn, system_id, "0:0")
    await conn.execute(
        "UPDATE guest_crashes SET seen_at = clock_timestamp() WHERE id = %s", (change,)
    )
    return change


async def save_install(
    conn: psycopg.AsyncConnection[Any],
    run_id: UUID | str,
    result: dict[str, Any] | None = None,
    *,
    for_authority: bool = False,
) -> None:
    """Save a finished install of a bound Run as its job does: the step and the recorded change.

    ``for_authority`` saves only the step, because such an install calls no provider.
    """
    step = {**(result or {}), "authority_instance": "configured" if for_authority else None}
    await conn.execute(
        "INSERT INTO run_steps (run_id, step, state, result) "
        "VALUES (%s, 'install', 'succeeded', %s)",
        (run_id, Jsonb(step)),
    )
    if for_authority:
        return
    worker = f"installer-{uuid4()}"
    await add_incarnation(conn, worker, local_binding())
    await conn.execute(
        "WITH job AS (INSERT INTO jobs (kind, state, claim_number, max_attempts, worker_id, "
        "payload, authorizing, dedup_key) VALUES ('install', 'succeeded', 1, 1, %(worker)s, "
        "%(payload)s, '{}', %(worker)s) RETURNING id) "
        "INSERT INTO effects (system_id, job_id, claim_number, worker, operation, domain_name, "
        "local_endpoint, returned_at, closed_at, result, closed_by) "
        "SELECT r.system_id, job.id, 1, %(worker)s, 'install', 'kdive-' || r.system_id, "
        "'qemu:///system', clock_timestamp(), clock_timestamp(), 'completed', 'worker' "
        "FROM job, runs r WHERE r.id = %(run)s",
        {"worker": worker, "payload": Jsonb({"run_id": str(run_id)}), "run": run_id},
    )
