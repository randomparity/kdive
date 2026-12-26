"""Provider-neutral core cleanup after proved physical System absence (ADR-0851)."""

from __future__ import annotations

import asyncio
import logging
import shutil
from typing import LiteralString, Protocol
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from kdive.artifacts.console.sidecar import sidecar_object_name
from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.remote_module_attempt_obligations import RemoteModuleAttemptObligationRepository
from kdive.db.repositories import SYSTEMS, delete_devices_for_system, delete_snapshots_for_system
from kdive.domain.capacity.state import SystemState
from kdive.domain.lifecycle.records import System
from kdive.providers.shared.runtime_paths import pcap_dir
from kdive.security.secrets.system_bootstrap_key import delete_system_bootstrap_key
from kdive.services.allocation.occupancy import OCCUPYING_ALLOCATION_STATE_VALUES
from kdive.services.effects import EffectOperation, EffectResult, last_change
from kdive.store.objectstore import artifact_key

_log = logging.getLogger(__name__)
_CONSOLE_TENANT = "local"
_CONSOLE_PART_LIKE: LiteralString = "%console-part-%"
_SYSRQ_DIAGNOSTIC_LIKE: LiteralString = "%sysrq-diagnostic-%"
_SELECT_ARTIFACT_ROWS_SQL: LiteralString = (
    "SELECT id, object_key FROM artifacts WHERE owner_kind = 'systems' "
    "AND owner_id = %s AND object_key LIKE %s"
)
_DELETE_ARTIFACT_ROW_SQL: LiteralString = "DELETE FROM artifacts WHERE id = %s"


class RetiredKeyBatchDeleter(Protocol):
    """Bounded object-store retirement surface for System teardown artifacts."""

    def delete_retired_key_batch(self, key: str, limit: int) -> bool: ...


async def guest_is_leaving(conn: AsyncConnection, system: System) -> bool:
    """Whether a teardown of the System is waiting or running, or its Allocation lost its slot."""
    cur = await conn.execute(
        "SELECT EXISTS (SELECT 1 FROM jobs WHERE dedup_key = %s AND state IN ('queued', 'running'))"
        " OR NOT EXISTS (SELECT 1 FROM allocations WHERE id = %s AND state = ANY(%s))",
        (f"{system.id}:teardown", system.allocation_id, OCCUPYING_ALLOCATION_STATE_VALUES),
    )
    row = await cur.fetchone()
    return row is None or row[0]


async def _system_artifact_rows(
    conn: AsyncConnection, system_id: UUID, object_key_like: LiteralString
) -> list[tuple[UUID, str]]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_SELECT_ARTIFACT_ROWS_SQL, (system_id, object_key_like))
        return [(row["id"], row["object_key"]) for row in await cur.fetchall()]


async def _reclaim_system_artifact_rows(
    conn: AsyncConnection,
    store: RetiredKeyBatchDeleter,
    system_id: UUID,
    object_key_like: LiteralString,
) -> None:
    for artifact_id, key in await _system_artifact_rows(conn, system_id, object_key_like):
        try:
            complete = await asyncio.to_thread(store.delete_retired_key_batch, key, 20)
        except Exception:  # noqa: BLE001 - teardown must preserve every retryable row
            _log.warning(
                "best-effort retired-key batch for System artifact %s failed; retaining its row",
                key,
                exc_info=True,
            )
            continue
        if not complete:
            _log.info(
                "System artifact %s has more retired versions; retaining its row for retry", key
            )
            continue
        async with conn.transaction():
            await conn.execute(_DELETE_ARTIFACT_ROW_SQL, (artifact_id,))


