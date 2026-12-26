"""Uses of a reusable build that installs of an older version recorded (#3942).

An install now records its change in ``effects``, which keeps the build while it is open. The rows
listed and recovered here were left by workers that died before that upgrade.
"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from psycopg import AsyncConnection

from kdive.db.locks import require_top_level_transaction


@dataclass(frozen=True, slots=True)
class BuildUseDiagnostic:
    """One tenant-authorized persistent build-use diagnostic row."""

    use_id: UUID
    investigation_id: UUID
    generation: UUID
    job_id: UUID
    attempt: int
    holder_worker_id: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class BuildUseDiagnosticPage:
    """One bounded keyset page returned by the protected diagnostic function."""

    rows: tuple[BuildUseDiagnostic, ...]
    truncated: bool


async def list_build_uses_page(
    conn: AsyncConnection,
    *,
    authorized_projects: tuple[str, ...],
    limit: int,
    after: tuple[datetime, UUID] | None,
) -> BuildUseDiagnosticPage:
    """Read one oldest-first tenant-scoped diagnostic page through the guarded SQL seam."""
    after_created_at, after_use_id = after if after is not None else (None, None)
    raw_rows = await (
        await conn.execute(
            "SELECT use_id, investigation_id, generation, job_id, attempt, "
            "holder_worker_id, created_at, page_truncated "
            "FROM public.list_investigation_build_uses("
            "%s::text[], %s::timestamptz, %s::uuid, %s)",
            (list(authorized_projects), after_created_at, after_use_id, limit),
        )
    ).fetchall()
    rows = tuple(BuildUseDiagnostic(*row[:7]) for row in raw_rows)
    return BuildUseDiagnosticPage(rows=rows, truncated=bool(raw_rows[0][7]) if raw_rows else False)


async def recover_build_use_after_confirmed_worker_death(
    conn: AsyncConnection,
    use_id: UUID,
    *,
    authorized_projects: tuple[str, ...],
    confirmed_worker_id: str,
    recovered_by: str,
    evidence: str,
    reason: str,
) -> bool:
    """Release a stranded use only after external proof that its worker process died.

    Time and the job lease are deliberately not evidence: ADR-0018 permits the old handler to
    continue after heartbeat loss and job reclaim. This explicit operator/reconciler path records
    the independently obtained evidence before removing the persistent pin.
    """
    if not recovered_by.strip() or not evidence.strip() or not reason.strip():
        raise ValueError("actor, independent worker-death evidence, and reason must be non-empty")
    if (
        len(recovered_by.encode()) > 255
        or len(evidence.encode()) > 1024
        or len(reason.encode()) > 512
    ):
        raise ValueError("recovery actor, evidence, or reason exceeds its storage bound")
    require_top_level_transaction(conn, "recover_build_use_after_confirmed_worker_death")
    async with conn.transaction():
        return await recover_build_use_in_transaction(
            conn,
            use_id,
            authorized_projects=authorized_projects,
            confirmed_worker_id=confirmed_worker_id,
            recovered_by=recovered_by,
            evidence=evidence,
            reason=reason,
        )


async def recover_build_use_in_transaction(
    conn: AsyncConnection,
    use_id: UUID,
    *,
    authorized_projects: tuple[str, ...],
    confirmed_worker_id: str,
    recovered_by: str,
    evidence: str,
    reason: str,
) -> bool:
    """Invoke the bounded evidence-checked recovery inside the caller's audit transaction."""
    if not recovered_by.strip() or not evidence.strip() or not reason.strip():
        raise ValueError("actor, independent worker-death evidence, and reason must be non-empty")
    if (
        len(recovered_by.encode()) > 255
        or len(evidence.encode()) > 1024
        or len(reason.encode()) > 512
    ):
        raise ValueError("recovery actor, evidence, or reason exceeds its storage bound")
    row = await (
        await conn.execute(
            "SELECT public.recover_investigation_build_use(%s, %s::text[], %s, %s, %s)",
            (use_id, list(authorized_projects), confirmed_worker_id, recovered_by, reason),
        )
    ).fetchone()
    assert row is not None
    return bool(row[0])
