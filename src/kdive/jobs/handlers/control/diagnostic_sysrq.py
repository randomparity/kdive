"""Worker handler for the `diagnostic_sysrq` job (ADR-0285, #925; ADR-0292, #952; ADR-0433, #1435).

Injects one allowlisted magic-SysRq keystroke into a ready guest and captures the console dump
the kernel prints as a redacted System-owned artifact. The provider call is one recorded change,
which holds the System and is never made again unless it is proved to have done nothing (#3989,
ADR 0902). The capture follows without a hold. It counts only if no other change of the System began
meanwhile, and only from the header that the kernel printed after this call, so that no output of an
earlier request is stored for this one.

The console source is provider-gated: a worker-local serial log for local-libvirt, which holds one
boot window (ADR-0576), and the strict S3-part read seam for remote-libvirt, whose parts are
assembled cumulatively (ADR-0429).
"""

from __future__ import annotations

import asyncio
import functools
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.artifacts.catalog.discard import discard_unregistered_objects
from kdive.artifacts.catalog.registration import register_artifact_row
from kdive.artifacts.storage import ArtifactWriteRequest, StoredArtifact
from kdive.db.repositories import ARTIFACTS, SYSTEMS
from kdive.domain.capacity.state import SystemState
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import System
from kdive.domain.operations.jobs import Job, JobKind
from kdive.domain.operations.sysrq import MAY_LACK_HANDLER, SYSRQ_HEADERS, SYSRQ_HELP, SysRqCommand
from kdive.jobs.context import context_from_job as job_context_from_job
from kdive.jobs.context import invocation_from_job
from kdive.jobs.failures import describe_failure, failure_category
from kdive.jobs.handlers.change_guard import require_recoverable
from kdive.jobs.handlers.recorded import complete_job, fail_job, save_end
from kdive.jobs.models import Finalized, HandlerRegistry
from kdive.jobs.payloads import SysRqPayload, load_payload
from kdive.jobs.provider_context import set_provider_kind
from kdive.providers.core.resolver import ProviderBinding, ProviderResolver
from kdive.providers.core.runtime import ChangeRecovery
from kdive.providers.ports.console import ConsoleReader
from kdive.providers.ports.lifecycle import Controller, is_domain_ownership_refusal
from kdive.security import audit
from kdive.security.secrets.redaction import Redactor
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.effects import (
    ClaimLost,
    Effect,
    EffectOperation,
    EffectResult,
    ReturnUnsaved,
    before_call,
    begin,
    last_change_of_request,
    locked_target,
    record_return,
    require_claim,
    require_free,
)
from kdive.services.runs.guest_kernel import guest_unknown
from kdive.services.systems.reclaim import guest_is_leaving
from kdive.store.objectstore import ObjectStore

# System-owned, redacted, console-class evidence — same owner prefix as console parts, so
# `artifacts.get` serves it and teardown reclaims it (systems.py `sysrq-diagnostic-*` clause).
_TENANT = "local"
_OWNER_KIND = "systems"
_RETENTION_CLASS = "console"

_ROW_OF_KEY: LiteralString = (
    "SELECT 1 FROM artifacts WHERE owner_kind = 'systems' AND owner_id = %s AND object_key = %s"
)
# Another command of the System whose output is still being read. A dead worker loses its lease.
_OTHER_CAPTURE: LiteralString = (
    "SELECT 1 FROM jobs j JOIN effects e ON e.job_id = j.id AND e.claim_number = j.claim_number "
    "WHERE e.system_id = %s AND j.id <> %s AND j.kind = 'diagnostic_sysrq' "
    "AND j.state = 'running' AND j.lease_expires_at > clock_timestamp()"
)
# A new SSH key leaves the console alone.
_LATER_CHANGE: LiteralString = (
    "SELECT 1 FROM effects WHERE system_id = %s AND begun_at > %s "
    "AND operation <> 'authorize_ssh_key' AND result IS DISTINCT FROM 'nothing'"
)

# Bounded, count-driven capture window (no wall-clock, so the poll is deterministic under test).
SEAM_OVERLAP = 4 * 1024
"""Bytes of pre-injection console included before redaction so a secret straddling the capture
start stays contiguous and cannot leak its tail (mirrors console_rotate's seam-overlap carry)."""
POLL_INTERVAL_SECONDS = 0.5
MAX_POLLS = 20
"""Covers the remote collector's idle seal, the pump backoff and the part upload (ADR-0806)."""
SETTLE_POLLS = 2
"""Consecutive no-growth reads (after the kernel answered) that end the poll as `stabilized`."""
WAIT_FOR_OTHER_S = 60.0
"""How long a command waits for the output of an earlier one, which takes about ten seconds."""

