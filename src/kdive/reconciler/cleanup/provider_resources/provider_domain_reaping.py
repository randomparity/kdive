"""The leaked-domain cleanup lane."""

from __future__ import annotations

import logging

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.domain.capacity.state import JobState, SystemState
from kdive.domain.operations.jobs import JobKind
from kdive.providers.infra.reaping import InfraReaper
from kdive.providers.shared.runtime_paths import system_id_from_domain_name
from kdive.services.effects import is_held

_log = logging.getLogger(__name__)

_TEARDOWN_JOB_IN_FLIGHT_STATE_VALUES = (JobState.QUEUED.value, JobState.RUNNING.value)
_TEARDOWN_JOB_KIND_VALUE = JobKind.TEARDOWN.value
_TORN_DOWN_SYSTEM_STATE_VALUE = SystemState.TORN_DOWN.value


async def repair_leaked_domains(conn: AsyncConnection, reaper: InfraReaper) -> int:
    """Destroy provider domains whose owning System is gone, unheld and has no teardown in flight.

    The owning System is the domain's metadata tag when present, else the System encoded in
    its ``kdive-<uuid>`` name (ADR-0111): a genuinely orphaned domain that lost its tag but
    matches the naming convention is still ours, and is reaped once no live ``systems`` row
    backs it. A name that does not match the convention is foreign/unmanaged and never
    reaped. The metadata tag stays authoritative when present; the name is a fallback only.
    """
    domains = await reaper.list_owned()
    reaped = 0
    for domain in domains:
        system_id = domain.system_id or system_id_from_domain_name(domain.name)
        if system_id is None:
            continue  # not a kdive System domain → foreign/unmanaged → never reaped
        async with (
            conn.transaction(),
            advisory_xact_lock(conn, LockScope.SYSTEM, system_id),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                "SELECT 1 FROM systems WHERE id = %s AND state <> %s",
                (system_id, _TORN_DOWN_SYSTEM_STATE_VALUE),
            )
            has_live_row = await cur.fetchone() is not None
            await cur.execute(
                "SELECT 1 FROM jobs WHERE state = ANY(%s) "
                "  AND kind = %s AND payload->>'system_id' = %s",
                (
                    list(_TEARDOWN_JOB_IN_FLIGHT_STATE_VALUES),
                    _TEARDOWN_JOB_KIND_VALUE,
                    str(system_id),
                ),
            )
            teardown_in_flight = await cur.fetchone() is not None
            held = await is_held(conn, system_id)
        if has_live_row or teardown_in_flight or held:
            continue
        try:
            await reaper.destroy(domain.name)
        except Exception:  # noqa: BLE001 - one domain's failure must not strand the others
            _log.warning(
                "reconciler: destroy of leaked domain %s failed; retry next pass",
                domain.name,
                exc_info=True,
            )
            continue
        reaped += 1
        _log.info("reconciler: leaked domain %s (system %s) reaped", domain.name, system_id)
    return reaped
