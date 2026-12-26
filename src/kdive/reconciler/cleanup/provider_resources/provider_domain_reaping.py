"""Find leaked domains; remove a proven one by its teardown job, else block its host (ADR 0111).

A domain is leaked if it is not the guest of a System that may still exist on that host. Only a
domain that agrees in everything with one known System is removed, once, by the ordinary recorded
teardown. Any other is left alone until an operator inspected it. The record is in
``resources.leaked_domains``, so a restart neither repeats a removal nor ends a block.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import datetime
from typing import Any, LiteralString
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import SYSTEMS
from kdive.domain.capacity.state import JobState
from kdive.domain.catalog.resources import HostBlock, LeakedDomain, ResourceKind
from kdive.domain.errors import CategorizedError
from kdive.jobs import queue
from kdive.jobs.payloads import Authorizing
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.infra.reaping import HostDomains, HostIdProblem, InfraReaper, OwnedDomain
from kdive.providers.shared.runtime_paths import system_id_from_domain_name
from kdive.reconciler.repairs.allocations import SYSTEM_RECONCILER_PRINCIPAL
from kdive.security import audit
from kdive.services.allocation.host_identity import assign_first_reading, record_reading
from kdive.services.allocation.occupancy import REMAINING_SYSTEMS, same_machine
from kdive.services.effects import GUEST_CHANGES, EffectResult
from kdive.services.systems.authority_owned import (
    authority_system_binding,
    enqueue_control_teardown,
)

_log = logging.getLogger(__name__)

_EXACT = ""
_SYSTEM_SQL: LiteralString = f"""
WITH {REMAINING_SYSTEMS}
SELECT s.domain_name, a.resource_id = ANY(%(host_ids)s) AS on_host,
       EXISTS (SELECT 1 FROM remaining) AS may_exist, j.state AS job_state, c.result,
       j.payload ? 'automatic_teardown_replay_v1' AS automatic,
       GREATEST(s.updated_at, j.updated_at, c.closed_at) >= %(listed_at)s AS changed