DISABLED_MARKER = b"This sysrq operation is disabled."
"""Substring the kernel prints (under the ``sysrq: `` prefix, `drivers/tty/sysrq.c`) when
``kernel.sysrq`` restricts the requested operation. Matched on the distinctive text because the
prefix is synthesized from ``KBUILD_MODNAME`` at build time (ADR-0292, #952)."""


@dataclass(frozen=True, slots=True)
class CaptureResult:
    """Captured console bytes and poll exit reason; the caller redacts before persistence.

    ``raw`` starts a little before the call, so ``earlier`` counts the headers in it from before.
    """

    raw: bytes
    exit_reason: str  # "stabilized" | "hit_bound" | "no_output" | "disabled"
    earlier: int = 0


def header_pattern(command: SysRqCommand) -> re.Pattern[bytes]:
    """Match the line with which the kernel begins the output of ``command``.

    Older kernels write ``SysRq : `` for ``sysrq: ``.
    """
    texts = re.escape(SYSRQ_HEADERS[command.trigger]) + rb"[\r\n]"
    if command.trigger in MAY_LACK_HANDLER:
        # Without the end of the line: a guest can write a long one, and each try would read it all.
        texts += b"|" + re.escape(SYSRQ_HELP.removeprefix(b"sysrq: "))
    return re.compile(rb"sysrq ?: (?:" + texts + b")", re.IGNORECASE)


async def capture_console_delta(
    read_console: Callable[[], Awaitable[bytes]],
    mark: int,
    header: re.Pattern[bytes],
    sleep: Callable[[float], Awaitable[None]],
    *,
    seam_overlap: int,
    poll_interval: float,
    max_polls: int,
    settle_polls: int,
) -> CaptureResult:
    """Capture what the console gained after ``mark`` with a bounded, count-driven settle poll.

    ``mark`` is the length of the console just before the call. Polls up to ``max_polls`` times,
    ending early once the kernel has answered and the log has not grown for ``settle_polls``
    consecutive reads. Returns the console bytes from ``mark - seam_overlap`` to the end (the
    overlap keeps a boundary-straddling secret intact for redaction), plus an exit reason:
    ``stabilized`` (settled), ``hit_bound`` (still growing at ``max_polls`` — a possible
    truncation), ``no_output`` (no ``header`` past ``mark``: other console text is not the output of
    this command), or ``disabled`` (the guest rejected the SysRq: the growth carries the kernel's
    ``kernel.sysrq``-disabled marker; ADR-0292, #952). Only the growth past ``mark`` decides, so
    text already in the retained boot log neither fails nor answers the command.
    """
    last_len = mark
    stable = 0
    body = b""
    answered = disabled = False
    exit_reason = "hit_bound"
    for _ in range(max_polls):
        await sleep(poll_interval)
        body = await read_console()
        disabled = DISABLED_MARKER in body[mark:]
        answered = header.search(body, mark) is not None
        if len(body) > last_len:
            last_len = len(body)
            stable = 0
        elif answered or disabled:
            stable += 1
            if stable >= settle_polls:
                exit_reason = "stabilized"
                break

    if disabled:
        return CaptureResult(raw=b"", exit_reason="disabled")
    if not answered:
        return CaptureResult(raw=b"", exit_reason="no_output")
    raw = body[max(0, mark - seam_overlap) :]
    before = min(mark, seam_overlap)
    earlier = sum(match.start() < before for match in header.finditer(raw))
    return CaptureResult(raw, exit_reason, earlier)


def redacted_output(
    result: CaptureResult, header: re.Pattern[bytes], redactor: Redactor
) -> bytes | None:
    """Redact the capture as a whole, then drop what was printed before the own header.

    Return ``None`` if the place of the own header is not certain: the guest answered this command
    more than once, so an answer may belong to an earlier request, or redaction removed a header.
    """
    redacted = redactor.redact_text(result.raw.decode("utf-8", "replace")).encode("utf-8")
    headers = list(header.finditer(redacted))
    count = sum(1 for _ in header.finditer(result.raw))
    if count != result.earlier + 1 or len(headers) != count:
        return None
    return redacted[redacted.rfind(b"\n", 0, headers[-1].start()) + 1 :]