async def _reclaim_console_artifacts(
    conn: AsyncConnection, store: RetiredKeyBatchDeleter, system_id: UUID
) -> None:
    await _reclaim_system_artifact_rows(conn, store, system_id, _CONSOLE_PART_LIKE)
    sidecar_key = artifact_key(_CONSOLE_TENANT, "systems", str(system_id), sidecar_object_name())
    try:
        complete = await asyncio.to_thread(store.delete_retired_key_batch, sidecar_key, 20)
    except Exception:  # noqa: BLE001 - the System-object sweep owns durable continuation
        _log.warning(
            "best-effort retired-key batch for System sidecar %s failed",
            sidecar_key,
            exc_info=True,
        )
    else:
        if not complete:
            _log.info(
                "System sidecar %s has more retired versions; System sweep will retry", sidecar_key
            )


async def _reclaim_sysrq_artifacts(
    conn: AsyncConnection, store: RetiredKeyBatchDeleter, system_id: UUID
) -> None:
    await _reclaim_system_artifact_rows(conn, store, system_id, _SYSRQ_DIAGNOSTIC_LIKE)


async def teardown_completed(conn: AsyncConnection, system: System) -> bool:
    """Return whether the System is already torn down and only its state is behind.

    The last change that did anything decides, as in ``REMAINING_SYSTEMS``, so that the reconciler
    either saves this end or restarts the teardown (#4017).
    """
    if system.state is not SystemState.TEARING_DOWN:
        return False
    last = await last_change(conn, system.id, skip_nothing=True)
    return (
        last is not None
        and last.operation == EffectOperation.TEARDOWN
        and last.result == EffectResult.COMPLETED
    )


async def settle_torn_down(conn: AsyncConnection, system_id: UUID) -> bool:
    """Record that a System's domain, snapshots and devices are gone (#3940).

    Runs in the caller's transaction, under the System lock. Returns whether the System moved to
    ``torn_down``, which the caller must audit; a System that is already terminal keeps its state.
    """
    await delete_snapshots_for_system(conn, system_id)
    await delete_devices_for_system(conn, system_id)
    await delete_system_bootstrap_key(conn, system_id)
    system = await SYSTEMS.get(conn, system_id)
    if system is None or system.state is not SystemState.TEARING_DOWN:
        return False
    obligations = RemoteModuleAttemptObligationRepository()
    await obligations.worker_discharge_system_mutation_obligations(conn, system_id)
    await SYSTEMS.update_state(conn, system_id, SystemState.TORN_DOWN)
    return True


async def reclaim_system_core_after_provider_teardown(
    conn: AsyncConnection,
    artifact_store: RetiredKeyBatchDeleter,
    system_id: UUID,
    *,
    reclaim_snapshot_ledger: bool,
    reclaim_device_ledger: bool,
    discharge_mutation_obligations: bool,
) -> None:
    """Reclaim core state only after a provider proves physical System absence."""
    async with conn.transaction(), advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
        if reclaim_snapshot_ledger:
            await delete_snapshots_for_system(conn, system_id)
        if reclaim_device_ledger:
            # The provider proved physical absence, so there is no device left to release.
            await delete_devices_for_system(conn, system_id)
        if discharge_mutation_obligations:
            # The worker-fenced form: every caller of this helper that discharges runs under
            # kdive_worker or kdive_reconciler, and neither holds UPDATE on the obligations
            # table (ADR-0629, #2302).
            obligations = RemoteModuleAttemptObligationRepository()
            await obligations.worker_discharge_system_mutation_obligations(conn, system_id)
    async with conn.transaction():
        await delete_system_bootstrap_key(conn, system_id)
    await asyncio.to_thread(shutil.rmtree, str(pcap_dir(system_id)), ignore_errors=True)
    try:
        await _reclaim_console_artifacts(conn, artifact_store, system_id)
        await _reclaim_sysrq_artifacts(conn, artifact_store, system_id)
    except Exception:  # noqa: BLE001 - reclaim is best-effort; teardown must still succeed
        _log.warning(
            "best-effort System-artifact reclaim for system %s failed",
            system_id,
            exc_info=True,
        )


__all__ = [
    "RetiredKeyBatchDeleter",
    "reclaim_system_core_after_provider_teardown",
    "settle_torn_down",
    "teardown_completed",
]
