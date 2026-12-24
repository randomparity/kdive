"""Close recorded changes whose worker did not finish them (#3940)."""

from __future__ import annotations

import asyncio
import logging

from psycopg import AsyncConnection
from psycopg.rows import class_row

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.domain.catalog.resources import ResourceKind
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderBinding, ProviderResolver
from kdive.providers.ports.work_status import ChangeTarget, RecordedChange, WorkState
from kdive.services.effects import Effect, EffectOperation, EffectResult, Hold, with_proofs

_log = logging.getLogger(__name__)

# A worker's reboot says nothing about a provider that runs on another host.
_RUNS_ON_WORKER_HOST = frozenset({ResourceKind.LOCAL_LIBVIRT, ResourceKind.FAULT_INJECT})


async def recover_unfinished_effects(conn: AsyncConnection, resolver: ProviderResolver) -> int:
    """Close each unfinished change that has both proofs; return how many were closed.

    The proofs are that the worker which made the call is finished or dead, and that the provider
    can no longer act on it. Without both, the change stays open and keeps its System held.
    """
    async with conn.transaction(), conn.cursor(row_factory=class_row(Effect)) as cur:
        await cur.execute("SELECT * FROM effects WHERE closed_at IS NULL ORDER BY begun_at, id")
        effects = await cur.fetchall()
    closed = 0
    for effect in effects:
        hold = await with_proofs(conn, effect)
        if not hold.worker_ended:
            continue
        result = await _ask_provider(conn, resolver, hold)
        if result is not None and await _close(conn, effect, result):
            closed += 1
            _log.info(
                "reconciler: %s of system %s recovered as %s",
                effect.operation,
                effect.system_id,
                result.value,
            )
    return closed


async def _ask_provider(
    conn: AsyncConnection, resolver: ProviderResolver, hold: Hold
) -> EffectResult | None:
    try:
        async with conn.transaction():
            binding = await resolver.binding_for_system(
                conn, hold.effect.system_id, invocation=ProviderInvocation.synchronous()
            )
        return await asyncio.to_thread(_inspect, binding, hold)
    except Exception:  # noqa: BLE001 - one unreachable System must not block the others
        _log.warning(
            "reconciler: system %s stays held; its unfinished %s could not be inspected",
            hold.effect.system_id,
            hold.effect.operation,
            exc_info=True,
        )
        return None


def _inspect(binding: ProviderBinding, hold: Hold) -> EffectResult | None:
    """Return what the change did, or ``None`` while the provider may still act on it."""
    effect, runtime = hold.effect, binding.runtime
    answer = runtime.check_work(
        RecordedChange(effect.job_id, effect.claim_number, effect.operation),
        ChangeTarget(effect.system_id, effect.domain_name),
    )
    if answer.found is not None:
        return EffectResult(answer.found.value)
    if answer.state is not WorkState.UNKNOWN:
        return None
    presence = runtime.domain_presence
    # A fault here propagates: a target that cannot be reached stays held.
    gone = presence is not None and not presence.is_defined(effect.domain_name)
    if gone and effect.operation == EffectOperation.TEARDOWN:
        # Teardown removes the domain before its files, so files may remain.
        return EffectResult.PARTIAL
    if hold.host_rebooted and binding.kind in _RUNS_ON_WORKER_HOST:
        return EffectResult.UNKNOWN
    return None


async def _close(conn: AsyncConnection, effect: Effect, result: EffectResult) -> bool:
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, effect.system_id):
        cursor = await conn.execute(
            "UPDATE effects SET closed_at = clock_timestamp(), result = %s, "
            "closed_by = 'recovery' WHERE id = %s AND closed_at IS NULL",
            (result.value, effect.id),
        )
        return cursor.rowcount == 1
