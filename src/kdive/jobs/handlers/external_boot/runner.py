"""External-boot admission and ordinary or derived execution (ADR-0832)."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Final, Literal, cast
from uuid import NAMESPACE_URL, uuid5

from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.db.external_boot_activations import ExternalBootActivationRepository
from kdive.db.external_boot_authority_journal import commit_external_boot_preparation_result
from kdive.db.remote_module_attempt_obligations import (
    RemoteModuleAttemptObligationRepository,
)
from kdive.domain.capacity.state import ExternalBootActivationState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.external_boot_activation import ExternalBootActivation
from kdive.domain.external_boot_timing import LocalExternalBootTimingV1, timing_deadline
from kdive.domain.external_boot_values import (
    ExternalBootPlan,
    OpaqueProviderRef,
)
from kdive.domain.operations.jobs import Job
from kdive.jobs.context import invocation_from_job
from kdive.jobs.external_boot_models import (
    ExternalBootAuthorityFailure,
    ExternalBootAuthorityFailureV1,
    ExternalBootAuthorityMarkerV1,
    ExternalBootAuthorityResultV1,
)
from kdive.jobs.handlers.external_boot.authority import AllocatedAuthority, allocate_authority
from kdive.jobs.handlers.external_boot.ports import (
    ExternalBootAuthorityExecutor,
    ExternalBootAuthorityTeardownExecutor,
    ExternalBootHandlerPorts,
)
from kdive.jobs.payloads import RecoveryRequestV1
from kdive.providers.core.availability import Feature
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderBinding
from kdive.providers.external_boot_authority.protocol import (
    AuthorityAcknowledgementV1,
    AuthorityPreparationMutationRequestV1,
    AuthorityTakeoverRequestV1,
)
from kdive.providers.ports.external_boot import (
    ExternalBootPorts,
)
from kdive.providers.ports.module_operation import ModuleAuthority
from kdive.security.secrets.redaction import Redactor
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.external_boot.routing import authority_reservation_geometry

__all__ = [
    "COMMITTABLE_ERROR_CATEGORIES",
    "OperationContext",
    "authority_ref",
    "run_derived_operation",
    "run_operation",
    "starts_fresh_readiness_budget",
]


class _CommandLineMismatch(Exception):
    """Private raw-byte carrier consumed only by ``_bound_failure``."""

    def __init__(self, expected: bytes, observed: bytes, first_differing_byte: int) -> None:
        super().__init__("external boot command line mismatch")
        self.expected = expected
        self.observed = observed
        self.first_differing_byte = first_differing_byte


_ACTIVATIONS = ExternalBootActivationRepository()
_MODULE_ATTEMPTS = RemoteModuleAttemptObligationRepository()
_LOGGER = logging.getLogger(__name__)


# The phase a raise is attributed to. `_FailureContext.phase` admits a closed Literal and the
# commit re-checks it, so a name invented here is refused at SQL rather than stored.
#
# Only these two are reachable, and the reason is worth stating: a failure is committable only once
# an acknowledgement exists, because commit_external_boot_authority_result refuses unless
# `v_ack.authority_id IS NOT NULL` and `v_ack.journal_sequence`/`journal_digest` equal the values
# the result carries (0122_external_boot_authority.sql:904, :937-940) — and that precondition block
# runs for every operation, `fail` included. So a raise from steps 1-3 (no authority yet) and a
# raise from step 4 (no acknowledgement yet) cannot be committed as failures at all; they propagate
# as themselves and the job wedges per the specification's §8, which is #2203's to reap. Emitting a
# bound failure for them would mean inventing a journal sequence and digest, producing a result that
# looks committable, is refused as `superseded`, and writes no `jobs` row either way.
_PROVIDER_CALL = "provider-call"
_COMMIT = "commit"


COMMITTABLE_ERROR_CATEGORIES: Final[frozenset[ErrorCategory]] = frozenset(
    {
        ErrorCategory.CONFIGURATION_ERROR,
        ErrorCategory.MISSING_DEPENDENCY,
        ErrorCategory.BUILD_FAILURE,
        ErrorCategory.BOOT_TIMEOUT,
        ErrorCategory.READINESS_FAILURE,
        ErrorCategory.DEBUG_ATTACH_FAILURE,
        ErrorCategory.INFRASTRUCTURE_FAILURE,
        ErrorCategory.STALE_HANDLE,
        ErrorCategory.TRANSPORT_CONFLICT,
        ErrorCategory.NOT_IMPLEMENTED,
        ErrorCategory.ALLOCATION_DENIED,
        ErrorCategory.LEASE_EXPIRED,
        ErrorCategory.PROVISIONING_FAILURE,
        ErrorCategory.INSTALL_FAILURE,
        ErrorCategory.TRANSPORT_FAILURE,
        ErrorCategory.CONTROL_FAILURE,
        ErrorCategory.AUTHORIZATION_DENIED,
    }
)
"""The 17 categories ``commit_external_boot_authority_result`` accepts on a ``fail`` result.

