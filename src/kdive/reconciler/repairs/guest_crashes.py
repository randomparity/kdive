"""Go on asking whether a ``crashing`` guest crashed, after its job has ended (#3989, ADR 0902)."""

from __future__ import annotations

import asyncio
import functools
import logging
from uuid import UUID

from psycopg import AsyncConnection

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import SYSTEMS
from kdive.domain.capacity.state import SystemState
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.ports.guest_crash import CrashAnswer
from kdive.reconciler.repairs.allocations import SYSTEM_RECONCILER_PRINCIPAL
from kdive.security import audit
from kdive.services.effects import is_held
from kdive.services.systems.guest_crash import active_crash_job, last_request, save_seen

_log = logging.getLogger(__name__)

_SYSTEMS_PER_PASS = 5  # one question can take some seconds, and other repairs wait for it


async def find_guest_crashes(conn: AsyncConnection, resolver: ProviderResolver) -> int:
    """Drive each ``crashing`` System whose guest is seen to have crashed to ``crashed``.

    A System stays ``crashing`` while its crash call is unfinished or its job still looks for the
    crash, and as long as the provider sees none. One without a saved request, from before
    migration 0226, is never called crashed. If there are too many for one pass, chance selects
    them, so each gets its turn.
    """
    async with conn.transaction():
        cursor = await conn.execute(
            "SELECT id FROM systems WHERE state = %s ORDER BY random() LIMIT %s",
            (SystemState.CRASHING.value, _SYSTEMS_PER_PASS),
        )
        systems = [row[0] for row in await cursor.fetchall()]
    found = 0
    for system_id in systems:
        try:
            found += await _find_crash(conn, resolver, system_id)
        except Exception:  # noqa: BLE001 - one unreachable guest must not block the others
            _log.warning(
                "reconciler: could not ask whether the guest of system %s crashed",
                system_id,
                exc_info=True,
            )
    return found


async def _find_crash(conn: AsyncConnection, resolver: ProviderResolver, system_id: UUID) -> bool:
    if await is_held(conn, system_id) or await active_crash_job(conn, system_id) is not None:
        return False
    crash = await last_request(conn, system_id)
    if crash is None:
        return False
    async with conn.transaction():
        binding = await resolver.binding_for_system(
            conn, system_id, invocation=ProviderInvocation.synchronous()
        )
    port = binding.runtime.guest_crash
    if port is None:
        return False
    answer = await asyncio.to_thread(port.crashed_since, crash.domain_name, crash.mark)
    if answer is CrashAnswer.UNKNOWN:
        _log.warning(
            "reconciler: the provider cannot tell whether the guest of system %s crashed; for a "
            "local guest, check that this process can read its console log",
            system_id,
        )
    if answer is not CrashAnswer.CRASHED:
        return False
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        system = await SYSTEMS.get(conn, system_id)
        if system is None or system.state is not SystemState.CRASHING:
            return False
        # The guest that was asked may have been replaced, and the new one asked to crash.
        if await last_request(conn, system_id) != crash:
            return False
        if await active_crash_job(conn, system_id) is not None:
            return False
        record = functools.partial(_record, conn)
        await save_seen(conn, system, crash, record)
    _log.info("reconciler: the guest of system %s crashed", system_id)
    return True


async def _record(conn: AsyncConnection, event: audit.AuditEvent) -> None:
    await audit.record_system(conn, principal=SYSTEM_RECONCILER_PRINCIPAL, event=event)