FROM systems s
JOIN allocations a ON a.id = s.allocation_id
LEFT JOIN jobs j ON j.dedup_key = s.id::text || ':teardown'
LEFT JOIN LATERAL (
    SELECT result, closed_at FROM effects
    WHERE system_id = s.id AND {GUEST_CHANGES} AND result IS DISTINCT FROM 'nothing'
    ORDER BY begun_at DESC, id DESC LIMIT 1
) c ON true
WHERE s.id = %(system_id)s
"""


async def repair_leaked_domains(
    conn: AsyncConnection,
    reaper: InfraReaper,
    resolver: ProviderResolver,
    *,
    unregistered: set[str] | None = None,
    host_id_warnings: dict[str, set[str]] | None = None,
) -> int:
    """Check the domains of every host that answered; return how many teardowns were queued.

    With ``host_id_warnings``, also store the ID that each host reports and close or open the host
    (ADR-0903). It remembers, for one runner, the problems it already warned about. Only the
    periodic reconciler passes it. An on-demand pass may run on a machine that its local URI does
    not mean, so it stores no ID and uses only the listing of a host that reports the accepted one.

    No lock is held while the hosts are listed, so anything that changed since then is left to the
    next pass. ``unregistered`` remembers, for one runner, the hosts it already warned about.
    """
    async with conn.transaction():
        cursor = await conn.execute("SELECT clock_timestamp()")
        row = await cursor.fetchone()
        cursor = await conn.execute("SELECT kind, name FROM resources WHERE name IS NOT NULL")
        registered = [(ResourceKind(kind), name) for kind, name in await cursor.fetchall()]
    assert row is not None
    listed_at: datetime = row[0]
    warned = set() if unregistered is None else unregistered
    queued = 0
    hosts = await reaper.list_owned(registered)
    if host_id_warnings is not None:
        # A row must not open while another one of its machine is still counted apart.
        for host in hosts:
            if isinstance(host.host_id, UUID):
                async with conn.transaction():
                    await assign_first_reading(conn, await _rows(conn, host), host.host_id)
        await _warn_unlisted(conn, hosts, listed_at, host_id_warnings.setdefault("", set()))
    for host in hosts:
        label = f"{host.kind.value} {host.shown_as}"
        key = f"{host.kind.value} {host.resource_name or host.host_uri}"  # two may share a label
        async with conn.transaction():
            rows = await _rows(conn, host)
        if rows:
            warned.discard(key)
        elif host.domains and key not in warned:
            warned.add(key)
            _log.warning("reconciler: %s has KDIVE domains but is not a registered host", label)
        if rows and host_id_warnings is not None:
            said = host_id_warnings.setdefault(key, set())
            await _record_host_id(conn, host, rows, label, said)
        elif isinstance(host.host_id, HostIdProblem):
            continue
        async with conn.transaction():
            records = await _records(conn, host)
        for domain in host.domains if records else ():
            try:
                queued += await _check(conn, resolver, host, records, domain, listed_at)
            except Exception:  # noqa: BLE001 - one domain's failure must not strand the others
                _log.warning(
                    "reconciler: could not check domain %s on %s; retrying next pass",
                    domain.name,
                    label,
                    exc_info=True,
                )
        await _forget_absent(conn, host, records)
    return queued


_ROWS_OF_HOST: LiteralString = "kind = %(kind)s AND (name = %(name)s OR host_uri = %(uri)s)"


async def _rows(conn: AsyncConnection, host: HostDomains) -> list[UUID]:
    """Return the ``resources`` rows that this listing came from."""
    cursor = await conn.execute(
        f"SELECT id FROM resources WHERE {_ROWS_OF_HOST} ORDER BY id",
        {"kind": host.kind.value, "name": host.resource_name, "uri": host.host_uri},
    )
    return [row[0] for row in await cursor.fetchall()]


async def _records(
    conn: AsyncConnection, host: HostDomains, *, lock: bool = False
) -> dict[UUID, dict[str, str]]:
    """Return the leaked domains recorded for each ``resources`` row of this host.

    A row that was accepted with another ID than the listed one is left out: its address now leads
    to another machine, whose domains say nothing about it. So is one that had an ID which is now
    missing. An ID that could not be read proves nothing, so the row stays in unless it is already
    closed for one of these reasons.

    With ``lock``, nobody else changes these rows or places work on them until the transaction ends.
    """
    query: LiteralString = (
        f"SELECT id, leaked_domains FROM resources WHERE {_ROWS_OF_HOST} "
        "AND CASE WHEN %(unreadable)s THEN accepted_host_id IS NULL "
        "OR COALESCE(host_block, '') NOT IN ('missing', 'changed') "
        "ELSE accepted_host_id IS NOT DISTINCT FROM %(read)s::uuid END ORDER BY id"
    )
    cursor = await conn.execute(
        query + (" FOR NO KEY UPDATE" if lock else ""),
        {
            "kind": host.kind.value,
            "name": host.resource_name,
            "uri": host.host_uri,
            "unreadable": host.host_id is HostIdProblem.UNREADABLE,
            "read": None if isinstance(host.host_id, HostIdProblem) else host.host_id,
        },
    )
    return {row[0]: row[1] for row in await cursor.fetchall()}


async def _warn_unlisted(
    conn: AsyncConnection, hosts: Sequence[HostDomains], listed_at: datetime, said: set[str]
) -> None:
    """Warn once about each row that waits for an ID although no host in this pass belongs to it."""
    async with conn.transaction():
        listed = {row for host in hosts for row in await _rows(conn, host)}
        cursor = await conn.execute(
            "SELECT id, kind FROM resources WHERE host_block = %s AND kind <> %s "
            "AND created_at < %s ORDER BY id",
            (HostBlock.NOT_READ, ResourceKind.BYO_HOST, listed_at),
        )
        waiting = await cursor.fetchall()
    for row_id, kind in waiting:
        if row_id not in listed and str(row_id) not in said:
            said.add(str(row_id))
            _log.warning(
                "reconciler: no host that this reconciler can list belongs to %s resource %s, so "
                "it takes no new work; see docs/operating/runbooks/host-id.md",
                kind,
                row_id,
            )


async def _record_host_id(
    conn: AsyncConnection, host: HostDomains, rows: list[UUID], label: str, said: set[str]
) -> None:
    """Store the ID that the host reported, close or open its rows, and warn once about a problem.

    An unreadable ID proves nothing, so it changes nothing. The ID itself is never logged. ``said``
    remembers what this runner already warned about.
    """
    if host.host_id is HostIdProblem.UNREADABLE:
        text = HostIdProblem.UNREADABLE.value
    else:
        reading = None if isinstance(host.host_id, HostIdProblem) else host.host_id
        try:
            async with conn.transaction():
                blocks = await record_reading(conn, rows, reading)
        except UniqueViolation:
            _log.info("reconciler: another row was opened for the host of %s; next pass", label)
            return
        block = next((block for block in blocks if block is not None), None)
        if block is None:
            # A repaired problem may come back. An unreadable ID can come and go with every pass.
            said.intersection_update({HostIdProblem.UNREADABLE.value})
            return
        text = f"{block.value}, so the resource takes no new work"
    if text not in said:
        said.add(text)
        _log.warning(
            "reconciler: KDIVE host ID of %s: %s; see docs/operating/runbooks/host-id.md",
            label,
            text,
        )


async def _check(
    conn: AsyncConnection,
    resolver: ProviderResolver,
    host: HostDomains,
    records: dict[UUID, dict[str, str]],
    domain: OwnedDomain,
    listed_at: datetime,
) -> bool:
    """Record one domain if it is leaked; return whether its teardown was queued."""
    if not _undecided(records, domain.name):
        return False
    async with conn.transaction():
        if await _problem(conn, resolver, host, records, domain, listed_at) is None:
            return False
    system_id = _system_id(domain)
    async with conn.transaction():
        records = await _records(conn, host, lock=True)
        rows = _undecided(records, domain.name)
        async with (
            nullcontext()
            if system_id is None
            else advisory_xact_lock(conn, LockScope.SYSTEM, system_id)
        ):
            problem = await _problem(conn, resolver, host, records, domain, listed_at)
            if problem is None or not rows:
                return False
            queued = False
            if any(domain.name in recorded for recorded in records.values()):
                problem = problem or "it was recorded before and is still there"
            elif problem == _EXACT and system_id is not None:
                queued = await _queue_teardown(conn, system_id)
                problem = "" if queued else "its teardown could not be queued"
            state = LeakedDomain.REMOVING if queued else LeakedDomain.UNINSPECTED
            await conn.execute(
                "UPDATE resources SET leaked_domains = leaked_domains "
                "|| jsonb_build_object(%s::text, %s::text) WHERE id = ANY(%s)",
                (domain.name, state.value, rows),
            )
    where = host.shown_as
    if queued:
        _log.info("reconciler: leaked domain %s on %s -> teardown queued", domain.name, where)
    else:
        _log.warning(
            "reconciler: leaked domain %s on %s needs an operator: %s; it is left alone and the "
            "host takes no new work",
            domain.name,
            where,
            problem,
        )
    return queued


def _undecided(records: dict[UUID, dict[str, str]], name: str) -> list[UUID]:
    """The rows on which the domain has no record yet, or a removal that may have ended."""
    return [
        row_id
        for row_id, recorded in records.items()
        if recorded.get(name) in (None, LeakedDomain.REMOVING)
    ]


def _system_id(domain: OwnedDomain) -> UUID | None:
    return domain.system_id or system_id_from_domain_name(domain.name)


async def _problem(
    conn: AsyncConnection,
    resolver: ProviderResolver,
    host: HostDomains,
    records: dict[UUID, dict[str, str]],
    domain: OwnedDomain,
    listed_at: datetime,
) -> str | None:
    """Say why a leaked domain cannot be removed, or ``_EXACT`` if it can.

    ``None`` means that it is not leaked, or that it may have changed since the listing. The answer
    is final only under the lock on the System.
    """
    system_id = _system_id(domain)
    if system_id is None:
        return "neither its tag nor its name identifies a System"
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            _SYSTEM_SQL,
            {
                "system_id": system_id,
                "resource_ids": None,
                "host_ids": await same_machine(conn, list(records)),
                "listed_at": listed_at,
            },
        )
        system: dict[str, Any] | None = await cur.fetchone()
    if system is None:
        return "this database has no such System"
    if not system["on_host"]:
        return "its System belongs to another host"
    runtime = resolver.resolve(host.kind)
    if domain.name != runtime.system_handle(system_id, system["domain_name"]):
        return "its System uses another domain name"
    if system["changed"]:
        return None
    # A failed teardown makes a failed System count as remaining again, so a removal that this sweep
    # queued is judged by its job.
    removing = any(
        recorded.get(domain.name) == LeakedDomain.REMOVING for recorded in records.values()
    )
    if system["may_exist"] and not removing:
        return None
    match system["job_state"]:
        case JobState.QUEUED | JobState.RUNNING:
            return None
        case JobState.FAILED | JobState.CANCELED:
            return f"the teardown of its System is {system['job_state']}"
    if domain.system_id is None:
        return "it has no usable ownership tag"
    if system["automatic"]:  # as `_queue_teardown` marks it, also after the record is gone
        return "the teardown of its System has no automatic repeat left"
    if system["result"] == EffectResult.UNKNOWN:
        return "the result of the last change to its System is unknown"
    try:
        owned = await authority_system_binding(conn, system_id) is not None
    except CategorizedError:
        owned = True
    if owned:
        return "its System belongs to a provider-host authority"
    return _EXACT if runtime.change_recovery is not None else "its provider cannot tear it down yet"


async def _queue_teardown(conn: AsyncConnection, system_id: UUID) -> bool:
    """Queue the System's teardown again; the System is gone and keeps its state."""
    system = await SYSTEMS.get(conn, system_id)
    if system is None:
        return False
    job = await enqueue_control_teardown(
        conn,
        system,
        Authorizing(
            principal=SYSTEM_RECONCILER_PRINCIPAL, agent_session=None, project=system.project
        ),
        recycle=queue.JobRecyclePolicy.TERMINAL,
        replay_once=False,
    )
    if job.state is not JobState.QUEUED:
        return False
    await audit.record_system(
        conn,
        principal=SYSTEM_RECONCILER_PRINCIPAL,
        event=audit.AuditEvent(
            tool="systems.teardown",
            object_kind="systems",
            object_id=system_id,
            transition="teardown:queued",
            args={"system_id": str(system_id)},
            project=system.project,
        ),
    )
    return True


async def _forget_absent(
    conn: AsyncConnection, host: HostDomains, records: dict[UUID, dict[str, str]]
) -> None:
    """Drop the records of removed and of inspected domains that the host no longer has."""
    listed = {domain.name for domain in host.domains}

    def absent(recorded: dict[str, str]) -> list[str]:
        return [
            name
            for name, state in recorded.items()
            if name not in listed and state != LeakedDomain.UNINSPECTED
        ]

    if not any(map(absent, records.values())):
        return
    async with conn.transaction():
        for row_id, recorded in (await _records(conn, host, lock=True)).items():
            if names := absent(recorded):
                await conn.execute(
                    "UPDATE resources SET leaked_domains = leaked_domains - %s::text[] "
                    "WHERE id = %s",
                    (names, row_id),
                )