def _console_reader(
    conn: AsyncConnection, system_id: UUID, reader: ConsoleReader | None
) -> Callable[[], Awaitable[bytes]]:
    """Read the provider console, rejecting an absent reader or an un-pumped source.

    Remote-libvirt's console lives in reconciler-pumped S3 parts the worker cannot reach as a file
    (ADR-0429). A SysRq capture is one-shot — the whole output is the dump it just triggered — so
    an un-pumped console read is fatal here (unlike the retrying crash-watch): a ``pumped=False``
    window means the console source is unreachable, and returning its empty bytes would masquerade
    as "the kernel printed nothing". It raises so the handler fails with a ``configuration_error``.
    """
    if reader is None:
        raise CategorizedError(
            "provider has no console reader; configure a console collaborator",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"reason": "console_reader_unavailable"},
        )

    async def _read() -> bytes:
        window = await reader.read_window(conn, system_id)
        if not window.pumped:
            raise CategorizedError(
                "the System's console is not being pumped; cannot capture the SysRq dump",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"reason": "console_not_pumped", "system_id": str(system_id)},
            )
        return window.data

    return _read


def _changed_state_error(system_id: UUID) -> CategorizedError:
    return CategorizedError(
        "system left the ready local-libvirt state during SysRq capture",
        category=ErrorCategory.CONFIGURATION_ERROR,
        details={"reason": "system_changed_state", "system_id": str(system_id)},
    )


def _put_artifact(store: ObjectStore, system_id: UUID, name: str, data: bytes) -> StoredArtifact:
    return store.put_artifact(
        ArtifactWriteRequest(
            tenant=_TENANT,
            owner_kind=_OWNER_KIND,
            owner_id=str(system_id),
            name=name,
            data=data,
            sensitivity=Sensitivity.REDACTED,
            retention_class=_RETENTION_CLASS,
        )
    )


async def _key_unregistered(conn: AsyncConnection, system_id: UUID, object_key: str) -> bool:
    """Whether no committed row claims ``object_key`` — the discard's row fence, run unlocked."""
    async with conn.transaction():
        cursor = await conn.execute(_ROW_OF_KEY, (system_id, object_key))
        return await cursor.fetchone() is None


async def _require_undisturbed(conn: AsyncConnection, change: Effect) -> System:
    """Return the System if it is READY and nothing has changed it since ``change``."""
    async with conn.transaction():
        system = await SYSTEMS.get(conn, change.system_id)
        cursor = await conn.execute(_LATER_CHANGE, (change.system_id, change.begun_at))
        disturbed = await cursor.fetchone() is not None
    if system is None or system.state is not SystemState.READY or disturbed:
        raise _changed_state_error(change.system_id)
    return system


async def _store_capture(
    conn: AsyncConnection,
    store: ObjectStore,
    job: Job,
    change: Effect,
    command: SysRqCommand,
    redacted: bytes,
    *,
    credential: SecretStr,
) -> Finalized:
    """Store the capture, then save its row, the audit entry and the end of the job together.

    The PUT runs without a lock (ADR-0519), so the System and the claim are checked after it. If
    either was lost, no row names the object, and reclaim follows the rows, so it is deleted here.
    """
    name = f"sysrq-diagnostic-{job.id}"
    system_id = change.system_id
    stored = await asyncio.to_thread(_put_artifact, store, system_id, name, redacted)
    try:
        async with locked_target(conn, system_id, None):
            await require_claim(conn, job, credential=credential)
            system = await _require_undisturbed(conn, change)
            artifact = register_artifact_row(
                stored, owner_kind=_OWNER_KIND, owner_id=system_id, run_id=None
            )
            claimed, _inserted = await ARTIFACTS.claim(conn, artifact)
            await audit.record(
                conn,
                job_context_from_job(job, system.project),
                audit.AuditEvent(
                    tool="control.diagnostic_sysrq",
                    object_kind="systems",
                    object_id=system_id,
                    transition=f"sysrq:{command.value}",
                    args={"system_id": str(system_id), "command": command.value},
                    project=system.project,
                ),
            )
            return Finalized(await complete_job(conn, job, str(claimed.id), credential=credential))
    except Exception:
        await discard_unregistered_objects(
            store,
            [stored],
            still_unregistered=lambda key: _key_unregistered(conn, system_id, key),
        )
        raise


