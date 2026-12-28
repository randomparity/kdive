"""Worker handler for the internal ``console_rotate`` job (local rotation, #892, ADR-0273).

Reads a running System's growing console log and turns the new text into redacted gzip parts with
the pure :func:`~kdive.artifacts.console.rotation.rotate`. The parts are uploaded without a lock
(ADR-0519), each attempt under names of its own. Then one transaction checks the worker's claim and
the position that the attempt started from, and saves the rows of the parts and the new position
(#3989). An attempt that fails the check saves nothing and deletes what it uploaded.

A log that the worker may not read (a non-root worker, ADR-0223) gives no parts and does not fail
the job. Each part is stamped with the System's most-recently-booted Run as a correlation attribute
(ADR-0279); ownership stays System-owned.
"""

from __future__ import annotations

import asyncio
import gzip
import logging
from collections.abc import Callable
from typing import LiteralString, NamedTuple
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.artifacts.catalog.discard import discard_unregistered_objects
from kdive.artifacts.catalog.registration import register_artifact_row
from kdive.artifacts.console.cursor import read_cursor, save_cursor
from kdive.artifacts.console.rotation import (
    RotationResult,
    RotationState,
    SealedPart,
    part_object_name,
    rotate,
)
from kdive.artifacts.storage import ArtifactWriteRequest, StoredArtifact
from kdive.db.repositories import ARTIFACTS
from kdive.domain.capacity.state import SystemState
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.models import HandlerRegistry
from kdive.jobs.payloads import ConsoleRotatePayload, load_payload
from kdive.providers.shared.runtime_paths import console_log_path, read_boot_log
from kdive.security.secrets.redaction import Redactor
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.effects import locked_target, require_claim
from kdive.services.runs.steps import latest_booted_run_id
from kdive.store.objectstore import ObjectStore

_log = logging.getLogger(__name__)

# The tenant of the per-Run console evidence (boot_console.py), so ``artifacts.get`` serves both
# from the same owner prefix.
_TENANT = "local"
_OWNER_KIND = "systems"
# Same retention class on both providers (remote sets it in console/wiring.py). No retention sweep
# reclaims system-owned console evidence (gc.py excludes console/vmcore, pins owner_kind='runs'), so
# console parts are bounded by teardown reclaim, not an expiry sweep.
_RETENTION_CLASS = "console"

# Parts are saved only while the System is live (the sweep's predicate, console_rotation.py). A job
# queued before a teardown can run after it, when the parts are already gone and the log is still
# there. The teardown sets its state under the System lock, and the check runs under it too.
_LIVE_STATES: frozenset[SystemState] = frozenset(
    {
        SystemState.READY,
        SystemState.RESTORING,  # keep sealing the console across a revert (ADR-0378)
        SystemState.PAUSED,  # keep sealing while the guest is suspended (ADR-0378)
        SystemState.CRASHING,
        SystemState.CRASHED,
    }
)

_SYSTEM_STATE_SQL: LiteralString = "SELECT state FROM systems WHERE id = %s"


def _make_redactor(secret_registry: SecretRegistry) -> Callable[[bytes], bytes]:
    """Wrap the text redactor into the ``bytes -> bytes`` redaction ``rotate`` expects.

    ``rotate`` redacts the whole pending region once before any part boundary, so decoding,
    redacting, and re-encoding the whole buffer keeps a boundary-straddling secret contiguous.
    """
    redactor = Redactor(registry=secret_registry)

    def _redact(buffer: bytes) -> bytes:
        return redactor.redact_text(buffer.decode("utf-8", "replace")).encode("utf-8")

    return _redact


async def _system_is_live(conn: AsyncConnection, system_id: UUID) -> bool:
    row = await (await conn.execute(_SYSTEM_STATE_SQL, (system_id,))).fetchone()
    return row is not None and SystemState(row[0]) in _LIVE_STATES


async def _key_unregistered(conn: AsyncConnection, object_key: str) -> bool:
    found = await conn.execute("SELECT 1 FROM artifacts WHERE object_key = %s", (object_key,))
    return await found.fetchone() is None


def _put_part(
    store: ObjectStore, system_id: UUID, attempt: UUID, part: SealedPart
) -> StoredArtifact:
    return store.put_artifact(
        ArtifactWriteRequest(
            tenant=_TENANT,
            owner_kind=_OWNER_KIND,
            owner_id=str(system_id),
            name=f"{part_object_name(part.gen, part.index)}-{attempt}",
            data=gzip.compress(part.redacted),
            sensitivity=Sensitivity.REDACTED,
            retention_class=_RETENTION_CLASS,
            content_encoding="gzip",
        )
    )


