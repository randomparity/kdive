"""Local-libvirt binding of the provider-host external-boot authority (ADRs 0584, 0601).

Maps the authority's ``observe``/``commit`` lanes onto the local six-port coordinator
``LocalLibvirtExternalBoot`` and, through it, onto the named local external-boot commit
points in ``lifecycle/boot/external_boot.py``. No generic libvirt power operation
(``create``, ``destroy``, ``reset``, ``shutdown``) and no synthesized domain-XML identity
appears here: identity is always a recorded boot-identity digest read back from the
provider, never XML this module composed.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from uuid import UUID, uuid5

from pydantic import ValidationError

from kdive.domain.external_boot_values import (
    ExternalBootActivationBinding,
    ExternalBootPreparationObservation,
    ExternalBootPreparationRequest,
    OpaqueProviderRef,
    ProviderStateIdentity,
    RecoveryObjectBinding,
    RecoveryObjectObservation,
    RecoveryPoint,
    RunningKernelObservation,
)
from kdive.providers.external_boot_authority.protocol import (
    AuthorityCommitContextV1,
    AuthorityConflictResolutionRequestV1,
    AuthorityInstallRefusalV1,
    AuthorityMutationRequestV1,
    AuthorityObservationV1,
    AuthorityOperation,
    AuthorityPreparationMutationRequestV1,
    AuthorityRecoveryObservationContextV1,
    AuthorityServiceError,
    AuthorityTeardownMutationRequestV1,
    ObservationCategory,
    operation_is_permitted,
)
from kdive.providers.external_boot_authority.service_teardown import InterruptedPreparationCommit
from kdive.providers.external_boot_authority.stranded import (
    StrandedAuthorityFacts,
    StrandedTarget,
)
from kdive.providers.external_boot_authority.teardown import (
    AuthoritySystemTeardownFacts,
    AuthorityTeardownReservationV1,
)
from kdive.providers.local_libvirt.lifecycle.boot.external_boot import (
    LocalLibvirtExternalBoot,
    LocalObservedState,
)
from kdive.providers.local_libvirt.lifecycle.boot.guest_free_space import GuestFreeSpaceRefusal
from kdive.providers.local_libvirt.lifecycle.boot.recovery_store import (
    FinalizeCleanupProof,
    LocalSystemTeardownAnchorV1,
    LocalSystemTeardownIntentV1,
    RecoveryIntentAbsentError,
    recovery_point_digest,
)
from kdive.providers.local_libvirt.lifecycle.boot.session import (
    LocalExternalBootTimingConfigurationError,
)
from kdive.providers.local_libvirt.lifecycle.boot.session_mechanisms import (
    LocalOperationLeaseScope,
)

logger = logging.getLogger(__name__)

# Namespace for deriving a stable observation id from the observed facts, so the same
# observation of the same state is the same id across a retry or an authority restart.
_OBSERVATION_NAMESPACE = UUID("6f3f0f6e-7a1a-4e3b-9a2f-2b6b1d4c8e57")

# Bound on the per-activation admission watermarks retained in process. The journal is the
# authoritative watermark; dropping the oldest entry here can only make this check
# under-reject, which the service's own ``resolve_current`` still catches.
_MAX_ADMITTED_LANES = 256
_OFFLOAD_CAPACITY = 4

# Commit points that reach a provider mutation. Every other legal operation is a
# bookkeeping edge whose provider effect is exactly one observation: ADR-0584 makes
# release and teardown each allocate their own later generation before mutating, and
# names "no provider mutation began" as a terminal condition.
_MUTATING_OPERATIONS = frozenset(
    {
        AuthorityOperation.ACTIVATE,
        AuthorityOperation.RECOVER,
        AuthorityOperation.RESOLVE_CONFLICT,
        AuthorityOperation.RECOVERY_ATTEMPT,
        AuthorityOperation.CLEANUP,
        AuthorityOperation.TEARDOWN,
    }
)

# Commit points that destroy recovery evidence. These must positively name the recovery
# object they destroy, not merely fail to name a foreign one.
_DELETING_OPERATIONS = frozenset({AuthorityOperation.CLEANUP, AuthorityOperation.TEARDOWN})


def _authority_ref(
    request: AuthorityMutationRequestV1
    | AuthorityPreparationMutationRequestV1
    | AuthorityTeardownMutationRequestV1,
) -> OpaqueProviderRef:
    """Derive the opaque provider reference for a request's authority binding.

    Built only from closed identity fields the request already carries. Nothing a peer
    supplies can steer it toward a path, command, or credential: ``OpaqueProviderRef``
    rejects a leading separator, ``.``/``..`` segments, and ``\\``, ``:`` and ``@``.
    """
    return OpaqueProviderRef(
        ref=f"authority/{request.authority_id}/{request.generation}/{request.attempt_id}"
    )


def _activation_binding(
    request: AuthorityMutationRequestV1
    | AuthorityPreparationMutationRequestV1
    | AuthorityTeardownMutationRequestV1,
) -> ExternalBootActivationBinding:
    return ExternalBootActivationBinding(
        system_id=str(request.system_id),
        run_id=str(request.run_id),
        activation_id=str(request.activation_id),
    )


def _identity_of(state: ProviderStateIdentity) -> str:
    return state.definition


def _install_refusal(error: GuestFreeSpaceRefusal) -> AuthorityServiceError:
    """Keep only the validated sizes for the wire; the message stays in this log (ADR-0814)."""
    logger.warning("external-boot install refused: %s", error)
    try:
        sizes = AuthorityInstallRefusalV1.model_validate(
            {key: error.details.get(key) for key in AuthorityInstallRefusalV1.model_fields}
        )
    except ValidationError:
        return AuthorityServiceError("provider_conflict")
    return AuthorityServiceError("install_failure", install_refusal=sizes)


class LocalExternalBootAuthorityAdapter:
    """``AuthorityMutationAdapter`` over the local external-boot coordinator.

    Construction takes only the coordinator. No constructor argument and no protocol
    field can select a libvirt URI, filesystem path, command, XML document, or
    credential: the URI is resolved once by
    ``local_libvirt.composition.build_external_boot_session_factory`` through
    ``config.require(LIBVIRT_URI)``, and every host resource this adapter reaches is
    already bound inside the injected coordinator.
    """

    def __init__(
        self, ports: LocalLibvirtExternalBoot, lease_scope: LocalOperationLeaseScope | None = None
    ) -> None:
        self._ports = ports
        self._lease_scope = lease_scope
        # Highest generation this adapter has admitted per activation lane. It complements
        # the journal watermark the service enforces through ``resolve_current``; it does
        # not replace it, and it is deliberately in-process because a restarted adapter
        # must re-derive admission from the journal rather than trust its own memory.
        self._admitted: dict[tuple[str, str], int] = {}
        self._pending_cleanup_finalization: dict[str, RecoveryPoint] = {}
        self._pending_absence: dict[str, AuthorityMutationRequestV1] = {}
        self._executor = ThreadPoolExecutor(
            max_workers=_OFFLOAD_CAPACITY, thread_name_prefix="kdive-local-external-boot"
        )
        self._admission = threading.BoundedSemaphore(_OFFLOAD_CAPACITY)
        self._executor_lock = threading.Lock()
        self._closed = False

    async def _await_completion[T](self, future: Future[T]) -> T:
        loop = asyncio.get_running_loop()
        completed = loop.create_future()

        def signal_completion(_future: Future[T]) -> None:
            loop.call_soon_threadsafe(completed.set_result, None)

        future.add_done_callback(signal_completion)
        try:
            await asyncio.shield(completed)
        except asyncio.CancelledError as cancelled:
            while not completed.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.shield(completed)
            if not future.cancelled():
                future.exception()
            raise cancelled from None
        return future.result()

    async def _offload[T](
        self,
        request: AuthorityMutationRequestV1
        | AuthorityPreparationMutationRequestV1
        | AuthorityTeardownMutationRequestV1
        | None,
        operation: Callable[[], T],
    ) -> T:
        def scoped() -> T:
            if self._lease_scope is None or request is None:
                return operation()
            with self._lease_scope.issue(_authority_ref(request), _activation_binding(request)):
                return operation()

        with self._executor_lock:
            if self._closed or not self._admission.acquire(blocking=False):
                raise RuntimeError("local external-boot provider capacity is unavailable")
            try:
                future = self._executor.submit(scoped)
            except RuntimeError:
                self._admission.release()
                raise RuntimeError("local external-boot provider capacity is unavailable") from None
        future.add_done_callback(lambda _future: self._admission.release())
        return await self._await_completion(future)

    async def execute_system_teardown(
        self,
        request: AuthorityTeardownMutationRequestV1,
        context: AuthorityCommitContextV1,
        reservation: AuthorityTeardownReservationV1,
    ) -> AuthoritySystemTeardownFacts:
        """Destroy one local System under an anchored authority commit and fixed host binding."""
        anchor = self._system_teardown_anchor(request, context)
        try:
            retained_reservation = AuthorityTeardownReservationV1.model_validate(
                reservation.model_dump(mode="json")
            )
            intent = LocalSystemTeardownIntentV1.model_validate(
                anchor.model_dump(exclude={"schema_"}) | {"reservation": retained_reservation}
            )
        except (AttributeError, ValueError) as error:
            raise AuthorityServiceError("provider_conflict") from error
        self._require_admissible_generation(request)

        def execute() -> AuthoritySystemTeardownFacts:
            authority = _authority_ref(request)
            begun = self._validated_system_teardown_facts(
                self._ports.begin_system_teardown(intent, authority), intent
            )
            if not self._prepare_system_teardown_recovery(intent, authority, context):
                return begun
            return self._validated_system_teardown_facts(
                self._ports.teardown_system(intent, authority), intent
            )

        return await self._offload(request, execute)

    async def observe_system_teardown(
        self,
        request: AuthorityTeardownMutationRequestV1,
        context: AuthorityCommitContextV1,
    ) -> AuthoritySystemTeardownFacts:
        """Read local teardown facts without creating, deleting, or resuming provider state."""
        anchor = self._system_teardown_anchor(request, context)
        return await self._offload(
            request,
            lambda: self._validated_system_teardown_facts(
                self._ports.observe_system_teardown(anchor, _authority_ref(request))
            ),
        )

    @staticmethod
    def _validated_system_teardown_facts(
        facts: AuthoritySystemTeardownFacts,
        intent: LocalSystemTeardownIntentV1 | None = None,
    ) -> AuthoritySystemTeardownFacts:
        try:
            validated = AuthoritySystemTeardownFacts.model_validate(facts.model_dump(mode="python"))
        except (AttributeError, ValueError) as error:
            raise AuthorityServiceError("provider_conflict") from error
        if intent is not None and (
            validated.intent_identity != intent.identity
            or validated.reservation != intent.reservation
        ):
            raise AuthorityServiceError("provider_conflict")
        return validated

    async def _offload_recovery_object[T](
        self,
        binding: RecoveryObjectBinding,
        authority: OpaqueProviderRef,
        operation: Callable[[], T],
    ) -> T:
        """Run a private recovery-object operation with the existing bounded lease executor."""

        def scoped() -> T:
            if self._lease_scope is None:
                return operation()
            with self._lease_scope.issue(authority, binding.binding):
                return operation()

        with self._executor_lock:
            if self._closed or not self._admission.acquire(blocking=False):
                raise RuntimeError("local external-boot provider capacity is unavailable")
            try:
                future = self._executor.submit(scoped)
            except RuntimeError:
                self._admission.release()
                raise RuntimeError("local external-boot provider capacity is unavailable") from None
        future.add_done_callback(lambda _future: self._admission.release())
        return await self._await_completion(future)

    async def observe_recovery_object(
        self, binding: RecoveryObjectBinding, authority: OpaqueProviderRef
    ) -> RecoveryObjectObservation:
        return await self._offload_recovery_object(
            binding, authority, lambda: self._ports.observe_object(binding, authority)
        )

    async def delete_recovery_object(
        self, binding: RecoveryObjectBinding, authority: OpaqueProviderRef, digest: str
    ) -> RecoveryObjectObservation:
        return await self._offload_recovery_object(
            binding,
            authority,
            lambda: self._ports.delete_recovery_object(binding, authority, digest),
        )

    async def adopt_recovery_object(
        self, binding: RecoveryObjectBinding, authority: OpaqueProviderRef, digest: str
    ) -> RecoveryObjectObservation:
        return await self._offload_recovery_object(
            binding,
            authority,
            lambda: self._ports.adopt_object(binding, authority, digest),
        )

    async def cleanup_quarantine_inventory(
        self, request: AuthorityMutationRequestV1, context: AuthorityCommitContextV1
    ) -> tuple[RecoveryObjectObservation, ...]:
        """Reopen only the exact unfinalized private cleanup receipt on the bounded lane.

        The receipt is compared with the proof ``context``, not the request: a retried release
        that adopted an earlier generation's cleanup still names that cleanup (ADR-0787, #3471).
        """
        if request.operation not in _DELETING_OPERATIONS:
            return ()
        authority = _authority_ref(request)
        binding = _activation_binding(request)
        observations = await self._offload(
            request, lambda: self._ports.quarantined_objects(binding, authority)
        )
        for observation in observations:
            object_binding = observation.binding
            if (
                not observation.present
                or observation.managed
                or object_binding.binding != binding
                or object_binding.operation_identity != context.operation_identity
                or object_binding.attempt_id != str(context.attempt_id)
            ):
                raise AuthorityServiceError("provider_conflict")
        return observations

    def close(self) -> None:
        with self._executor_lock:
            self._closed = True
            self._executor.shutdown(wait=False, cancel_futures=True)

    async def observe(
        self, request: AuthorityMutationRequestV1 | AuthorityPreparationMutationRequestV1
    ) -> AuthorityObservationV1:
        """Classify observed provider state against the request's exact identities."""
        if isinstance(request, AuthorityPreparationMutationRequestV1):
            receipt = await self._offload(
                request, lambda: self._ports.observe_preparation(self._preparation_request(request))
            )
            return self._preparation_observation(receipt)
        return await self._offload(request, lambda: self._observe(request))

    async def observe_stranded_absence(
        self, activation_id: UUID, target: StrandedTarget
    ) -> StrandedAuthorityFacts:
        binding = ExternalBootActivationBinding(
            system_id=str(target.system_id),
            run_id=str(target.run_id),
            activation_id=str(activation_id),
        )
        return await self._offload(
            None, lambda: self._ports.stranded_facts(binding, target.domain_name)
        )

    async def observe_running(
        self, request: AuthorityMutationRequestV1
    ) -> RunningKernelObservation:
        def read() -> RunningKernelObservation:
            authority = _authority_ref(request)
            point = self._ports.recovery_point(_activation_binding(request), authority)
            matched = self._require_matching_identities(request, point)
            return self._ports.observe(matched, authority)

        return await self._offload(request, read)

    async def observe_recovery(
        self,
        request: AuthorityMutationRequestV1,
        context: AuthorityRecoveryObservationContextV1,
    ) -> AuthorityObservationV1:
        if (
            request.operation is not AuthorityOperation.TEARDOWN
            or context.operation_identity != request.operation_identity
            or context.attempt_id != request.attempt_id
        ):
            raise AuthorityServiceError("provider_conflict")
        return await self._offload(request, lambda: self._observe_recovery(request))

    async def commit(
        self,
        request: AuthorityMutationRequestV1 | AuthorityPreparationMutationRequestV1,
        context: AuthorityCommitContextV1,
    ) -> AuthorityObservationV1:
        """Apply one named commit point, then report the resulting observation."""
        operation = self._require_permitted_commit_point(request, context)
        self._require_admissible_generation(request)
        if isinstance(request, AuthorityPreparationMutationRequestV1):
            receipt = await self._offload(
                request, lambda: self._ports.execute_preparation(self._preparation_request(request))
            )
            return self._preparation_observation(receipt)
        return await self._offload(request, lambda: self._commit(request, operation, context))

    async def preparation_receipt(
        self, request: AuthorityPreparationMutationRequestV1
    ) -> ExternalBootPreparationObservation:
        return await self._offload(
            request, lambda: self._ports.observe_preparation(self._preparation_request(request))
        )

    async def adopt_preparation(
        self,
        request: AuthorityPreparationMutationRequestV1,
        predecessor: AuthorityPreparationMutationRequestV1,
        predecessor_receipt_identity: str,
        context: AuthorityCommitContextV1,
    ) -> AuthorityObservationV1:
        self._require_permitted_commit_point(request, context)
        self._require_admissible_generation(request)
        receipt = await self._offload(
            request,
            lambda: self._ports.adopt_preparation(
                self._preparation_request(request),
                self._preparation_request(predecessor),
                predecessor_receipt_identity,
            ),
        )
        return self._preparation_observation(receipt)

    @staticmethod
    def _preparation_request(
        request: AuthorityPreparationMutationRequestV1,
    ) -> ExternalBootPreparationRequest:
        if request.operation not in {AuthorityOperation.MATERIALIZE, AuthorityOperation.PREPARE}:
            raise AuthorityServiceError("provider_conflict")
        return ExternalBootPreparationRequest(
            phase=request.operation.value,  # type: ignore[arg-type]
            plan=request.plan,
            binding=_activation_binding(request),
            authority=_authority_ref(request),
            operation_identity=request.operation_identity,
        )

    @staticmethod
    def _preparation_observation(
        receipt: ExternalBootPreparationObservation,
    ) -> AuthorityObservationV1:
        return AuthorityObservationV1(
            observation_id=uuid5(_OBSERVATION_NAMESPACE, receipt.identity),
            category="absent" if receipt.state == "absent" else "target",
            composite_state=receipt.identity,
        )

    async def finalize(
        self, request: AuthorityMutationRequestV1, context: AuthorityCommitContextV1
    ) -> None:
        """Remove a cleanup tombstone only after the authority anchored its terminal receipt."""
        if request.operation not in _DELETING_OPERATIONS:
            return
        authority = _authority_ref(request)
        point = self._pending_cleanup_finalization.pop(context.operation_identity, None)
        if point is None:
            point = await self._offload(
                request,
                lambda: self._ports.cleanup_receipt(_activation_binding(request), authority),
            )
        if point is None:
            # A terminal replay after exact finalization has no durable point left to
            # reconstruct and no provider state left to mutate.
            return
        matched = self._require_matching_identities(request, point)
        if not _ownership_is_proven(request, matched, require_named=True):
            raise AuthorityServiceError("provider_conflict")
        await self._offload(
            request,
            lambda: self._ports.finalize_cleanup_tombstone(
                matched, _cleanup_proof(context, matched), authority
            ),
        )

    @staticmethod
    def _require_permitted_commit_point(
        request: AuthorityMutationRequestV1 | AuthorityPreparationMutationRequestV1,
        context: AuthorityCommitContextV1,
    ) -> AuthorityOperation:
        """Refuse an illegal commit point before any provider call.

        ``context.commit_point`` is an ``AuthorityOperation``, so the model layer guarantees
        the member itself. Two cross-model facts it does not guarantee must still hold: the
        operation is legal for the request's purpose, and it is the same operation the request
        carries. Without the second, a request could journal one operation while driving
        the provider through another, and the journal record — the evidence ADR-0584 makes
        authoritative for what mutation may have happened — would name the wrong one.
        """
        operation = context.commit_point
        if not operation_is_permitted(request.purpose, operation):
            raise AuthorityServiceError("provider_conflict")
        if operation is not request.operation:
            raise AuthorityServiceError("provider_conflict")
        return operation

    def _require_admissible_generation(
        self,
        request: AuthorityMutationRequestV1
        | AuthorityPreparationMutationRequestV1
        | AuthorityTeardownMutationRequestV1,
    ) -> None:
        lane = (str(request.system_id), str(request.activation_id))
        admitted = self._admitted.get(lane)
        if admitted is not None and request.generation < admitted:
            raise AuthorityServiceError("superseded")
        if lane not in self._admitted and len(self._admitted) >= _MAX_ADMITTED_LANES:
            # Insertion-ordered, so this drops the least recently first-seen lane.
            del self._admitted[next(iter(self._admitted))]
        self._admitted[lane] = max(admitted or 0, request.generation)

    @staticmethod
    def _system_teardown_anchor(
        request: AuthorityTeardownMutationRequestV1,
        context: AuthorityCommitContextV1,
    ) -> LocalSystemTeardownAnchorV1:
        if (
            request.operation is not AuthorityOperation.TEARDOWN
            or request.purpose != "teardown"
            or context.commit_point is not AuthorityOperation.TEARDOWN
            or context.operation_identity != request.operation_identity
            or context.attempt_id != request.attempt_id
        ):
            raise AuthorityServiceError("provider_conflict")
        return LocalSystemTeardownAnchorV1(
            authority_id=request.authority_id,
            generation=request.generation,
            binding=_activation_binding(request),
            plan_identity=request.plan_identity,
            provider_kind=request.provider_kind,
            authority_instance=request.authority_instance,
            operation_identity=request.operation_identity,
            operation_digest=request.operation_digest,
            attempt_id=request.attempt_id,
            journal_sequence=context.journal_sequence,
            journal_digest=context.journal_digest,
        )

    def _prepare_system_teardown_recovery(
        self,
        intent: LocalSystemTeardownIntentV1,
        authority: OpaqueProviderRef,
        context: AuthorityCommitContextV1,
    ) -> bool:
        binding = intent.binding
        if self._ports.system_teardown_recovery_is_absent(intent, authority):
            return True
        point = self._ports.system_teardown_recovery_point(intent, authority)
        if point is not None:
            if isinstance(context, InterruptedPreparationCommit):
                raise AuthorityServiceError("provider_conflict")
            if point.binding != binding or point.plan_identity != intent.plan_identity:
                raise AuthorityServiceError("provider_conflict")
            # The domain is destroyed next, so the point is discarded rather than recovered:
            # a conflicted activation cannot be recovered and its domain may be gone (#3341).
            self._ports.discard_system_teardown_recovery(
                intent, point, _cleanup_proof(context, point), authority
            )
        else:
            if isinstance(context, InterruptedPreparationCommit):
                result = self._ports.abort_system_teardown_preparation(
                    intent, authority, materialization_receipt=context.materialization_receipt
                )
            else:
                result = self._ports.abort_system_teardown_preparation(intent, authority)
            if result == "not-partial" and not self._ports.system_teardown_recovery_is_absent(
                intent, authority
            ):
                return False
        return self._ports.system_teardown_recovery_is_absent(intent, authority)

    def _commit(
        self,
        request: AuthorityMutationRequestV1,
        operation: AuthorityOperation,
        context: AuthorityCommitContextV1,
    ) -> AuthorityObservationV1:
        binding = _activation_binding(request)
        authority = _authority_ref(request)
        point = self._resolve_point(
            binding, authority, allow_cleanup_receipt=operation in _DELETING_OPERATIONS
        )
        if point is None and operation in _DELETING_OPERATIONS:
            point = self._pending_cleanup_finalization.get(context.operation_identity)
        if point is None and operation is AuthorityOperation.TEARDOWN:
            if not request.recovery_objects:
                raise AuthorityServiceError("provider_conflict")
            try:
                result = self._ports.abort_preparation(
                    binding,
                    authority,
                    plan_identity=request.plan_identity,
                    source_identity=request.expected_source_identity,
                    target_identity=request.intended_target_identity,
                )
            except Exception:
                logger.exception("external-boot partial preparation abort failed")
                raise AuthorityServiceError("provider_conflict") from None
            if result in {"removed", "absent"}:
                try:
                    absent = self._ports.recovery_is_absent(binding, authority)
                except Exception:
                    logger.exception("external-boot recovery absence is unprovable")
                    raise AuthorityServiceError("provider_conflict") from None
                if not absent:
                    raise AuthorityServiceError("provider_conflict")
                if len(self._pending_absence) >= _MAX_ADMITTED_LANES:
                    del self._pending_absence[next(iter(self._pending_absence))]
                self._pending_absence[request.operation_identity] = request
                return self._absent_observation(request, binding, authority)
        matched = self._require_matching_identities(request, point)
        if not _ownership_is_proven(
            request, matched, require_named=operation in _DELETING_OPERATIONS
        ):
            # Quarantine: the objects are neither reused for a mutation nor deleted, and
            # the state is reported as the conflict ADR-0584 calls an unowned observation.
            raise AuthorityServiceError("provider_conflict")
        if operation in _MUTATING_OPERATIONS:
            self._apply(operation, matched, authority, context, request)
        return self._observation(request, binding, authority, matched)

    def _apply(
        self,
        operation: AuthorityOperation,
        point: RecoveryPoint,
        authority: OpaqueProviderRef,
        context: AuthorityCommitContextV1,
        request: AuthorityMutationRequestV1,
    ) -> None:
        """Drive the named local commit points for one mutating operation.

        Each coordinator call is phase-resumable: it re-reads the durable recovery phase
        and returns early on work already done. A commit interrupted after the provider
        mutation but before acknowledgement therefore stays re-observable and does not
        double-apply when the authority retries it.
        """
        try:
            if operation is AuthorityOperation.ACTIVATE:
                self._ports.activate(point, authority, local_timing=request.local_timing)
            elif operation in {
                AuthorityOperation.RECOVER,
                AuthorityOperation.RECOVERY_ATTEMPT,
            }:
                self._ports.recover(point, authority, local_timing=request.local_timing)
            elif operation is AuthorityOperation.RESOLVE_CONFLICT:
                self._ports.recover(
                    point,
                    authority,
                    local_timing=request.local_timing,
                    acknowledged=self._acknowledged_state(request, authority),
                )
            elif operation in _DELETING_OPERATIONS:
                if not self._ports.cleanup_is_accounted(point, authority):
                    self._remember_cleanup_point(context.operation_identity, point)
                self._ports.cleanup(point, authority)
                self._ports.record_cleanup_quarantine(
                    point, _cleanup_proof(context, point), authority
                )
            else:
                # An operation added to _MUTATING_OPERATIONS without a mapping here must
                # not fall through to whichever branch happens to be last.
                raise AuthorityServiceError("provider_conflict")
        except AuthorityServiceError:
            raise
        except LocalExternalBootTimingConfigurationError:
            logger.exception(
                "external-boot provider configuration refused", extra={"operation": operation}
            )
            raise AuthorityServiceError("configuration_error") from None
        except GuestFreeSpaceRefusal as error:
            raise _install_refusal(error) from None
        except Exception:  # noqa: BLE001 - bound provider failure to a closed category
            logger.exception("external-boot provider commit failed", extra={"operation": operation})
            raise AuthorityServiceError("provider_conflict") from None

    def _remember_cleanup_point(self, operation_identity: str, point: RecoveryPoint) -> None:
        pending = self._pending_cleanup_finalization
        if len(pending) >= _MAX_ADMITTED_LANES:
            del pending[next(iter(pending))]
        pending[operation_identity] = point

    def _acknowledged_state(
        self, request: AuthorityMutationRequestV1, authority: OpaqueProviderRef
    ) -> LocalObservedState:
        """Re-observe and return the state the administrator acknowledged, or refuse.

        The acknowledged identity is a digest, so the components a restore compares against are
        taken from this fresh observation, which is proven to be that identity by its digest.
        Each provider write then re-checks its own component against these values.
        """
        observed = self._read_state(_activation_binding(request), authority)
        if (
            not isinstance(request, AuthorityConflictResolutionRequestV1)
            or observed.definition is None
            or observed.modules is None
            or self._composite_state(request, observed) != request.expected_observed_composite
        ):
            raise AuthorityServiceError("provider_conflict")
        return observed

    def _observe(self, request: AuthorityMutationRequestV1) -> AuthorityObservationV1:
        binding = _activation_binding(request)
        authority = _authority_ref(request)
        point = self._resolve_point(
            binding,
            authority,
            allow_cleanup_receipt=request.operation in _DELETING_OPERATIONS,
        )
        if point is None and request.operation in _DELETING_OPERATIONS:
            point = self._pending_cleanup_finalization.get(request.operation_identity)
        if (
            request.operation in _DELETING_OPERATIONS
            and point is not None
            and self._ports.cleanup_is_accounted(point, authority)
        ):
            observed = self._read_state(binding, authority, cleanup_accounted=True)
            composite_state = self._composite_state(request, observed)
            return AuthorityObservationV1(
                observation_id=self._observation_id(request, composite_state, "absent"),
                category="absent",
                composite_state=composite_state,
            )
        return self._observation(request, binding, authority, point)

    def _observe_recovery(self, request: AuthorityMutationRequestV1) -> AuthorityObservationV1:
        binding = _activation_binding(request)
        authority = _authority_ref(request)
        pending = self._pending_absence.get(request.operation_identity)
        if pending is not None:
            if pending != request:
                raise AuthorityServiceError("provider_conflict")
            try:
                absent = self._ports.recovery_is_absent(binding, authority)
            except Exception:
                logger.exception("external-boot recovery absence is unprovable")
                raise AuthorityServiceError("provider_conflict") from None
            if not absent:
                raise AuthorityServiceError("provider_conflict")
            del self._pending_absence[request.operation_identity]
            return self._absent_observation(request, binding, authority)
        point = self._resolve_point(binding, authority, allow_cleanup_receipt=True)
        if point is not None:
            self._require_matching_identities(request, point)
            return self._observe(request)
        try:
            absent = self._ports.recovery_is_absent(binding, authority)
        except Exception:
            logger.exception("external-boot recovery absence is unprovable")
            raise AuthorityServiceError("provider_conflict") from None
        if not absent:
            raise AuthorityServiceError("provider_conflict")
        return self._absent_observation(request, binding, authority)

    def _absent_observation(
        self,
        request: AuthorityMutationRequestV1,
        binding: ExternalBootActivationBinding,
        authority: OpaqueProviderRef,
    ) -> AuthorityObservationV1:
        observed = self._read_state(binding, authority)
        composite = self._composite_state(request, observed)
        return AuthorityObservationV1(
            observation_id=self._observation_id(request, composite, "absent"),
            category="absent",
            composite_state=composite,
        )

    def _resolve_point(
        self,
        binding: ExternalBootActivationBinding,
        authority: OpaqueProviderRef,
        *,
        allow_cleanup_receipt: bool,
    ) -> RecoveryPoint | None:
        absent: RecoveryIntentAbsentError | None = None
        try:
            return self._ports.recovery_point(binding, authority)
        except RecoveryIntentAbsentError as error:
            absent = error
        except Exception:  # noqa: BLE001 - an unresolvable point is an unreadable state
            # Logged in full inside the authority, where the diagnostic is allowed to
            # exist; only the bounded category ever crosses the boundary.
            logger.exception("external-boot recovery point is unresolvable")
        if not allow_cleanup_receipt:
            self._log_absent_intent(absent, cleanup_accounted=False)
            return None
        try:
            receipt = self._ports.cleanup_receipt(binding, authority)
        except Exception:  # noqa: BLE001 - malformed or unreadable receipt fails closed
            logger.exception("external-boot cleanup receipt is unresolvable")
            receipt = None
        self._log_absent_intent(absent, cleanup_accounted=receipt is not None)
        return receipt

    @staticmethod
    def _log_absent_intent(
        absent: RecoveryIntentAbsentError | None, *, cleanup_accounted: bool
    ) -> None:
        """Cleanup deletes the intent by design; absent without cleanup evidence is an error."""
        if absent is None:
            return
        if cleanup_accounted:
            logger.debug("external-boot recovery intent is absent after accounted cleanup")
        else:
            logger.error("external-boot recovery point is unresolvable", exc_info=absent)

    @staticmethod
    def _require_matching_identities(
        request: AuthorityMutationRequestV1, point: RecoveryPoint | None
    ) -> RecoveryPoint:
        """Return the point only when its recorded identities are exactly as requested.

        A mismatch is never a silent overwrite: it is a bounded ``provider_conflict``
        carrying no provider output and no observed value.
        """
        if point is None:
            raise AuthorityServiceError("provider_conflict")
        if (
            request.plan_identity != point.plan_identity
            or request.expected_source_identity != _identity_of(point.source_state)
            or request.intended_target_identity != _identity_of(point.target_state)
        ):
            raise AuthorityServiceError("provider_conflict")
        return point

    def _observation(
        self,
        request: AuthorityMutationRequestV1,
        binding: ExternalBootActivationBinding,
        authority: OpaqueProviderRef,
        point: RecoveryPoint | None,
    ) -> AuthorityObservationV1:
        observed = self._read_state(binding, authority)
        category = self._categorize(request, point, observed)
        composite_state = self._composite_state(request, observed)
        return AuthorityObservationV1(
            observation_id=self._observation_id(request, composite_state, category),
            category=category,
            composite_state=composite_state,
        )

    def _read_state(
        self,
        binding: ExternalBootActivationBinding,
        authority: OpaqueProviderRef,
        *,
        cleanup_accounted: bool = False,
    ) -> LocalObservedState:
        try:
            return self._ports.observe_state(binding, authority)
        except RecoveryIntentAbsentError:
            if not cleanup_accounted:
                logger.exception("external-boot provider state is unreadable")
            return LocalObservedState(definition=None, modules=None, active=None)
        except Exception:  # noqa: BLE001 - a failed read is the unreadable classification
            logger.exception("external-boot provider state is unreadable")
            return LocalObservedState(definition=None, modules=None, active=None)

    @staticmethod
    def _categorize(
        request: AuthorityMutationRequestV1,
        point: RecoveryPoint | None,
        observed: LocalObservedState,
    ) -> ObservationCategory:
        """Derive the observation category from a real read of source and target state.

        Both halves of the provider state are classified independently — the domain
        definition's recorded boot identity and the live module tree — and the pair
        decides the category. Requested identities are compared exactly; anything that
        matches neither recorded side is a conflict, never an assumed success.
        """
        if observed.definition is None or observed.modules is None or point is None:
            return "unreadable"
        if (
            request.expected_source_identity != _identity_of(point.source_state)
            or request.intended_target_identity != _identity_of(point.target_state)
            or not _ownership_is_proven(request, point)
        ):
            return "conflict"
        definition = _side_of(
            observed.definition,
            _identity_of(point.source_state),
            _identity_of(point.target_state),
        )
        modules = _side_of(
            observed.modules.model_dump_json(),
            point.source_state.modules.model_dump_json(),
            point.target_state.modules.model_dump_json(),
        )
        if definition is None or modules is None:
            return "conflict"
        if definition == modules:
            return definition
        return "mixed"

    @staticmethod
    def _composite_state(request: AuthorityMutationRequestV1, observed: LocalObservedState) -> str:
        """Digest the observed state together with the activation it was observed on.

        The digest is a proof-of-observation token: ``recover_from_conflict`` refuses a
        conflict recovery unless the acknowledged value equals the recorded conflict
        evidence, so it has to identify *which* activation was observed, not only what was
        seen. Observed content alone is not sufficient to do that — a source-state domain
        contributes a boot identity derived solely from the ``<os>`` kernel, initrd and
        cmdline, which are all absent on a plain domain and therefore constant fleet-wide,
        and an unreadable observation contributes nothing at all. Binding System,
        activation, Run and plan keeps two identically provisioned systems from minting
        interchangeable tokens.

        Changing any observed value, any requested identity, or any owner identity changes
        the digest. It carries no provider message, path, URI, or secret — only closed
        identifiers and digests already recorded for this activation.
        """
        payload = json.dumps(
            {
                "system_id": str(request.system_id),
                "activation_id": str(request.activation_id),
                "run_id": str(request.run_id),
                "plan_identity": request.plan_identity,
                "definition": observed.definition,
                "modules": (
                    None if observed.modules is None else observed.modules.model_dump(mode="json")
                ),
                "active": observed.active,
                "expected_source_identity": request.expected_source_identity,
                "intended_target_identity": request.intended_target_identity,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        return (
            "sha256:"
            + hashlib.sha256(b"kdive-local-external-boot-composite-v1\0" + payload).hexdigest()
        )

    @staticmethod
    def _observation_id(
        request: AuthorityMutationRequestV1,
        composite_state: str,
        category: ObservationCategory,
    ) -> UUID:
        """Identify an observation by everything that distinguishes it.

        Keyed on the composite digest rather than any single observed field, so two
        observations that differ in the module tree alone — or in which half was
        unreadable — cannot collide on one id.
        """
        return uuid5(
            _OBSERVATION_NAMESPACE,
            "\0".join(
                (
                    str(request.attempt_id),
                    str(request.generation),
                    request.operation.value,
                    category,
                    composite_state,
                )
            ),
        )


def _cleanup_proof(context: AuthorityCommitContextV1, point: RecoveryPoint) -> FinalizeCleanupProof:
    """Tie this cleanup to the exact authority record the service anchored for it.

    No field is defaulted — ``phase`` included, which is why ``FinalizeCleanupProof`` no
    longer defaults it. Provenance is not uniform, though, and the store treats these fields
    accordingly: ``point_digest`` and ``binding`` come from the recovery point this adapter
    resolved and are what ``finalize_tombstone`` actually compares; ``journal_sequence`` and
    ``journal_digest`` are the authority's own, and are what make the caller unable to forge a
    finalization; ``operation_id`` and ``attempt_id`` are peer-sent values carried through the
    anchored record, so they identify the operation but authenticate nothing.
    """
    return FinalizeCleanupProof(
        point_digest=recovery_point_digest(point),
        binding=point.binding,
        operation_id=context.operation_identity,
        attempt_id=str(context.attempt_id),
        journal_sequence=context.journal_sequence,
        journal_digest=context.journal_digest,
        phase=context.phase.value,
    )


def _ownership_is_proven(
    request: AuthorityMutationRequestV1,
    point: RecoveryPoint | None,
    *,
    require_named: bool = False,
) -> bool:
    """Check every named recovery object against the one this activation owns.

    Local recovery ownership is the stable ``(System, activation, recovery reference)``
    triple ADR-0584 requires takeover to preserve. An object naming any other reference
    cannot be proven to belong here, so it is quarantined rather than resumed or deleted.

    ``require_named`` additionally demands that the activation's own recovery reference be
    among those named. ADR-0584 permits deleting a recovery object "only when the journal
    and provider observation prove that stable binding", so an operation that destroys
    recovery evidence must name what it destroys. Without it the check is purely negative
    and an empty set stands in for a proof.

    What this does and does not establish, stated precisely because the reference arm reads
    stronger than it is: ``point.recovery_ref`` is derived from the binding the peer
    supplied, and ``protocol.py`` already binds each object's System and activation to the
    request, so comparing the reference cannot by itself distinguish an owned object from a
    fabricated one. The load-bearing part is ``point``: it exists only because a durable
    recovery record was read back from the owner-derived path under an authenticated lease.
    An empty set on a non-deleting operation asserts nothing and so disproves nothing;
    that is why deletion is the case that must name its object.
    """
    if point is None:
        return False
    if require_named and point.recovery_ref.ref not in {
        item.reference for item in request.recovery_objects
    }:
        return False
    return all(
        item.reference == point.recovery_ref.ref
        and str(item.system_id) == point.binding.system_id
        and str(item.activation_id) == point.binding.activation_id
        for item in request.recovery_objects
    )


def _side_of(observed: str, source: str, target: str) -> ObservationCategory | None:
    """Name which recorded side an observed value is, or ``None`` when it is neither."""
    if observed == source:
        return "source"
    if observed == target:
        return "target"
    return None