async def _begin(
    conn: AsyncConnection,
    job: Job,
    system: System,
    binding: ProviderBinding,
    recovery: ChangeRecovery,
    *,
    credential: SecretStr,
) -> Effect | None:
    """Record the change, or return ``None`` while another command's output is being read.

    Raises:
        SystemHeld: Another change is open. The job runs again later.
        CategorizedError: The System is not READY, a teardown waits, the state of the guest is
            unknown, or an earlier attempt may have reached the guest.
    """
    async with before_call(conn, job, system.id):
        await require_free(conn, system.id)
        if await last_change_of_request(conn, job.id, skip_nothing=True) is not None:
            raise _not_repeated(
                CategorizedError(
                    "an earlier attempt sent the command, but its output was not saved",
                    category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                )
            )
        current = await SYSTEMS.get(conn, system.id)
        if current is None or current.state is not SystemState.READY:
            raise _changed_state_error(system.id)
        if await guest_is_leaving(conn, current):
            raise CategorizedError(
                "this System is about to be torn down, so the command was not sent",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"reason": "system_not_ready"},
                terminal=True,
            )
        refusal = await guest_unknown(conn, system.id)
        if refusal is not None:
            raise refusal.error()
        cursor = await conn.execute(_OTHER_CAPTURE, (system.id, job.id))
        if await cursor.fetchone() is not None:
            return None
        return await begin(
            conn,
            job,
            system.id,
            binding.runtime.system_handle(system.id, current.domain_name),
            EffectOperation.DIAGNOSTIC_SYSRQ,
            local_endpoint=recovery.local_endpoint,
            credential=credential,
        )


async def _begin_in_turn(
    conn: AsyncConnection,
    job: Job,
    system: System,
    binding: ProviderBinding,
    recovery: ChangeRecovery,
    *,
    credential: SecretStr,
) -> Effect:
    """Begin as :func:`_begin` does, after the output of an earlier command was read."""
    deadline = time.monotonic() + WAIT_FOR_OTHER_S
    while True:
        change = await _begin(conn, job, system, binding, recovery, credential=credential)
        if change is not None:
            return change
        if time.monotonic() >= deadline:
            raise CategorizedError(
                "the output of an earlier SysRq command is still being read, so this one was not "
                "sent; call control.diagnostic_sysrq again when that job has ended",
                category=ErrorCategory.CONFLICT,
                details={"reason": "sysrq_in_progress"},
                terminal=True,
            )
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


def _not_repeated(exc: Exception) -> CategorizedError:
    """Return ``exc`` as a failure that ends the job, because the guest may have the command."""
    details = exc.details if isinstance(exc, CategorizedError) else {}
    return CategorizedError(
        f"{exc}; the command is not repeated automatically, because the guest may have run it; "
        "call control.diagnostic_sysrq again if it is needed",
        category=failure_category(exc),
        details={**details, "reason": "sysrq_not_repeated"},
        terminal=True,
    )


def _refuse_without_output(exit_reason: str) -> None:
    if exit_reason == "no_output":
        raise CategorizedError(
            "no console output after SysRq injection",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={
                "reason": "no_console_output",
                "remediation": (
                    "build the guest kernel with CONFIG_MAGIC_SYSRQ=y (see "
                    "resource://kdive/contracts/external-build) and the SysRq input path of "
                    "its architecture (a PS/2 keyboard driver, i8042/atkbd, on x86_64; hvc0 "
                    "as a kernel console on local-libvirt ppc64le), and enable kernel.sysrq in "
                    "the guest for this command"
                ),
            },
        )
    if exit_reason == "disabled":
        raise CategorizedError(
            "the guest rejected the SysRq (kernel.sysrq restricts this operation)",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={
                "reason": "sysrq_disabled",
                "remediation": (
                    "permit this SysRq in the guest's kernel.sysrq bitmask "
                    "(e.g. sysctl kernel.sysrq=1 or set the bit for this command)"
                ),
            },
        )