Mirrors the ``NOT IN`` list at ``0122_external_boot_authority.sql:1628-1634``. Duplicating a SQL
constant in Python is normally drift surface worth avoiding — the scope audit cut a block of
mirrored state checks for exactly that reason — and it is warranted here for one reason the state
checks did not have: **nothing else performs this check before the value reaches SQL.** A category
outside the set raises SQLSTATE ``22023`` from inside the commit, and that call sits *outside*
``_finalize_handler``'s ``try/except``, so it escapes to ``_claim_loop`` and surfaces as
``run_once failed on lane %s`` with no job id at all. The drift risk is real but gated:
``test_runner.py`` parses the migration and asserts this set equals the SQL's.

``ErrorCategory`` has 25 members, so eight are **not** committable: ``conflict``, ``not_found``,
``capacity_exhausted``, ``queue_timeout``, ``quota_exceeded``, ``restore_incomplete``,
``reprovision_incomplete`` and ``symbol_not_found``. That is not hypothetical for long —
``providers/remote_libvirt/lifecycle/external_boot.py`` already raises ``CONFLICT`` and
``NOT_FOUND``, and it is the module #2199/#2200 compose.
"""

_UNCOMMITTABLE_SUBSTITUTE: Final = ErrorCategory.INFRASTRUCTURE_FAILURE
"""What an uncommittable category becomes: honest about the failure, and actually committable."""


@dataclass(frozen=True, slots=True)
class OperationContext:
    """Everything an operation handler needs after admission succeeded."""

    job: Job
    marker: ExternalBootAuthorityMarkerV1
    activation: ExternalBootActivation
    binding: ProviderBinding
    port: ExternalBootPorts | None
    authority: AllocatedAuthority
    acknowledgement: AuthorityAcknowledgementV1
    secret_registry: SecretRegistry
    authority_executor: ExternalBootAuthorityExecutor | None
    connection: AsyncConnection
    incarnation_credential: SecretStr
    local_timing: LocalExternalBootTimingV1 | None = None
    prerequisites: Mapping[str, Any] = field(default_factory=dict)
    """Whatever ``require_preconditions`` read, so ``build_result`` need not read it again.

    ``build_result`` is synchronous and holds no connection, and the rows an operation's evidence
    must copy verbatim — the ready reservation for ``release``, the recorded release for
    ``cleanup``/``teardown`` — are exactly the rows its precondition already had to read. Carrying
    them forward is one query rather than two, and removes the window in which the second read
    could see a different row than the check approved.
    """
    teardown_executor: ExternalBootAuthorityTeardownExecutor | None = None
    """The per-call teardown executor: the factory client when one is configured.

    Read from here, never from the ports ``build_operations`` captured, which production assembly
    builds with only a client factory.
    """

    module_authority: ModuleAuthority | None = None
    """The per-invocation client retains module binding checks and its absolute deadline."""


def _refuse(message: str) -> CategorizedError:
    """Every admission refusal is the same shape: terminal, configuration_error."""
    return CategorizedError(message, category=ErrorCategory.CONFIGURATION_ERROR, terminal=True)


def authority_ref(context: OperationContext) -> OpaqueProviderRef:
    """The opaque handle a port call carries, naming the exact allocated generation."""
    return OpaqueProviderRef(
        ref=f"authority/{context.authority.authority_id}/{context.authority.generation}"
    )


def _phase_binding(context: OperationContext, operation: str) -> tuple[str, str]:
    worker_id = context.job.worker_id
    if worker_id is None:
        raise _refuse("claimed external-boot job has no worker identity")
    root = {
        "authority_id": str(context.authority.authority_id),
        "generation": context.authority.generation,
        "system_id": str(context.marker.system_id),
        "activation_id": str(context.marker.activation_id),
        "run_id": str(context.marker.run_id),
        "plan_identity": context.marker.plan_identity,
        "purpose": context.marker.purpose,
        "provider_kind": context.marker.provider_kind,
        "authority_instance": context.marker.authority_instance,
        "worker_incarnation": worker_id,
        "root_operation": context.marker.operation,
        "root_operation_identity": context.marker.operation_identity,
        "root_operation_digest": context.authority.operation_digest,
        "operation": operation,
    }
    canonical = json.dumps(root, sort_keys=True, separators=(",", ":")).encode()
    identity = hashlib.sha256(
        b"kdive-external-boot-preparation-identity-v1\0" + canonical
    ).hexdigest()
    digest = hashlib.sha256(b"kdive-external-boot-preparation-digest-v1\0" + canonical).hexdigest()
    return "sha256:" + identity, "sha256:" + digest


def _readiness_expired(activation: ExternalBootActivation, now: datetime) -> bool:
    deadline = activation.activation_readiness_deadline
    return (
        activation.state is ExternalBootActivationState.ACTIVATING
        and deadline is not None
        and now >= deadline
    )


def _prepares(activation: ExternalBootActivation, marker: ExternalBootAuthorityMarkerV1) -> bool:
    """A PREPARING activation is debited and prepared first, except by System teardown (#2961).

    Teardown ends the activation, so preparing it would debit capacity and create provider state
    only to destroy them. The teardown receipt ends the reservation in whatever state it holds.
    """
    return (
        activation.state is ExternalBootActivationState.PREPARING and marker.purpose != "teardown"
    )


async def _materialize_preparing(
    conn: AsyncConnection, context: OperationContext, ports: ExternalBootHandlerPorts
) -> ExternalBootActivation:
    if not _prepares(context.activation, context.marker):
        return context.activation
    executor = ports.preparation_executor
    if executor is None:
        raise _refuse("no external-boot authority preparation executor is configured")
    raw_plan = context.job.payload.get("external_boot_plan_v1")
    plan = ExternalBootPlan.model_validate(raw_plan)

    def phase_request(
        operation: Literal["materialize", "prepare"],
    ) -> AuthorityPreparationMutationRequestV1:
        operation_identity, operation_digest = _phase_binding(context, operation)
        return AuthorityPreparationMutationRequestV1(
            authority_id=context.authority.authority_id,
            generation=context.authority.generation,
            system_id=context.marker.system_id,
            activation_id=context.marker.activation_id,
            run_id=context.marker.run_id,
            plan_identity=context.marker.plan_identity,
            purpose="activate",
            operation=operation,
            provider_kind=context.marker.provider_kind,
            authority_instance=context.marker.authority_instance,
            operation_identity=operation_identity,
            operation_digest=operation_digest,
            attempt_id=uuid5(NAMESPACE_URL, f"{context.marker.operation_identity}/{operation}"),
            expected_source_identity=context.marker.plan_identity,
            intended_target_identity=context.marker.plan_identity,
            recovery_objects=(),
            plan=plan,
        )

    async def execute_phase(request: AuthorityPreparationMutationRequestV1) -> None:
        response = await executor.execute_preparation(request)
        status = await commit_external_boot_preparation_result(
            conn,
            credential=ports.incarnation_credential,
            job_id=context.job.id,
            job_attempt=context.job.attempt,
            request=request,
            response=response,
        )
        if status != "applied":
            raise CategorizedError(
                f"external boot {request.operation.value} commit was {status}",
                category=ErrorCategory.STALE_HANDLE,
                terminal=False,
            )

    materialize = phase_request("materialize")
    prepare = phase_request("prepare")
    await execute_phase(materialize)
    authority = context.binding.runtime.authority
    if authority is not None and authority.modules is not None:
        from kdive.services.remote_module_authority_preparation import (
            RemoteModulePreparationInputs,
            prepare_remote_module_on_authority_host,
        )

        if ports.module_authority is None or ports.pool is None:
            raise _refuse("remote module authority preparation is not configured")
        await prepare_remote_module_on_authority_host(
            pool=ports.pool,
            repository=_MODULE_ATTEMPTS,
            sender=ports.module_authority,
            inputs=RemoteModulePreparationInputs(authority=prepare),
            job_id=context.job.id,
            job_attempt=context.job.attempt,
            incarnation_credential=context.incarnation_credential,
            deadline=asyncio.get_running_loop().time() + 300.0,
        )
    await execute_phase(prepare)
    refreshed = await _ACTIVATIONS.get(conn, context.marker.activation_id)
    if refreshed is None or refreshed.state is not ExternalBootActivationState.PREPARED:
        raise CategorizedError(
            "external boot preparation commit did not publish prepared state",
            category=ErrorCategory.STALE_HANDLE,
            terminal=False,
        )
    return refreshed


async def _debit_preparing(
    conn: AsyncConnection, context: OperationContext, ports: ExternalBootHandlerPorts
) -> ExternalBootActivation:
    if not _prepares(context.activation, context.marker):
        return context.activation
    geometry = (
        ports.reservation_geometry(context.binding)
        if ports.reservation_geometry is not None
        else authority_reservation_geometry(context.binding)
    )
    reservation = await _ACTIVATIONS.get_reservation(conn, context.activation.id)
    if (
        reservation is None
        or reservation.store_identity != geometry.store_identity
        or reservation.reserved_bytes != geometry.reserve_bytes
    ):
        raise _refuse("pending reservation does not match configured recovery geometry")
    async with conn.transaction():
        status = await _ACTIVATIONS.mark_reservation_ready_for_job(
            conn,
            credential_hash=hashlib.sha256(
                ports.incarnation_credential.get_secret_value().encode()
            ).digest(),
            job_id=context.job.id,
            job_attempt=context.job.attempt,
            activation_id=context.activation.id,
            system_id=context.activation.system_id,
            operation_owner_id=context.activation.operation_owner_id,
            authority_generation=context.activation.authority_generation,
            store_identity=geometry.store_identity,
            reserve_bytes=geometry.reserve_bytes,
            recovery_max_bytes=geometry.max_bytes,
        )
    if status.value == "capacity_exhausted":
        raise CategorizedError(
            "external-boot recovery capacity is exhausted",
            category=ErrorCategory.CAPACITY_EXHAUSTED,
            terminal=False,
        )
    if status.value != "applied":
        raise CategorizedError(
            "external-boot reservation debit was superseded",
            category=ErrorCategory.STALE_HANDLE,
            terminal=False,
        )
    refreshed = await _ACTIVATIONS.get(conn, context.activation.id)
    if refreshed is None:
        raise _refuse("activation disappeared after reservation debit")
    return refreshed


async def _resolve_port(
    conn: AsyncConnection,
    marker: ExternalBootAuthorityMarkerV1,
    ports: ExternalBootHandlerPorts,
    *,
    invocation: ProviderInvocation,
) -> tuple[ProviderBinding, ExternalBootPorts | None]:
    """Step 1. Refuse a marker whose provider_kind disagrees with the System's bound runtime."""
    binding = await ports.resolver.binding_for_system(conn, marker.system_id, invocation=invocation)
    if binding.kind.value != marker.provider_kind:
        raise _refuse(
            f"marker provider_kind {marker.provider_kind!r} does not match the "
            f"{binding.kind.value!r} runtime bound for system {marker.system_id}"
        )
    if binding.runtime.external_boot is None and ports.authority_client_factory is None:
        raise _refuse(
            f"the {binding.kind.value!r} runtime bound for system {marker.system_id} "
            "has no external_boot port"
        )
    return binding, binding.runtime.external_boot


def starts_fresh_readiness_budget(job: Job, activation: ExternalBootActivation) -> bool:
    """Whether a recovery operation is re-entering one that an earlier job attempt began.

    A request's readiness deadline is stamped once at admission, five minutes ahead, and a later
    job attempt only starts after the lease (also five minutes) has lapsed. Measuring a re-entry
    against that deadline always yields an expired budget, so it gets its own (ADR-0684
    amendment, #3395).
    """
    return job.attempt > 1 or activation.state is ExternalBootActivationState.RECOVERING


async def _read_activation(
    conn: AsyncConnection,
    marker: ExternalBootAuthorityMarkerV1,
    *,
    require_activation_state: frozenset[ExternalBootActivationState],
    require_activation_evidence: frozenset[str],
) -> ExternalBootActivation:
    """Steps 2, 2a and 2b. ``SELECT``-only, which is all the worker's grant permits."""
    activation = await _ACTIVATIONS.get(conn, marker.activation_id)
    if activation is None:
        raise _refuse(f"activation {marker.activation_id} does not exist")
    if (
        activation.run_id != marker.run_id
        or activation.system_id != marker.system_id
        or activation.plan_identity != marker.plan_identity
    ):
        raise _refuse(
            f"activation {marker.activation_id} does not match the marker's run, system, or plan"
        )
    if activation.state not in require_activation_state:
        raise _refuse(
            f"activation {marker.activation_id} is {activation.state.value!r}, which "
            f"{marker.operation!r} does not admit"
        )
    # PREPARING is the one deliberate exception: ADR-0608 puts materialize and prepare under the
    # activate job's authority, so their receipts cannot exist until after allocation.  The same
    # columns are checked again below after `_materialize_preparing` refreshes the row to PREPARED.
    if activation.state is ExternalBootActivationState.PREPARING:
        return activation
    _require_evidence(activation, marker, require_activation_evidence)
    return activation


def _require_evidence(
    activation: ExternalBootActivation,
    marker: ExternalBootAuthorityMarkerV1,
    columns: frozenset[str],
) -> None:
    """Require every evidence column an operation consumes to be present."""
    # A positive check on the column the operation will read, never an inference from the state.
    # external_boot_activation_state_evidence admits `abandoned` on terminal_evidence alone, and
    # admits the recovery states with a NULL recovery_point whenever pre_recovery_evidence is
    # present — so state does not imply the evidence is there. A missing recovery point and a
    # completed operation are different propositions and only the column distinguishes them.
    for column in sorted(columns):
        if getattr(activation, column) is None:
            raise _refuse(
                f"activation {marker.activation_id} has no {column}, which {marker.operation!r} "
                "reads"
            )


async def _acknowledge(
    ports: ExternalBootHandlerPorts,
    marker: ExternalBootAuthorityMarkerV1,
    authority: AllocatedAuthority,
) -> AuthorityAcknowledgementV1:
    """Step 4. Fails closed when unwired, **before** the provider is touched."""
    if ports.acknowledger is None:
        raise _refuse(
            "no external-boot authority acknowledger is configured; the commit would be "
            "superseded and the provider must not be mutated first"
        )
    request = AuthorityTakeoverRequestV1(
        schema="external-boot-authority-v1",
        authority_id=authority.authority_id,
        generation=authority.generation,
        system_id=marker.system_id,
        activation_id=marker.activation_id,
        run_id=marker.run_id,
        plan_identity=marker.plan_identity,
        purpose=marker.purpose,
        operation=marker.operation,
        provider_kind=marker.provider_kind,
        authority_instance=marker.authority_instance,
        operation_identity=marker.operation_identity,
        operation_digest=authority.operation_digest,
    )
    return await ports.acknowledger.acknowledge(request)


def _bound_failure(
    context: OperationContext,
    exc: Exception,
    *,
    phase: str,
    recovery_readiness_deadline: datetime | None = None,
) -> ExternalBootAuthorityFailure:
    """Wrap a raise as a failure bound to the same allocation and acknowledgement.

    Takes the whole context rather than the marker and allocation, because the journal facts are
    the **acknowledgement's** and the commit compares them to the stored row. Nothing here invents
    a journal sequence or digest; a failure with no acknowledgement to draw them from is not
    representable, which is the point.

    ``from None``, never ``from exc``. ``_FailureContext`` admits one field — a closed-``Literal``
    ``phase`` — so the original message never reaches the authority audit by value, and the commit
    re-checks that. Chaining would re-attach the provider's own exception, which for a real adapter
    can carry a host filesystem path in ``OSError.filename``/``.strerror``, to a traceback a worker
    log and from there a CI log can render. ``from None`` is the difference between a bound that
    holds and one that looks like it holds.
    """
    marker, authority = context.marker, context.authority
    mismatch = exc if isinstance(exc, _CommandLineMismatch) else None
    raised = (
        ErrorCategory.READINESS_FAILURE
        if mismatch is not None
        else exc.category
        if isinstance(exc, CategorizedError)
        else ErrorCategory.INFRASTRUCTURE_FAILURE
    )
    category = raised if raised in COMMITTABLE_ERROR_CATEGORIES else _UNCOMMITTABLE_SUBSTITUTE
    terminal = (
        True
        if mismatch is not None
        else exc.terminal
        if isinstance(exc, CategorizedError)
        else False
    )
    try:
        message = str(exc)
    except Exception:  # noqa: BLE001 — diagnostic rendering must not replace the bound failure
        message = "<message unavailable>"
    reason = Redactor(registry=context.secret_registry).redact_text(message)[:8192]
    _LOGGER.warning(
        "external-boot authority failure job_id=%s activation_id=%s "
        "phase=%s exception=%s reason=%s",
        context.job.id,
        marker.activation_id,
        phase,
        type(exc).__name__,
        reason,
    )
    failure_context: dict[str, object] = {"phase": phase}
    if (
        category is ErrorCategory.INFRASTRUCTURE_FAILURE
        and isinstance(exc, CategorizedError)
        and exc.details.get("authority_reason") == "provider-conflict"
    ):
        failure_context["authority_reason"] = "provider-conflict"
    if (
        category is ErrorCategory.INSTALL_FAILURE
        and isinstance(exc, CategorizedError)
        and (sizes := exc.details.get("install_refusal")) is not None
    ):
        failure_context["install_refusal"] = sizes
    if mismatch is not None:
        redactor = Redactor(registry=context.secret_registry)
        failure_context["cmdline_mismatch"] = {
            "schema": "external-boot-cmdline-mismatch-v1",
            "expected_cmdline": _render_cmdline(mismatch.expected, redactor),
            "observed_cmdline": _render_cmdline(mismatch.observed, redactor),
            "first_differing_byte": mismatch.first_differing_byte,
        }
    return ExternalBootAuthorityFailure(
        ExternalBootAuthorityFailureV1.model_validate(
            {
                "schema": "external-boot-authority-result-v1",
                "authority_id": authority.authority_id,
                "generation": authority.generation,
                "activation_id": marker.activation_id,
                "run_id": marker.run_id,
                "system_id": marker.system_id,
                "plan_identity": marker.plan_identity,
                "purpose": marker.purpose,
                "provider_kind": marker.provider_kind,
                "authority_instance": marker.authority_instance,
                "admitted_operation": marker.operation,
                "operation_identity": marker.operation_identity,
                "operation_digest": authority.operation_digest,
                "journal_sequence": context.acknowledgement.journal_sequence,
                "journal_digest": context.acknowledgement.journal_digest,
                "result": {
                    "schema": "external-boot-authority-result-v1",
                    "operation": "fail",
                    "error_category": category,
                    "failure_context": failure_context,
                    "terminal": terminal,
                    **(
                        {"recovery_readiness_deadline": recovery_readiness_deadline.isoformat()}
                        if recovery_readiness_deadline is not None
                        else {}
                    ),
                },
            }
        )
    )


def _render_cmdline(value: bytes, redactor: Redactor) -> str:
    redacted = redactor.redact_text(value.decode(errors="surrogateescape"))
    pieces: list[str] = []
    size = 0
    for character in redacted:
        codepoint = ord(character)
        if character == "\\":
            rendered = "\\\\"
        elif 0xDC80 <= codepoint <= 0xDCFF:
            rendered = f"\\x{codepoint - 0xDC00:02X}"
        elif codepoint < 0x20 or codepoint == 0x7F:
            rendered = f"\\x{codepoint:02X}"
        elif character.isprintable():
            rendered = character
        elif codepoint <= 0xFFFF:
            rendered = f"\\u{codepoint:04X}"
        else:
            rendered = f"\\U{codepoint:08X}"
        rendered_size = len(rendered.encode())
        if size + rendered_size > 8192:
            break
        pieces.append(rendered)
        size += rendered_size
    return "".join(pieces)


def _recovery_deadline(
    ports: ExternalBootHandlerPorts, exc: Exception, context: OperationContext
) -> datetime | None:
    if not (
        isinstance(exc, _CommandLineMismatch)
        or (
            isinstance(exc, CategorizedError)
            and exc.category is ErrorCategory.BOOT_TIMEOUT
            and exc.terminal
        )
    ):
        return None
    recorded = context.job.payload.get("recovery_request_v1")
    if recorded is not None:
        metadata = RecoveryRequestV1.model_validate(recorded)
        if metadata.local_timing is not None:
            return metadata.readiness_deadline
    return timing_deadline(ports.clock(), int(ports.recovery_readiness_timeout.total_seconds()))


type _Preconditions = Callable[
    [AsyncConnection, ExternalBootActivation, ExternalBootAuthorityMarkerV1],
    Awaitable[Mapping[str, Any]],
]


def _invocation_ports(
    job: Job,
    marker: ExternalBootAuthorityMarkerV1,
    binding: ProviderBinding,
    activation: ExternalBootActivation,
    ports: ExternalBootHandlerPorts,
) -> tuple[ExternalBootHandlerPorts, LocalExternalBootTimingV1 | None]:
    """Bind the authority client to this operation's effective readiness budget."""
    local_timing = None
    recovery_request: RecoveryRequestV1 | None = None
    if marker.provider_kind == "local-libvirt":
        if marker.purpose == "activate" and job.payload.get("local_timing") is not None:
            local_timing = LocalExternalBootTimingV1.model_validate(job.payload["local_timing"])
        elif job.payload.get("recovery_request_v1") is not None:
            recovery_request = RecoveryRequestV1.model_validate(job.payload["recovery_request_v1"])
            local_timing = recovery_request.local_timing
    if local_timing is not None:
        timeout = timedelta(seconds=local_timing.deadline_budget_s)
        ports = replace(
            ports,
            activation_readiness_timeout=timeout,
            recovery_readiness_timeout=timeout,
        )
    if ports.authority_client_factory is not None:
        timeout = (
            ports.activation_readiness_timeout
            if marker.purpose == "activate"
            else ports.recovery_readiness_timeout
        )
        if local_timing is not None and marker.purpose == "activate":
            committed = activation.activation_readiness_deadline
            if committed is not None:
                timeout = committed - ports.clock() + timedelta(seconds=30)
        elif (
            local_timing is not None
            and recovery_request is not None
            and not starts_fresh_readiness_budget(job, activation)
        ):
            timeout = recovery_request.readiness_deadline - ports.clock()
        client = ports.authority_client_factory(
            binding,
            marker,
            asyncio.get_running_loop().time() + max(0, timeout.total_seconds()),
        )
        ports = replace(
            ports,
            acknowledger=client,
            authority_executor=client,
            preparation_executor=client,
            teardown_executor=client,
            module_authority=client,
        )
    return ports, local_timing


async def _prepare_operation(
    conn: AsyncConnection,
    job: Job,
    marker: ExternalBootAuthorityMarkerV1,
    *,
    ports: ExternalBootHandlerPorts,
    require_activation_state: frozenset[ExternalBootActivationState],
    require_activation_evidence: frozenset[str],
    require_preconditions: _Preconditions,
) -> tuple[OperationContext, ExternalBootHandlerPorts]:
    """Admit and acknowledge once before either execution path.

    Refuse preconditions before allocating authority. Without an acknowledgement,
    failures propagate unbound; marked-job finalization remains the worker's concern.
    Preparation failures retain their existing boundary outside execution wrapping.
    """
    binding, port = await _resolve_port(conn, marker, ports, invocation=invocation_from_job(job))
    activation = await _read_activation(
        conn,
        marker,
        require_activation_state=require_activation_state,
        require_activation_evidence=require_activation_evidence,
    )
    # Release, recovery and teardown still run. So does the job that only times out an
    # expired activation: that failure is what starts its recovery.
    if marker.purpose == "activate" and not _readiness_expired(activation, ports.clock()):
        binding.require_on(Feature.EXTERNAL_BOOT)
    ports, local_timing = _invocation_ports(job, marker, binding, activation, ports)
    prerequisites = await require_preconditions(conn, activation, marker)
    if _prepares(activation, marker) and ports.preparation_executor is None:
        raise _refuse("no external-boot authority preparation executor is configured")
    if marker.operation == "teardown" and ports.teardown_executor is None:
        raise _refuse("no external-boot authority teardown executor is configured")

    authority = await allocate_authority(
        conn, job, marker, incarnation_credential=ports.incarnation_credential
    )
    if authority is None:
        raise CategorizedError(
            f"external boot authority allocation for job {job.id} was superseded",
            category=ErrorCategory.STALE_HANDLE,
            terminal=False,
        )

    # Not wrapped: with no acknowledgement there are no journal facts to bind, and a failure result
    # carrying invented ones is refused as `superseded` anyway. See the phase constants above.
    acknowledgement = await _acknowledge(ports, marker, authority)

    context = OperationContext(
        job=job,
        marker=marker,
        activation=activation,
        binding=binding,
        port=port,
        authority=authority,
        acknowledgement=acknowledgement,
        secret_registry=ports.secret_registry,
        authority_executor=ports.authority_executor,
        connection=conn,
        incarnation_credential=ports.incarnation_credential,
        local_timing=local_timing,
        prerequisites=prerequisites,
        teardown_executor=ports.teardown_executor,
        module_authority=ports.module_authority,
    )
    context = replace(context, activation=await _debit_preparing(conn, context, ports))
    context = replace(context, activation=await _materialize_preparing(conn, context, ports))
    _require_evidence(context.activation, marker, require_activation_evidence)
    return context, ports


async def run_operation[R: ExternalBootAuthorityResultV1](
    conn: AsyncConnection,
    job: Job,
    marker: ExternalBootAuthorityMarkerV1,
    *,
    ports: ExternalBootHandlerPorts,
    require_activation_state: frozenset[ExternalBootActivationState],
    require_activation_evidence: frozenset[str],
    require_preconditions: _Preconditions,
    call_port: Callable[[OperationContext], Any],
    build_result: Callable[[OperationContext, Any], R],
    before_port: Callable[[OperationContext], R | None | Awaitable[R | None]] | None = None,
) -> R:
    """Return an ordinary result for the worker to commit under its authority fence.

    An early result can stamp a deadline or attempt while leaving the job running
    for re-entry. Preserve its exact subtype, like the provider result builder's.
    """
    context, ports = await _prepare_operation(
        conn,
        job,
        marker,
        ports=ports,
        require_activation_state=require_activation_state,
        require_activation_evidence=require_activation_evidence,
        require_preconditions=require_preconditions,
    )
    try:
        intermediate = before_port(context) if before_port is not None else None
        if inspect.isawaitable(intermediate):
            intermediate = await intermediate
        if intermediate is not None:
            return cast(R, intermediate)
    except Exception as exc:
        raise _bound_failure(
            context,
            exc,
            phase=_COMMIT,
            recovery_readiness_deadline=_recovery_deadline(ports, exc, context),
        ) from None
    try:
        # ExternalBootPorts is sync, like every other provider surface jobs/handlers/ calls.
        called = call_port(context)
        observation = await called if inspect.isawaitable(called) else called
    except Exception as exc:
        raise _bound_failure(
            context,
            exc,
            phase=_PROVIDER_CALL,
            recovery_readiness_deadline=_recovery_deadline(ports, exc, context),
        ) from None
    try:
        return build_result(context, observation)
    except Exception as exc:
        raise _bound_failure(
            context,
            exc,
            phase=_COMMIT,
            recovery_readiness_deadline=_recovery_deadline(ports, exc, context),
        ) from None


async def run_derived_operation[R: ExternalBootAuthorityResultV1](
    conn: AsyncConnection,
    job: Job,
    marker: ExternalBootAuthorityMarkerV1,
    *,
    ports: ExternalBootHandlerPorts,
    require_activation_state: frozenset[ExternalBootActivationState],
    require_activation_evidence: frozenset[str],
    require_preconditions: _Preconditions,
    complete: Callable[[OperationContext], Awaitable[R]],
) -> R:
    """Complete a derived receipt workflow and preserve its exact result subtype."""
    context, ports = await _prepare_operation(
        conn,
        job,
        marker,
        ports=ports,
        require_activation_state=require_activation_state,
        require_activation_evidence=require_activation_evidence,
        require_preconditions=require_preconditions,
    )
    try:
        return await complete(context)
    except Exception as exc:
        raise _bound_failure(
            context,
            exc,
            phase=_COMMIT,
            recovery_readiness_deadline=_recovery_deadline(ports, exc, context),
        ) from None