class _Plan(NamedTuple):
    """One rotation: where it starts, its parts with the next position, and the Run it is for."""

    start: RotationState
    result: RotationResult
    run_id: UUID | None


async def _plan_rotation(
    conn: AsyncConnection, system_id: UUID, redact: Callable[[bytes], bytes]
) -> _Plan | None:
    """Read the position and the log and derive the parts, or return ``None`` if there is no work.

    It takes no lock. :func:`_save` repeats the checks that matter.
    """
    if not await _system_is_live(conn, system_id):
        _log.info("system %s is no longer live; rotating nothing", system_id)
        return None
    start = await read_cursor(conn, system_id)
    # Before the text, so that a boot that begins during the read does not get the text of the boot
    # before it. A boot is recorded a moment before it empties the log, so a rotation at just that
    # moment can still name the wrong one of the two Runs.
    run_id = await _resolve_run_id(conn, system_id)
    try:
        boot, text = await asyncio.to_thread(read_boot_log, console_log_path(system_id))
    except CategorizedError:
        _log.warning(
            "console log for system %s is unreadable; registering no console parts",
            system_id,
            exc_info=True,
        )
        return None
    result = rotate(start, text, boot, redact)
    return _Plan(start, result, run_id)


async def _save(
    conn: AsyncConnection,
    job: Job,
    system_id: UUID,
    plan: _Plan,
    stored: list[StoredArtifact],
    credential: SecretStr,
) -> bool:
    """Save the rows of the parts and the new position together, or nothing.

    Raises:
        ClaimLost: The worker no longer holds the job.
    """
    async with locked_target(conn, system_id, None):
        if not await _system_is_live(conn, system_id):
            _log.info("system %s stopped being live during its console rotation", system_id)
            return False
        await require_claim(conn, job, credential=credential)
        if await read_cursor(conn, system_id) != plan.start:
            _log.info("another job rotated the console of system %s first", system_id)
            return False
        for part in stored:
            row = register_artifact_row(
                part, owner_kind=_OWNER_KIND, owner_id=system_id, run_id=plan.run_id
            )
            await ARTIFACTS.insert(conn, row)
        await save_cursor(conn, system_id, plan.result.next_state)
    return True


async def _resolve_run_id(conn: AsyncConnection, system_id: UUID) -> UUID | None:
    """Resolve the System's most-recently-booted Run for part attribution (ADR-0279, #935).

    Best-effort: a resolution failure logs once and degrades to ``None`` (uncorrelated parts) so a
    transient query error never fails the rotation job or stalls the rotation — capture stays
    best-effort (ADR-0273).
    """
    try:
        return await latest_booted_run_id(conn, system_id)
    except Exception:
        _log.warning(
            "resolving the booted Run for system %s failed; sealing parts uncorrelated",
            system_id,
            exc_info=True,
        )
        return None


async def console_rotate_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    credential: SecretStr,
    secret_registry: SecretRegistry,
    artifact_store: ObjectStore,
) -> str | None:
    """Rotate a System's growing console into redacted gzip parts.

    Returns ``None`` if it saved nothing because the System is not live, its log is unreadable, or
    another job was first. The next rotation then starts from the saved position.
    """
    system_id = UUID(load_payload(job, ConsoleRotatePayload).system_id)
    plan = await _plan_rotation(conn, system_id, _make_redactor(secret_registry))
    if plan is None:
        return None
    if plan.result.next_state == plan.start:
        return str(system_id)
    attempt = uuid4()
    stored: list[StoredArtifact] = []
    saved = False
    try:
        for part in plan.result.parts:
            stored.append(
                await asyncio.to_thread(_put_part, artifact_store, system_id, attempt, part)
            )
        saved = await _save(conn, job, system_id, plan, stored, credential)
    finally:
        if not saved:
            await discard_unregistered_objects(
                artifact_store, stored, still_unregistered=lambda key: _key_unregistered(conn, key)
            )
    return str(system_id) if saved else None


def register_handlers(
    registry: HandlerRegistry,
    *,
    incarnation_credential: SecretStr,
    secret_registry: SecretRegistry,
    artifact_store: ObjectStore,
) -> None:
    """Bind the ``console_rotate`` job handler with its claim, redaction and object-store deps."""
    registry.register(
        JobKind.CONSOLE_ROTATE,
        lambda conn, job: console_rotate_handler(
            conn,
            job,
            credential=incarnation_credential,
            secret_registry=secret_registry,
            artifact_store=artifact_store,
        ),
    )