async def diagnostic_sysrq_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
    secret_registry: SecretRegistry,
    artifact_store: ObjectStore,
    incarnation_credential: SecretStr,
) -> Finalized:
    """Inject one allowlisted SysRq and store the redacted console dump under its artifact id.

    Outcomes are observable via the worker's per-kind job telemetry: a captured dump completes
    the job (result_ref = artifact id); ``no_console_output``, ``sysrq_disabled``, and
    ``control_failure`` fail it, so a rising failure rate for ``kind=diagnostic_sysrq`` surfaces a
    silently-broken mechanism (guest lacks the SysRq input path of its architecture — a PS/2
    keyboard driver on x86_64, hvc0 as a kernel console on local-libvirt ppc64le, ADR-0880 — or
    ``kernel.sysrq`` restricts the requested operation, ADR-0292).
    """
    credential = incarnation_credential
    payload = load_payload(job, SysRqPayload)
    system_id = UUID(payload.system_id)
    system = await SYSTEMS.get(conn, system_id)
    if system is None:
        raise _changed_state_error(system_id)
    await require_free(conn, system_id)
    binding = await resolver.binding_for_system(
        conn, system_id, invocation=invocation_from_job(job)
    )
    set_provider_kind(binding.kind.value)
    if not binding.runtime.support.supports_diagnostic_sysrq:
        raise CategorizedError(
            "provider does not support diagnostic SysRq injection",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={
                "reason": "diagnostic_sysrq_unsupported",
                "provider_kind": binding.kind.value,
            },
        )
    recovery = await require_recoverable(conn, binding, job.kind, credential=credential)
    console = binding.runtime.console
    factory = None if console is None else console.reader_factory
    read_console = _console_reader(conn, system_id, None if factory is None else factory())
    await read_console()  # refuse an unreadable console before the System is held
    change = await _begin_in_turn(conn, job, system, binding, recovery, credential=credential)
    try:
        # Read while the System is held, so that nothing of an earlier change comes after the mark.
        mark = len(await read_console())
    except Exception as exc:
        raise ReturnUnsaved(change, EffectResult.NOTHING) from exc
    failure = await _call(
        conn, change, binding.runtime.controller, payload.command, recovery, credential=credential
    )
    if failure is not None:
        described = describe_failure(job, failure, secret_registry)
        fail = functools.partial(fail_job, conn, job, described, credential=credential)
        return await save_end(
            conn, job, change, EffectResult.PARTIAL, fail, credential=credential, failure=failure
        )
    try:
        await require_claim(conn, job, credential=credential)
        output = await _read_output(
            conn, change, payload.command, mark, read_console, secret_registry
        )
        return await _store_capture(
            conn, artifact_store, job, change, payload.command, output, credential=credential
        )
    except ClaimLost:  # the worker would log that no change was started
        return Finalized(None)


async def _call(
    conn: AsyncConnection,
    change: Effect,
    controller: Controller,
    command: SysRqCommand,
    recovery: ChangeRecovery,
    *,
    credential: SecretStr,
) -> CategorizedError | None:
    """Send the command and close its change; if the call failed, return why and leave it open."""
    try:
        await asyncio.to_thread(controller.diagnostic_sysrq, change.domain_name, command.trigger)
    except Exception as exc:
        if recovery.reply_lost(exc):
            raise ReturnUnsaved(change, None) from exc
        return exc if is_domain_ownership_refusal(exc) else _not_repeated(exc)
    try:
        await record_return(conn, change, EffectResult.COMPLETED, credential=credential)
    except Exception as exc:
        raise ReturnUnsaved(change, EffectResult.COMPLETED) from exc
    return None


async def _read_output(
    conn: AsyncConnection,
    change: Effect,
    command: SysRqCommand,
    mark: int,
    read_console: Callable[[], Awaitable[bytes]],
    secret_registry: SecretRegistry,
) -> bytes:
    """Return what the kernel printed for ``command`` after ``mark``, redacted.

    Raises:
        CategorizedError: Another change of the System began meanwhile, the guest refused the
            command, it printed no header for it, or its output cannot be told from other output.
    """
    header = header_pattern(command)
    result = await capture_console_delta(
        read_console,
        mark,
        header,
        asyncio.sleep,
        seam_overlap=SEAM_OVERLAP,
        poll_interval=POLL_INTERVAL_SECONDS,
        max_polls=MAX_POLLS,
        settle_polls=SETTLE_POLLS,
    )
    await _require_undisturbed(conn, change)
    _refuse_without_output(result.exit_reason)
    output = redacted_output(result, header, Redactor(registry=secret_registry))
    if output is None:
        raise _not_repeated(
            CategorizedError(
                "the start of the output is not certain: the console names this command more than "
                "once, or the line was redacted",
                category=ErrorCategory.CONFLICT,
            )
        )
    return output


def register_handlers(
    registry: HandlerRegistry,
    *,
    resolver: ProviderResolver,
    secret_registry: SecretRegistry,
    artifact_store: ObjectStore,
    incarnation_credential: SecretStr,
) -> None:
    """Bind the ``diagnostic_sysrq`` job handler with its provider, redaction, and store deps."""
    registry.register(
        JobKind.DIAGNOSTIC_SYSRQ,
        lambda conn, job: diagnostic_sysrq_handler(
            conn,
            job,
            resolver=resolver,
            secret_registry=secret_registry,
            artifact_store=artifact_store,
            incarnation_credential=incarnation_credential,
        ),
    )
