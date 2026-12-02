"""Serialized provider-host external-boot authority lanes (ADR-0584)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from typing import Literal, Protocol, cast, runtime_checkable
from uuid import NAMESPACE_URL, UUID, uuid5

from kdive.db.external_boot_authority_journal import AuthorityBinding, JournalHead, PrestopHolders
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.external_boot_values import (
    ExternalBootPreparationObservation,
    RecoveryObjectObservation,
    RunningKernelObservation,
)
from kdive.domain.remote_module_attempt_preparation import ModuleAttemptPreparationRequestV1
from kdive.providers.external_boot_authority.journal import FileAuthorityJournal
from kdive.providers.external_boot_authority.module_protocol import (
    PREPARATION_ABANDONED,
    RemoteModuleLifecycleRequestV1,
    RemoteModuleLifecycleResponseV1,
    RemoteModulePreparationBeginRequestV1,
    RemoteModulePreparationBeginResponseV1,
    RemoteModuleTerminalPreparationResponseV1,
    RemoteModuleVolumePreparationRequestV1,
)
from kdive.providers.external_boot_authority.module_volume_sweep import (
    ModuleVolumeSweepRequestV1,
    ModuleVolumeSweepResponseV1,
)
from kdive.providers.external_boot_authority.protocol import (
    _TAKEOVER_PHASES,
    GENESIS_DIGEST,
    AuthenticatedPeer,
    AuthorityAcknowledgementV1,
    AuthorityCleanupEvidenceContextV1,
    AuthorityCommitContextV1,
    AuthorityConflictResolutionRequestV1,
    AuthorityMutationRequestV1,
    AuthorityObservationV1,
    AuthorityOperation,
    AuthorityPreparationMutationRequestV1,
    AuthorityPreparationResponseV1,
    AuthorityRecoveryObservationContextV1,
    AuthorityRecoveryOrphanDispositionRequestV1,
    AuthorityRecoveryOrphanDispositionResponseV1,
    AuthorityRunningObservationV1,
    AuthorityServiceError,
    AuthorityStrandedObservationRequestV1,
    AuthorityStrandedObservationResponseV1,
    AuthorityTakeoverRequestV1,
    AuthorityTeardownMutationRequestV1,
    AuthorityTeardownProofV1,
    AuthorityTeardownResponseV1,
    JournalConflictReason,
    JournalPhase,
    JournalRecordV1,
    record_digest,
    teardown_proof_digest,
)
from kdive.providers.external_boot_authority.service_preparation import (
    refuse_absent_preparation,
    verify_preparation_history,
)
from kdive.providers.external_boot_authority.service_teardown import (
    interrupted_local_prepare,
    local_teardown_context,
    teardown_proof,
    verified_materialization_receipt,
)
from kdive.providers.external_boot_authority.stranded import (
    StrandedAuthorityFacts,
    StrandedObservationRepository,
    StrandedTarget,
    stranded_composite_state,
)
from kdive.providers.external_boot_authority.teardown import (
    AuthoritySystemTeardownFacts,
    AuthorityTeardownReservationV1,
    AuthorityTeardownSnapshot,
    ProviderRecoveryRefusal,
    SystemTeardownSupersededError,
)
from kdive.providers.system_authority.service import AuthoritySystemService
from kdive.security.secrets.redaction import REDACTION
from kdive.serialization import ServerFaultError

_ERROR_MESSAGE_MAX = 512
# Defence in depth for the fixed refusal text: every URL userinfo is masked.
_URL_USERINFO = re.compile(r"(?<=://)[^/\s]*@")
# ADR-0805: the mutations whose refusal is re-observed for a conflict before it is answered.
_REFUSAL_OBSERVED_OPERATIONS = frozenset(
    {AuthorityOperation.ACTIVATE, AuthorityOperation.RECOVER, AuthorityOperation.RESOLVE_CONFLICT}
)
# ADR-0805, ADR-0814: the bounded categories a provider call's refusal is re-observed under.
_REFUSAL_OBSERVED_CATEGORIES = frozenset({"provider_conflict", "install_failure"})
# The (purpose, operation) pairs that delete recovery objects and so need cleanup evidence.
# read_authorized_remote_module_cleanup_evidence (migration 0145) also admits ("recover",
# "recover"), but a RECOVER of either purpose and a conflict resolution only restore the source
# definition: the module volumes are still present, so they commit directly and the later release
# CLEANUP reaps them and deletes the boot artifacts (#3332, #3414). Migration 0184 removed the
# read's ("resolve-conflict", "resolve-conflict") pair (#3432).
_CLEANUP_EVIDENCE_COMMITS = frozenset(
    {
        ("release", AuthorityOperation.CLEANUP),
        ("teardown", AuthorityOperation.TEARDOWN),
    }
)


class AuthorityMutationAdapter(Protocol):
    async def observe(self, request: AuthorityMutationRequestV1) -> AuthorityObservationV1: ...

    async def commit(
        self, request: AuthorityMutationRequestV1, context: AuthorityCommitContextV1
    ) -> AuthorityObservationV1: ...


@runtime_checkable
class AuthorityStrandedObserver(Protocol):
    async def observe_stranded_absence(
        self, activation_id: UUID, target: StrandedTarget
    ) -> StrandedAuthorityFacts: ...


class ProofBarrierAbort(RuntimeError):
    """The operator failed one paused cleanup finalization (ADR-0787)."""


class AuthorityProofCheckpoint(Protocol):
    """Optional native-only pause boundary around one already-admitted provider commit."""

    async def checkpoint(
        self,
        system_id: UUID,
        run_id: UUID,
        operation: AuthorityOperation,
        checkpoint: Literal["before-provider", "after-provider", "before-finalize"],
    ) -> None: ...


@runtime_checkable
class AuthoritySystemTeardownAdapter(Protocol):
    async def execute_system_teardown(
        self,
        request: AuthorityTeardownMutationRequestV1,
        context: AuthorityCommitContextV1,
        reservation: AuthorityTeardownReservationV1,
    ) -> AuthoritySystemTeardownFacts: ...

    async def observe_system_teardown(
        self, request: AuthorityTeardownMutationRequestV1, context: AuthorityCommitContextV1
    ) -> AuthoritySystemTeardownFacts: ...


@runtime_checkable
class AuthorityMutationFinalizer(Protocol):
    async def finalize(
        self, request: AuthorityMutationRequestV1, context: AuthorityCommitContextV1
    ) -> None: ...


@runtime_checkable
class AuthorityCleanupQuarantineInventory(Protocol):
    async def cleanup_quarantine_inventory(
        self, request: AuthorityMutationRequestV1, context: AuthorityCommitContextV1
    ) -> tuple[RecoveryObjectObservation, ...]: ...


@runtime_checkable
class AuthorityRecoveryObserver(Protocol):
    async def observe_recovery(
        self,
        request: AuthorityMutationRequestV1,
        context: AuthorityRecoveryObservationContextV1,
    ) -> AuthorityObservationV1: ...


@runtime_checkable
class AuthorityRunningObserver(Protocol):
    async def observe_running(
        self, request: AuthorityMutationRequestV1
    ) -> RunningKernelObservation: ...


@runtime_checkable
class AuthorityPreparationAdapter(Protocol):
    async def preparation_receipt(
        self, request: AuthorityPreparationMutationRequestV1
    ) -> ExternalBootPreparationObservation: ...


@runtime_checkable
class RemoteModuleExecutionProbe(Protocol):
    def execution_started(self, request: RemoteModuleVolumePreparationRequestV1) -> bool: ...


@runtime_checkable
class AuthorityPreparationAdopter(Protocol):
    async def adopt_preparation(
        self,
        request: AuthorityPreparationMutationRequestV1,
        predecessor: AuthorityPreparationMutationRequestV1,
        predecessor_receipt_identity: str,
        context: AuthorityCommitContextV1,
    ) -> AuthorityObservationV1: ...


@runtime_checkable
class AuthorityAdapterCloser(Protocol):
    def close(self) -> None: ...


@runtime_checkable
class AuthorityCleanupAdapter(Protocol):
    async def cleanup_subject(self, request: AuthorityMutationRequestV1) -> str: ...

    async def commit_cleanup(
        self,
        request: AuthorityMutationRequestV1,
        context: AuthorityCommitContextV1,
        evidence: AuthorityCleanupEvidenceContextV1,
    ) -> AuthorityObservationV1: ...


class AuthorityRecoveryOrphanResolver(Protocol):
    """Private recovery-object disposition service hosted on an authority lane."""

    def set_serializer(
        self,
        serializer: Callable[
            [
                UUID,
                Callable[[], Awaitable[AuthorityRecoveryOrphanDispositionResponseV1]],
            ],
            Awaitable[AuthorityRecoveryOrphanDispositionResponseV1],
        ],
    ) -> None: ...

    async def resolve_recovery_orphan(
        self, peer: AuthenticatedPeer, request: AuthorityRecoveryOrphanDispositionRequestV1
    ) -> AuthorityRecoveryOrphanDispositionResponseV1: ...


class AuthorityRepository(Protocol):
    async def resolve_allocating(
        self, peer: AuthenticatedPeer, request: AuthorityTakeoverRequestV1
    ) -> AuthorityBinding | None: ...

    async def resolve_current(
        self,
        peer: AuthenticatedPeer,
        request: AuthorityMutationRequestV1,
        acknowledgement_sequence: int,
        acknowledgement_digest: str,
    ) -> AuthorityBinding | None: ...

    async def resolve_current_candidate(
        self, peer: AuthenticatedPeer, request: AuthorityMutationRequestV1
    ) -> AuthorityBinding | None: ...

    async def read_head(self, binding: AuthorityBinding) -> JournalHead | None: ...

    async def acknowledge(
        self,
        peer: AuthenticatedPeer,
        binding: AuthorityBinding,
        request: AuthorityTakeoverRequestV1,
        acknowledgement: AuthorityAcknowledgementV1,
    ) -> AuthorityAcknowledgementV1 | None: ...

    async def advance(
        self,
        binding: AuthorityBinding,
        expected_sequence: int,
        expected_digest: str,
        record: JournalRecordV1,
    ) -> Literal["advanced", "superseded", "conflict"]: ...


@runtime_checkable
class AuthorityPreparationRepository(Protocol):
    async def resolve_current_preparation(
        self,
        peer: AuthenticatedPeer,
        request: AuthorityPreparationMutationRequestV1,
        acknowledgement_sequence: int,
        acknowledgement_digest: str,
    ) -> AuthorityBinding | None: ...

    async def prestop_system_holders(
        self,
        peer: AuthenticatedPeer,
        request: AuthorityPreparationMutationRequestV1,
        acknowledgement_sequence: int,
        acknowledgement_digest: str,
    ) -> PrestopHolders | None: ...


@runtime_checkable
class AuthorityTeardownRepository(Protocol):
    async def resolve_current_teardown(
        self,
        peer: AuthenticatedPeer,
        request: AuthorityTeardownMutationRequestV1,
        acknowledgement_sequence: int,
        acknowledgement_digest: str,
        *,
        include_preparation_commit: bool = False,
    ) -> AuthorityTeardownSnapshot | None: ...


@runtime_checkable
class AuthorityRemoteModuleAttemptRepository(Protocol):
    async def open_remote_module_attempt(
        self,
        peer: AuthenticatedPeer,
        request: AuthorityPreparationMutationRequestV1,
        acknowledgement_sequence: int,
        acknowledgement_digest: str,
    ) -> ModuleAttemptPreparationRequestV1 | None: ...


class ModuleVolumeSweepPort(Protocol):
    """The authority-owned sweep of the authority's own module pool (#3386)."""

    async def sweep(self, request: ModuleVolumeSweepRequestV1) -> ModuleVolumeSweepResponseV1: ...


class RemoteModulePreparationHost(Protocol):
    async def begin(
        self,
        authority: AuthorityPreparationMutationRequestV1,
        preparation: ModuleAttemptPreparationRequestV1,
        budget_seconds: int,
    ) -> RemoteModulePreparationBeginResponseV1: ...

    async def execute(
        self, request: RemoteModuleVolumePreparationRequestV1
    ) -> RemoteModuleTerminalPreparationResponseV1: ...

    async def observe_lifecycle(
        self, request: RemoteModuleLifecycleRequestV1
    ) -> RemoteModuleLifecycleResponseV1 | None: ...

    async def execute_lifecycle(
        self, request: RemoteModuleLifecycleRequestV1
    ) -> RemoteModuleLifecycleResponseV1: ...


@runtime_checkable
class AuthorityCleanupRepository(Protocol):
    async def resolve_cleanup_evidence(
        self,
        peer: AuthenticatedPeer,
        binding: AuthorityBinding,
        request: AuthorityMutationRequestV1,
        acknowledgement_sequence: int,
        acknowledgement_digest: str,
        operation_nonce: str,
    ) -> AuthorityCleanupEvidenceContextV1 | None: ...


@runtime_checkable
class AuthorityCleanupQuarantineRepository(Protocol):
    async def publish_cleanup_quarantine(
        self,
        peer: AuthenticatedPeer,
        binding: AuthorityBinding,
        terminal: JournalRecordV1,
        observations: tuple[RecoveryObjectObservation, ...],
    ) -> None: ...


@runtime_checkable
class AuthorityReleasePhaseRepository(Protocol):
    async def resolve_current_release_phase(
        self,
        peer: AuthenticatedPeer,
        request: AuthorityMutationRequestV1,
        acknowledgement_sequence: int,
        acknowledgement_digest: str,
    ) -> AuthorityBinding | None: ...


@dataclass(slots=True)
class AuthorityServiceMetrics:
    """Bounded in-process observations; composition may export these values."""

    rejections: dict[tuple[str, str, str], int]
    recovery_failures: dict[tuple[str, str], int]
    unresolved: dict[tuple[str, str], int]
    checkpoints: dict[tuple[str, str], int]
    checkpoint_latency: dict[tuple[str, str], tuple[int, float]]
    max_coordinates: int = 256
    registered_coordinates: frozenset[tuple[str, str]] = frozenset()
    _coordinates: set[tuple[str, str]] = field(default_factory=set)

    _OVERFLOW = ("overflow", "overflow")
    _UNTRUSTED = ("untrusted", "unresolved")

    @classmethod
    def empty(
        cls,
        *,
        max_coordinates: int = 256,
        registered_coordinates: frozenset[tuple[str, str]] = frozenset(),
    ) -> AuthorityServiceMetrics:
        if max_coordinates < 1:
            raise ValueError("authority metrics coordinate maximum must be positive")
        if len(registered_coordinates) > max_coordinates:
            raise ValueError("registered authority metrics coordinates exceed maximum")
        return cls(
            {},
            {},
            {},
            {},
            {},
            max_coordinates,
            registered_coordinates,
            set(registered_coordinates),
        )

    def _labels(
        self,
        request: AuthorityTakeoverRequestV1 | AuthorityMutationRequestV1 | JournalRecordV1,
    ) -> tuple[str, str]:
        return self.labels((request.provider_kind, request.authority_instance))

    def labels(self, labels: tuple[str, str]) -> tuple[str, str]:
        if labels in {self._UNTRUSTED, self._OVERFLOW}:
            return labels
        if labels in self._coordinates:
            return labels
        if len(self._coordinates) >= self.max_coordinates:
            return self._OVERFLOW
        self._coordinates.add(labels)
        return labels

    def _key(self, key: tuple[str, ...]) -> tuple[str, ...]:
        overflow = (*self._OVERFLOW, *("overflow" for _ in key[2:]))
        if key[:2] == self._OVERFLOW:
            return overflow
        return key

    def reject_labels(self, labels: tuple[str, str], category: str) -> tuple[str, str]:
        bounded = self.labels(labels)
        key = cast(tuple[str, str, str], self._key((*bounded, category)))
        self.rejections[key] = self.rejections.get(key, 0) + 1
        return key[:2]

    def reject(
        self,
        request: AuthorityTakeoverRequestV1 | AuthorityMutationRequestV1 | JournalRecordV1,
        category: str,
    ) -> None:
        self.reject_labels((request.provider_kind, request.authority_instance), category)

    def recovery_failed_labels(self, labels: tuple[str, str]) -> tuple[str, str]:
        key = cast(tuple[str, str], self._key(self.labels(labels)))
        self.recovery_failures[key] = self.recovery_failures.get(key, 0) + 1
        return key

    def record_checkpoint(self, request: JournalRecordV1, elapsed: float) -> None:
        key = cast(tuple[str, str], self._key(self._labels(request)))
        self.checkpoints[key] = self.checkpoints.get(key, 0) + 1
        key = cast(tuple[str, str], self._key(self._labels(request)))
        count, total = self.checkpoint_latency.get(key, (0, 0.0))
        self.checkpoint_latency[key] = count + 1, total + elapsed

    def set_unresolved(self, labels: tuple[str, str], unresolved: bool) -> None:
        key = self.labels(labels)
        if unresolved:
            self.unresolved[key] = self.unresolved.get(key, 0) + 1 if key == self._OVERFLOW else 1
        elif key in self.unresolved:
            remaining = self.unresolved[key] - 1 if key == self._OVERFLOW else 0
            if remaining:
                self.unresolved[key] = remaining
            else:
                self.unresolved.pop(key)


def _settled_digest(kind: Literal["abandoned", "refused"], operation_identity: str) -> str:
    """The observation identity that marks a PREPARE closed without adopting anything."""
    tag = f"kdive-prepare-{kind}-v1".encode()
    return "sha256:" + hashlib.sha256(tag + b"\0" + operation_identity.encode()).hexdigest()


@dataclass(slots=True)
class _Lane:
    lock: asyncio.Lock
    users: int = 0
    failed: bool = False
    watermark_generation: int = 0
    active: _ActiveOperation | None = None
    journal: FileAuthorityJournal | None = None
    records: list[JournalRecordV1] | None = None


@dataclass(slots=True)
class _ActiveOperation:
    generation: int
    phase: JournalPhase
    done: asyncio.Event
    stop_before_start: bool = False
    completion_binding: AuthorityBinding | None = None
    request: AuthorityPreparationMutationRequestV1 | None = None
    receipt: ModuleAttemptPreparationRequestV1 | None = None


class ExternalBootAuthorityService:
    """Serialize, journal, and independently anchor one mutation lane per System."""

    def __init__(
        self,
        *,
        repository: AuthorityRepository,
        journal_factory: Callable[[UUID], FileAuthorityJournal],
        adapter: AuthorityMutationAdapter,
        remote_module_host: RemoteModulePreparationHost | None = None,
        metrics: AuthorityServiceMetrics | None = None,
        recovery_orphans: AuthorityRecoveryOrphanResolver | None = None,
        proof_checkpoint: AuthorityProofCheckpoint | None = None,
        system_service: AuthoritySystemService | None = None,
        module_volume_sweeper: ModuleVolumeSweepPort | None = None,
        stranded_observations: StrandedObservationRepository | None = None,
    ) -> None:
        self._module_volume_sweeper = module_volume_sweeper
        self._stranded_observations = stranded_observations
        self._repository = repository
        self._journal_factory = journal_factory
        self._adapter = adapter
        self._remote_module_host = remote_module_host
        self.metrics = metrics or AuthorityServiceMetrics.empty()
        self._recovery_orphans = recovery_orphans
        self._proof_checkpoint = proof_checkpoint
        self._system_service = system_service
        self._lanes: dict[UUID, _Lane] = {}
        self._anchors_open = asyncio.Event()
        self._anchors_open.set()
        self._anchors_drained = asyncio.Event()
        self._anchors_drained.set()
        self._anchors_in_flight = 0
        self._completion_tasks: set[asyncio.Task[object]] = set()
        self._accepting = True
        self._closed = False
        self._logger = logging.getLogger(__name__)
        if recovery_orphans is not None:
            recovery_orphans.set_serializer(self._serialize_recovery_orphan)

    @property
    def system_service(self) -> AuthoritySystemService | None:
        """Return the co-hosted activation-free System service, when configured."""
        return self._system_service

    async def close(self) -> None:
        """Stop admission, drain completion-owned mutations, then close the adapter."""
        self._accepting = False
        failure: BaseException | None = None
        while self._completion_tasks:
            pending = asyncio.gather(*tuple(self._completion_tasks), return_exceptions=True)
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError as error:
                if failure is None:
                    failure = error
        try:
            if self._system_service is not None:
                await self._system_service.close()
        except BaseException as error:
            if failure is None:
                failure = error
        try:
            if not self._closed and isinstance(self._adapter, AuthorityAdapterCloser):
                self._adapter.close()
        except BaseException as error:
            if failure is None:
                failure = error
        finally:
            self._closed = True
        if failure is not None:
            raise failure

    @asynccontextmanager
    async def quiesce_anchors(self) -> AsyncGenerator[None]:
        """Hold new anchors and wait out in-flight ones, so every lane file equals its head.

        ADR-0584 amendment (#2899): only the periodic readiness check enters this, once per
        failed check and inside its timeout; it is not reentrant.
        """
        self._anchors_open.clear()
        try:
            await self._anchors_drained.wait()
            yield
        finally:
            self._anchors_open.set()

    def _track_completion(self, task: asyncio.Task[object]) -> None:
        self._completion_tasks.add(task)

        def completed(done: asyncio.Task[object]) -> None:
            self._completion_tasks.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(completed)

    def _lane(self, system_id: UUID) -> _Lane:
        lane = self._lanes.setdefault(system_id, _Lane(asyncio.Lock()))
        lane.users += 1
        return lane

    def _release_lane(self, system_id: UUID, lane: _Lane) -> None:
        lane.users -= 1
        if lane.users == 0 and lane.active is None and self._lanes.get(system_id) is lane:
            self._lanes.pop(system_id)
            if lane.journal is not None:
                lane.journal.close()

    async def _serialize_recovery_orphan(
        self,
        system_id: UUID,
        operation: Callable[[], Awaitable[AuthorityRecoveryOrphanDispositionResponseV1]],
    ) -> AuthorityRecoveryOrphanDispositionResponseV1:
        lane = self._lane(system_id)
        try:
            async with lane.lock:
                return await operation()
        finally:
            self._release_lane(system_id, lane)

    async def resolve_recovery_orphan(
        self, peer: AuthenticatedPeer, request: AuthorityRecoveryOrphanDispositionRequestV1
    ) -> AuthorityRecoveryOrphanDispositionResponseV1:
        """Run a bounded orphan disposition on the same System lane as mutations."""
        if not self._accepting:
            raise AuthorityServiceError("superseded")
        task = asyncio.create_task(self._resolve_recovery_orphan(peer, request))
        self._track_completion(task)
        return await asyncio.shield(task)

    async def _resolve_recovery_orphan(
        self, peer: AuthenticatedPeer, request: AuthorityRecoveryOrphanDispositionRequestV1
    ) -> AuthorityRecoveryOrphanDispositionResponseV1:
        try:
            if self._recovery_orphans is None:
                raise AuthorityServiceError("superseded")
            if peer is None or not isinstance(peer.incarnation_id, UUID | str):
                raise AuthorityServiceError("unauthenticated")
            return await self._recovery_orphans.resolve_recovery_orphan(peer, request)
        except AuthorityServiceError as error:
            if not error.telemetry_recorded:
                labels = self._trusted_labels(None)
                self._logger.warning(
                    "authority recovery orphan rejected",
                    extra={
                        "provider_kind": labels[0],
                        "authority_instance": labels[1],
                        "category": error.category,
                        "reason": error.reason,
                    },
                )
            raise

    def _lane_journal(
        self, system_id: UUID, lane: _Lane
    ) -> tuple[FileAuthorityJournal, list[JournalRecordV1]]:
        if lane.journal is None:
            lane.journal = self._journal_factory(system_id)
            lane.records = list(lane.journal.load())
        assert lane.records is not None
        return lane.journal, lane.records

    @staticmethod
    def _trusted_labels(binding: AuthorityBinding | None) -> tuple[str, str]:
        if binding is None:
            return "untrusted", "unresolved"
        return binding.provider_kind, binding.authority_instance

    def _reject(
        self,
        category: Literal["unauthenticated", "superseded", "journal_conflict"],
        *,
        labels: tuple[str, str] = ("untrusted", "unresolved"),
        reason: JournalConflictReason | None = None,
    ) -> AuthorityServiceError:
        labels = self.metrics.reject_labels(labels, category)
        self._logger.warning(
            "authority request rejected",
            extra={
                "provider_kind": labels[0],
                "authority_instance": labels[1],
                "category": category,
                "reason": reason,
            },
        )
        return AuthorityServiceError(category, reason=reason, telemetry_recorded=True)

    def _ensure_rejection(
        self,
        request: AuthorityTakeoverRequestV1 | AuthorityMutationRequestV1 | JournalRecordV1,
        error: AuthorityServiceError,
    ) -> None:
        if error.telemetry_recorded:
            return
        labels = self.metrics.reject_labels(
            (request.provider_kind, request.authority_instance), error.category
        )
        self._logger.warning(
            "authority request rejected",
            extra={
                "provider_kind": labels[0],
                "authority_instance": labels[1],
                "category": error.category,
                "reason": error.reason,
            },
        )
        error.telemetry_recorded = True

    def _require_peer(
        self,
        peer: AuthenticatedPeer | None,
        request: AuthorityTakeoverRequestV1 | AuthorityMutationRequestV1,
    ) -> AuthenticatedPeer:
        if peer is None or not isinstance(peer.incarnation_id, UUID | str):
            raise self._reject("unauthenticated")
        return peer

    @staticmethod
    def _binding_matches(
        binding: AuthorityBinding,
        request: AuthorityTakeoverRequestV1 | AuthorityMutationRequestV1,
    ) -> bool:
        return (
            binding.authority_id == request.authority_id
            and binding.generation == request.generation
            and binding.system_id == request.system_id
            and binding.activation_id == request.activation_id
            and binding.run_id == request.run_id
            and binding.plan_identity == request.plan_identity
            and binding.purpose == request.purpose
            and binding.operation == request.operation
            and binding.provider_kind == request.provider_kind
            and binding.authority_instance == request.authority_instance
            and binding.operation_identity == request.operation_identity
            and binding.operation_digest == request.operation_digest
        )

    @classmethod
    def _candidate_matches(
        cls,
        binding: AuthorityBinding,
        request: AuthorityMutationRequestV1 | AuthorityPreparationMutationRequestV1,
    ) -> bool:
        """Whether ``binding`` is the current candidate this request runs under.

        A preparation phase runs under its root activate candidate, and a derived release
        RECOVER or CLEANUP under its root release candidate; every other request must equal
        its binding exactly.
        """
        if isinstance(request, AuthorityPreparationMutationRequestV1):
            return cls._root_candidate_matches_preparation(binding, request)
        if (
            binding.operation is AuthorityOperation.RELEASE
            and request.purpose == "release"
            and request.operation in {AuthorityOperation.RECOVER, AuthorityOperation.CLEANUP}
        ):
            return cls._root_candidate_matches_release_phase(binding, request)
        return cls._binding_matches(binding, request)

    @staticmethod
    def _root_candidate_matches_preparation(
        binding: AuthorityBinding, request: AuthorityPreparationMutationRequestV1
    ) -> bool:
        return (
            binding.authority_id == request.authority_id
            and binding.generation == request.generation
            and binding.system_id == request.system_id
            and binding.activation_id == request.activation_id
            and binding.run_id == request.run_id
            and binding.plan_identity == request.plan_identity
            and binding.purpose == request.purpose == "activate"
            and binding.operation is AuthorityOperation.ACTIVATE
            and binding.provider_kind == request.provider_kind
            and binding.authority_instance == request.authority_instance
        )

    @staticmethod
    def _root_candidate_matches_release_phase(
        binding: AuthorityBinding, request: AuthorityMutationRequestV1
    ) -> bool:
        return (
            request.purpose == "release"
            and request.operation in {AuthorityOperation.RECOVER, AuthorityOperation.CLEANUP}
            and binding.authority_id == request.authority_id
            and binding.generation == request.generation
            and binding.system_id == request.system_id
            and binding.activation_id == request.activation_id
            and binding.run_id == request.run_id
            and binding.plan_identity == request.plan_identity
            and binding.purpose == "release"
            and binding.operation is AuthorityOperation.RELEASE
            and binding.provider_kind == request.provider_kind
            and binding.authority_instance == request.authority_instance
        )

    async def _resolve_confirmed(
        self,
        peer: AuthenticatedPeer,
        request: AuthorityMutationRequestV1,
        acknowledgement: JournalRecordV1,
    ) -> AuthorityBinding | None:
        if isinstance(request, AuthorityPreparationMutationRequestV1):
            if not isinstance(self._repository, AuthorityPreparationRepository):
                return None
            return await self._repository.resolve_current_preparation(
                peer,
                request,
                acknowledgement.sequence,
                record_digest(acknowledgement),
            )
        if (
            acknowledgement.operation is AuthorityOperation.RELEASE
            and request.purpose == "release"
            and request.operation in {AuthorityOperation.RECOVER, AuthorityOperation.CLEANUP}
        ):
            if not isinstance(self._repository, AuthorityReleasePhaseRepository):
                return None
            return await self._repository.resolve_current_release_phase(
                peer,
                request,
                acknowledgement.sequence,
                record_digest(acknowledgement),
            )
        return await self._repository.resolve_current(
            peer,
            request,
            acknowledgement.sequence,
            record_digest(acknowledgement),
        )

    @staticmethod
    def _operation_matches(
        record: JournalRecordV1,
        request: AuthorityMutationRequestV1 | AuthorityPreparationMutationRequestV1,
    ) -> bool:
        """Match immutable operation facts while allowing a successor authority generation."""
        return (
            record.system_id == request.system_id
            and record.activation_id == request.activation_id
            and record.run_id == request.run_id
            and record.plan_identity == request.plan_identity
            and record.purpose == request.purpose
            and record.operation == request.operation
            and record.provider_kind == request.provider_kind
            and record.authority_instance == request.authority_instance
            and record.operation_identity == request.operation_identity
            and record.operation_digest == request.operation_digest
            and record.local_timing == getattr(request, "local_timing", None)
        )

    @staticmethod
    def _prior_release_terminals(
        records: list[JournalRecordV1], request: AuthorityMutationRequestV1
    ) -> list[JournalRecordV1]:
        """Earlier generations' terminal records of this release phase, oldest first."""
        return [
            record
            for record in records
            if record.phase is JournalPhase.TERMINAL
            and record.operation == request.operation
            and record.activation_id == request.activation_id
            and record.generation < request.generation
        ]

    @classmethod
    def _proven_cleanup_context(
        cls, request: AuthorityMutationRequestV1, records: list[JournalRecordV1]
    ) -> AuthorityCommitContextV1:
        """Return the proof a release phase's provider receipt holds (ADR-0787).

        A release adopted from an earlier generation ran no commit of its own, so its receipt
        holds the proof of the oldest adopted operation, the one that ran: a retry that adopted
        it and was itself interrupted leaves a later terminal (#3416, #3434).
        """
        terminals = (
            cls._prior_release_terminals(records, request)
            if request.purpose == "release"
            and request.operation in {AuthorityOperation.RECOVER, AuthorityOperation.CLEANUP}
            else []
        )
        proven_identity = (
            terminals[0].operation_identity if terminals else request.operation_identity
        )
        started = next(
            (
                record
                for record in reversed(records)
                if record.operation_identity == proven_identity
                and record.phase is JournalPhase.MUTATION_STARTED
            ),
            None,
        )
        if started is None:
            raise AuthorityServiceError("journal_conflict", reason="mutation_started_missing")
        return AuthorityCommitContextV1.for_record(started)

    async def _finalize_adapter(
        self,
        request: AuthorityMutationRequestV1,
        records: list[JournalRecordV1],
    ) -> None:
        if isinstance(request, AuthorityTeardownMutationRequestV1):
            return
        if not isinstance(self._adapter, AuthorityMutationFinalizer):
            return
        context = self._proven_cleanup_context(request, records)
        if self._proof_checkpoint is not None:
            # Only an operator abort is a finalize failure; a shutdown propagates unmapped and so
            # never publishes a quarantine (ADR-0787).
            try:
                await self._proof_checkpoint.checkpoint(
                    request.system_id, request.run_id, request.operation, "before-finalize"
                )
            except ProofBarrierAbort as error:
                raise self._provider_error(request, error) from None
        try:
            await self._adapter.finalize(request, context)
        except AuthorityServiceError:
            raise
        except Exception as error:
            raise self._provider_error(request, error) from None

    async def _publish_cleanup_quarantine(
        self,
        peer: AuthenticatedPeer,
        binding: AuthorityBinding,
        request: AuthorityMutationRequestV1,
        terminal: JournalRecordV1,
        records: list[JournalRecordV1],
    ) -> None:
        """Publish only a receipt re-opened by the trusted private provider boundary."""
        if not (
            isinstance(self._adapter, AuthorityCleanupQuarantineInventory)
            and isinstance(self._repository, AuthorityCleanupQuarantineRepository)
        ):
            return
        observations = await self._adapter.cleanup_quarantine_inventory(
            request, self._proven_cleanup_context(request, records)
        )
        if observations:
            await self._repository.publish_cleanup_quarantine(peer, binding, terminal, observations)

    async def _recover(
        self,
        binding: AuthorityBinding,
        journal: FileAuthorityJournal,
        records: list[JournalRecordV1] | None = None,
    ) -> list[JournalRecordV1]:
        if records is None:
            records = list(journal.load())
        head = await self._repository.read_head(binding)
        if head is None:
            if records:
                raise AuthorityServiceError(
                    "journal_conflict", reason="head_absent_records_present"
                )
            return records
        if not records:
            raise AuthorityServiceError("journal_conflict", reason="head_present_records_empty")
        last = records[-1]
        if not head.matches_record(last):
            raise AuthorityServiceError("journal_conflict", reason="head_mismatch_recover")
        return records

    async def _require_current_observation_head(
        self, binding: AuthorityBinding, records: list[JournalRecordV1]
    ) -> None:
        """Refuse an observation unless its local journal ends at the trusted exact head.

        Unlike mutation recovery, this only compares durable facts.  An observation must not
        repair, append, or truncate local history merely to make a provider read admissible.
        """
        if not records:
            raise AuthorityServiceError("journal_conflict", reason="observe_records_empty")
        head = await self._repository.read_head(binding)
        last = records[-1]
        if (
            head is None
            or head.authority_instance != binding.authority_instance
            or head.system_id != binding.system_id
            or head.sequence != last.sequence
            or head.digest != record_digest(last)
            or head.phase is not last.phase
            or head.authority_id != last.authority_id
            or head.generation != last.generation
            or head.operation_identity != last.operation_identity
        ):
            raise AuthorityServiceError("journal_conflict", reason="head_mismatch_observe")

    async def _anchor(
        self,
        binding: AuthorityBinding,
        journal: FileAuthorityJournal,
        records: list[JournalRecordV1],
        record: JournalRecordV1,
    ) -> list[JournalRecordV1]:
        while not self._anchors_open.is_set():
            await self._anchors_open.wait()
        self._anchors_in_flight += 1
        self._anchors_drained.clear()
        try:
            return await self._anchor_record(binding, journal, records, record)
        finally:
            self._anchors_in_flight -= 1
            if self._anchors_in_flight == 0:
                self._anchors_drained.set()

    async def _anchor_record(
        self,
        binding: AuthorityBinding,
        journal: FileAuthorityJournal,
        records: list[JournalRecordV1],
        record: JournalRecordV1,
    ) -> list[JournalRecordV1]:
        started = time.perf_counter()
        journal.append(record)
        status = await self._repository.advance(
            binding,
            records[-1].sequence if records else 0,
            record_digest(records[-1]) if records else GENESIS_DIGEST,
            record,
        )
        if status != "advanced":
            # ADR-0584 amendment (#2793): a definitive refusal means the head never accepted the
            # record, so it is retracted; a failed retraction leaves it for the startup path.
            lane = {"system_id": str(record.system_id), "sequence": record.sequence}
            try:
                journal.retract(record)
            except (OSError, ValueError) as error:
                self._logger.warning(
                    "authority journal retraction failed: %s", type(error).__qualname__, extra=lane
                )
            else:
                self._logger.warning(
                    "authority journal retracted a refused record",
                    extra=lane | {"digest": record_digest(record)},
                )
            raise self._reject(
                "superseded" if status == "superseded" else "journal_conflict",
                labels=self._trusted_labels(binding),
                reason=None if status == "superseded" else "checkpoint_refused",
            )
        self.metrics.record_checkpoint(record, time.perf_counter() - started)
        records.append(record)
        return records

    async def _prestop_refusal(
        self,
        authenticated: AuthenticatedPeer,
        request: AuthorityMutationRequestV1 | AuthorityPreparationMutationRequestV1,
        acknowledgement: JournalRecordV1,
    ) -> AuthorityServiceError | None:
        """ADR-0583: refuse a PREPARE while a session or another job holds the System.

        Read through core's authority-bound snapshot immediately before the first stop. A held
        System is ``system_held``; an unreadable answer is a ``provider_conflict`` (retried),
        because neither may mutate the provider. The read and the stop are not one atomic step:
        an attach that commits between them is not seen.
        """
        if not isinstance(request, AuthorityPreparationMutationRequestV1):
            return None
        if request.operation is not AuthorityOperation.PREPARE:
            return None
        if not isinstance(self._repository, AuthorityPreparationRepository):
            return AuthorityServiceError("provider_conflict")
        try:
            holders = await self._repository.prestop_system_holders(
                authenticated, request, acknowledgement.sequence, record_digest(acknowledgement)
            )
        except Exception as error:  # noqa: BLE001 - an unreadable answer must refuse, not raise
            return self._provider_error(request, error)
        if holders is None:
            return AuthorityServiceError("superseded")
        if holders != "clear":
            return AuthorityServiceError("system_held")
        return None

    def _provider_error(
        self,
        request: AuthorityMutationRequestV1 | AuthorityPreparationMutationRequestV1,
        error: Exception | None = None,
    ) -> AuthorityServiceError:
        labels = self.metrics.reject_labels(
            (request.provider_kind, request.authority_instance), "provider_conflict"
        )
        extra = {
            "provider_kind": labels[0],
            "authority_instance": labels[1],
            "category": "provider_conflict",
        }
        # ADR-0707: the type is always logged; only a kdive-raised refusal's fixed text is,
        # because adapter and foreign exception text is provider output (ADR-0584).
        if error is None:
            self._logger.warning("authority provider boundary failed", extra=extra)
        elif isinstance(error, ProviderRecoveryRefusal):
            message = _URL_USERINFO.sub(f"{REDACTION}@", str(error))[:_ERROR_MESSAGE_MAX]
            self._logger.warning(
                "authority provider boundary failed: %s: %s",
                type(error).__qualname__,
                message,
                extra=extra,
            )
        else:
            self._logger.warning(
                "authority provider boundary failed: %s", type(error).__qualname__, extra=extra
            )
        return AuthorityServiceError("provider_conflict", telemetry_recorded=True)

    async def _answer_refusal(  # noqa: PLR0913 - the mutation path's own context, passed through
        self,
        authenticated: AuthenticatedPeer,
        lane: _Lane,
        active: _ActiveOperation,
        binding: AuthorityBinding,
        journal: FileAuthorityJournal,
        records: list[JournalRecordV1],
        request: AuthorityMutationRequestV1,
        refusal: AuthorityServiceError,
    ) -> AuthorityObservationV1:
        """Answer a refused provider call with the conflict its state proves (ADR-0805).

        Only an activate, recover or resolve-conflict refusal whose fresh observation is a third or
        unowned state is journaled terminal and answered with that observation. Anything else —
        including ``mixed``, which durable phase evidence may still resume — leaves the operation
        at ``mutation-started`` and keeps the ADR-0714 retry, exactly as before.
        """
        if request.operation not in _REFUSAL_OBSERVED_OPERATIONS:
            raise refusal
        try:
            observation = await self._adapter.observe(request)
        except Exception:  # noqa: BLE001 - an unobservable refusal stays the refusal it was
            raise refusal from None
        if observation.category != "conflict":
            raise refusal
        async with lane.lock:
            # A takeover during the unlocked observe moves the completion binding (ADR-0584).
            binding = active.completion_binding or binding
            for phase, changes in (
                (JournalPhase.PROVIDER_RETURNED, {}),
                (JournalPhase.OBSERVED, {"observation": observation}),
                (JournalPhase.TERMINAL, {"observation": observation, "outcome": "conflict"}),
            ):
                records = await self._anchor(
                    binding,
                    journal,
                    records,
                    self._build_journal_record(request, records, phase, **changes),
                )
            try:
                await self._finalize_adapter(request, records)
            except AuthorityServiceError:
                await self._publish_cleanup_quarantine(
                    authenticated, binding, request, records[-1], records
                )
                raise
        return observation

    async def _head_still_anchors(
        self, binding: AuthorityBinding, context: AuthorityCommitContextV1
    ) -> bool:
        """Return whether the anchored record is still this operation's trusted head.

        ``advance`` reports what the repository accepted, not what it still holds, and the
        provider call happens outside the lane lock. What this catches is a trusted head that
        stopped matching the record under *this* operation identity: a second authority
        instance sharing the identity, or a head row that changed after ``advance`` returned.

        Scoped to the operation identity on purpose, and it does **not** catch the
        concurrent-takeover window. ``acknowledge_takeover`` anchors its supersession and
        watermark records under a *different* operation identity before awaiting
        ``active.done``, so the lane head legitimately moves past an in-flight mutation;
        comparing against the bare head would reject the overlap ADR-0584 designs for and
        defeat the ``completion_binding`` path that lets the in-flight commit finish.
        """
        head = await self._repository.read_head(binding)
        if head is None:
            return False
        if head.operation_identity != context.operation_identity:
            return True
        return (
            head.sequence == context.journal_sequence
            and head.digest == context.journal_digest
            and head.phase is JournalPhase.MUTATION_STARTED
        )

    async def readiness(
        self, peer: AuthenticatedPeer | None, request: AuthorityTakeoverRequestV1
    ) -> bool:
        """Return true only when local bytes exactly equal the scoped trusted head."""
        journal: FileAuthorityJournal | None = None
        trusted_labels = self._trusted_labels(None)
        try:
            authenticated = self._require_peer(peer, request)
            binding = await self._repository.resolve_allocating(authenticated, request)
            if binding is None or not self._binding_matches(binding, request):
                return False
            trusted_labels = self._trusted_labels(binding)
            journal = self._journal_factory(request.system_id)
            records = await self._recover(binding, journal)
        except (AuthorityServiceError, OSError, ValueError, ServerFaultError) as error:
            self.metrics.recovery_failed_labels(trusted_labels)
            # Other errors log their class name alone: OSError/ValueError text can carry
            # paths or payload fragments.
            category, reason = (
                (error.category, error.reason)
                if isinstance(error, AuthorityServiceError)
                else (type(error).__name__, None)
            )
            self._logger.warning(
                "authority recovery rejected",
                extra={"category": category, "reason": reason},
            )
            return False
        finally:
            if journal is not None:
                journal.close()
        phases_by_operation = {record.operation_identity: record.phase for record in records}
        return not any(
            phase
            in {
                JournalPhase.ADMITTED,
                JournalPhase.MUTATION_STARTED,
                JournalPhase.PROVIDER_RETURNED,
                JournalPhase.OBSERVED,
            }
            for phase in phases_by_operation.values()
        )

    @staticmethod
    def _build_journal_record(
        request: AuthorityTakeoverRequestV1 | AuthorityMutationRequestV1,
        records: list[JournalRecordV1],
        phase: JournalPhase,
        **changes: object,
    ) -> JournalRecordV1:
        values = request.model_dump(mode="json", by_alias=True) | {
            "sequence": len(records) + 1,
            "previous_digest": record_digest(records[-1]) if records else GENESIS_DIGEST,
            "phase": phase,
            "attempt_id": getattr(request, "attempt_id", request.authority_id),
        }
        values.pop("plan", None)
        values.pop("expected_observed_composite", None)
        if isinstance(request, AuthorityTeardownMutationRequestV1):
            values["schema"] = "external-boot-authority-v1"
        elif not isinstance(request, AuthorityTakeoverRequestV1):
            values |= {
                "expected_source_identity": request.expected_source_identity,
                "intended_target_identity": request.intended_target_identity,
                "recovery_objects": request.recovery_objects,
            }
        values.update(changes)
        return JournalRecordV1.model_validate(values)

    @staticmethod
    def _mutation_from_record(
        record: JournalRecordV1, binding: AuthorityBinding
    ) -> AuthorityMutationRequestV1:
        values: dict[str, object] = dict(
            authority_id=record.authority_id,
            generation=record.generation,
            system_id=record.system_id,
            activation_id=record.activation_id,
            run_id=record.run_id,
            plan_identity=record.plan_identity,
            purpose=record.purpose,
            provider_kind=record.provider_kind,
            authority_instance=record.authority_instance,
            operation_identity=record.operation_identity,
            operation_digest=record.operation_digest,
            operation=record.operation,
            attempt_id=record.attempt_id,
            expected_source_identity=record.expected_source_identity or "",
            intended_target_identity=record.intended_target_identity or "",
            recovery_objects=record.recovery_objects,
        )
        if (
            record.operation is AuthorityOperation.TEARDOWN
            and record.expected_source_identity is None
            and record.intended_target_identity is None
            and not record.recovery_objects
        ):
            for name in (
                "expected_source_identity",
                "intended_target_identity",
                "recovery_objects",
            ):
                values.pop(name)
            return cast(
                AuthorityMutationRequestV1,
                AuthorityTeardownMutationRequestV1.model_validate(values),
            )
        if record.operation in {AuthorityOperation.MATERIALIZE, AuthorityOperation.PREPARE}:
            if binding.preparation_plan is None:
                raise AuthorityServiceError("journal_conflict", reason="preparation_plan_missing")
            plan = binding.preparation_plan
            if (
                plan.identity != record.plan_identity
                or plan.ownership.system_id != str(record.system_id)
                or plan.ownership.run_id != str(record.run_id)
            ):
                raise AuthorityServiceError("journal_conflict", reason="suspended_state_mismatch")
            values["plan"] = plan
            return cast(
                AuthorityMutationRequestV1,
                AuthorityPreparationMutationRequestV1.model_validate(values),
            )
        return AuthorityMutationRequestV1.model_validate(
            values | {"local_timing": record.local_timing}
        )

    async def _recover_suspended(
        self,
        binding: AuthorityBinding,
        journal: FileAuthorityJournal,
        records: list[JournalRecordV1],
        prior: JournalRecordV1,
        suspended: object,
    ) -> list[JournalRecordV1]:
        from kdive.db.external_boot_authority_journal import SuspendedOperation

        ownership = (
            "sha256:"
            + hashlib.sha256(
                json.dumps(
                    [item.model_dump(mode="json") for item in prior.recovery_objects],
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
        )
        if not isinstance(suspended, SuspendedOperation) or (
            suspended.authority_id != prior.authority_id
            or suspended.generation != prior.generation
            or suspended.system_id != prior.system_id
            or suspended.activation_id != prior.activation_id
            or suspended.run_id != prior.run_id
            or suspended.plan_identity != prior.plan_identity
            or suspended.operation_identity != prior.operation_identity
            or suspended.attempt_id != prior.attempt_id
            or suspended.purpose != prior.purpose
            or suspended.operation != prior.operation
            or suspended.provider_kind != prior.provider_kind
            or suspended.authority_instance != prior.authority_instance
            or suspended.request_digest != prior.operation_digest
            or suspended.phase != prior.phase.value
            or suspended.source_identity != prior.expected_source_identity
            or suspended.target_identity != prior.intended_target_identity
            or suspended.ownership_digest != ownership
        ):
            raise AuthorityServiceError("journal_conflict", reason="suspended_state_mismatch")
        return await self._finish_recovery(binding, journal, records, prior)

    async def _finish_recovery(
        self,
        binding: AuthorityBinding,
        journal: FileAuthorityJournal,
        records: list[JournalRecordV1],
        prior: JournalRecordV1,
    ) -> list[JournalRecordV1]:
        request = self._mutation_from_record(prior, binding)
        if prior.phase is JournalPhase.ADMITTED:
            terminal = self._build_journal_record(
                request, records, JournalPhase.TERMINAL, outcome="never-began"
            )
            return await self._anchor(binding, journal, records, terminal)
        if prior.phase is JournalPhase.MUTATION_STARTED:
            try:
                observation = await self._recovery_observation(request, prior, records)
            except AuthorityServiceError:
                # Already a bounded category; re-classifying it as provider_conflict would
                # lose a superseded verdict the adapter is entitled to reach.
                raise
            except Exception as error:
                raise self._provider_error(request, error) from None
            records = await self._anchor(
                binding,
                journal,
                records,
                self._build_journal_record(request, records, JournalPhase.PROVIDER_RETURNED),
            )
        elif prior.phase is JournalPhase.PROVIDER_RETURNED:
            try:
                observation = await self._recovery_observation(request, prior, records)
            except AuthorityServiceError:
                # Already a bounded category; re-classifying it as provider_conflict would
                # lose a superseded verdict the adapter is entitled to reach.
                raise
            except Exception as error:
                raise self._provider_error(request, error) from None
        elif prior.phase is JournalPhase.OBSERVED:
            if prior.observation is None:
                raise AuthorityServiceError("journal_conflict", reason="observation_missing")
            observation = prior.observation
        else:
            raise AuthorityServiceError("journal_conflict", reason="phase_not_replayable")
        if prior.phase is not JournalPhase.OBSERVED:
            records = await self._anchor(
                binding,
                journal,
                records,
                self._build_journal_record(
                    request, records, JournalPhase.OBSERVED, observation=observation
                ),
            )
        if binding.purpose == "activate" and isinstance(
            request, AuthorityPreparationMutationRequestV1
        ):
            # Keep the observed phase suspended for the next authorized teardown.
            refuse_absent_preparation(prior, observation)
        outcome = (
            observation.category
            if observation.category in {"absent", "source", "target", "conflict"}
            else "conflict"
        )
        return await self._anchor(
            binding,
            journal,
            records,
            self._build_journal_record(
                request,
                records,
                JournalPhase.TERMINAL,
                observation=observation,
                outcome=outcome,
            ),
        )

    async def _recovery_observation(
        self,
        request: AuthorityMutationRequestV1,
        record: JournalRecordV1,
        records: list[JournalRecordV1],
    ) -> AuthorityObservationV1:
        if isinstance(request, AuthorityTeardownMutationRequestV1):
            # A teardown's attempt id is fixed per operation identity, so earlier generations
            # of the same teardown share it; only the authority generation names this anchor.
            started = next(
                (
                    item
                    for item in records
                    if item.phase is JournalPhase.MUTATION_STARTED
                    and item.operation_identity == record.operation_identity
                    and item.attempt_id == record.attempt_id
                    and item.authority_id == record.authority_id
                    and item.generation == record.generation
                ),
                None,
            )
            if started is None:
                raise AuthorityServiceError(
                    "journal_conflict", reason="replay_mutation_started_missing"
                )
            facts = await self._system_teardown_facts(
                request, AuthorityCommitContextV1.for_record(started)
            )
            return self._teardown_observation(teardown_proof(request, facts))
        if request.operation is AuthorityOperation.TEARDOWN and isinstance(
            self._adapter, AuthorityRecoveryObserver
        ):
            return await self._adapter.observe_recovery(
                request, AuthorityRecoveryObservationContextV1.for_record(record)
            )
        return await self._adapter.observe(request)

    async def acknowledge_takeover(
        self, peer: AuthenticatedPeer | None, request: AuthorityTakeoverRequestV1
    ) -> AuthorityAcknowledgementV1:
        if not self._accepting:
            raise AuthorityServiceError("superseded")
        task = asyncio.create_task(self._acknowledge_takeover(peer, request))
        self._track_completion(task)
        return await asyncio.shield(task)

    async def _acknowledge_takeover(
        self, peer: AuthenticatedPeer | None, request: AuthorityTakeoverRequestV1
    ) -> AuthorityAcknowledgementV1:
        authenticated = self._require_peer(peer, request)
        binding = await self._repository.resolve_allocating(authenticated, request)
        if binding is None or not self._binding_matches(binding, request):
            raise self._reject("superseded", labels=self._trusted_labels(binding))
        lane = self._lane(binding.system_id)
        try:
            return await self._acknowledge_takeover_bound(authenticated, binding, lane, request)
        finally:
            self._release_lane(binding.system_id, lane)

    @staticmethod
    def _acknowledgement_response(
        request: AuthorityTakeoverRequestV1,
        records: list[JournalRecordV1],
        watermark: JournalRecordV1,
        acknowledgement: JournalRecordV1,
    ) -> AuthorityAcknowledgementV1:
        quiescence = json.dumps(
            {
                "authority_instance": request.authority_instance,
                "generation": request.generation,
                "lower_operations": [
                    {
                        "digest": record_digest(record),
                        "outcome": record.outcome,
                        "sequence": record.sequence,
                    }
                    for record in records
                    if record.phase is JournalPhase.TERMINAL
                    and record.generation < request.generation
                ],
                "system_id": str(request.system_id),
                "watermark_digest": record_digest(watermark),
                "watermark_sequence": watermark.sequence,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        return AuthorityAcknowledgementV1(
            authority_id=request.authority_id,
            generation=request.generation,
            system_id=request.system_id,
            journal_sequence=acknowledgement.sequence,
            journal_digest=record_digest(acknowledgement),
            positive_quiescence_digest="sha256:" + hashlib.sha256(quiescence).hexdigest(),
        )

    async def _acknowledge_takeover_bound(
        self,
        authenticated: AuthenticatedPeer,
        binding: AuthorityBinding,
        lane: _Lane,
        request: AuthorityTakeoverRequestV1,
    ) -> AuthorityAcknowledgementV1:
        async with lane.lock:
            if lane.failed:
                raise self._reject(
                    "journal_conflict",
                    labels=self._trusted_labels(binding),
                    reason="lane_failed_takeover",
                )
            confirmed = await self._repository.resolve_allocating(authenticated, request)
            if confirmed is None or confirmed != binding:
                raise self._reject("superseded", labels=self._trusted_labels(binding))
            try:
                journal, records = self._lane_journal(request.system_id, lane)
                records = await self._recover(binding, journal, records)
                acknowledgement = next(
                    (
                        record
                        for record in records
                        if record.phase is JournalPhase.TAKEOVER_ACKNOWLEDGED
                        and record.authority_id == request.authority_id
                        and record.generation == request.generation
                        and record.operation_identity == request.operation_identity
                        and record.operation_digest == request.operation_digest
                    ),
                    None,
                )
                if acknowledgement is not None:
                    trusted = await self._repository.read_head(binding)
                    if trusted is None:
                        raise AuthorityServiceError(
                            "journal_conflict", reason="takeover_head_missing"
                        )
                    watermark = next(
                        (
                            record
                            for record in records
                            if record.sequence == acknowledgement.watermark_sequence
                            and record_digest(record) == acknowledgement.watermark_digest
                        ),
                        None,
                    )
                    if watermark is None:
                        raise AuthorityServiceError(
                            "journal_conflict", reason="ack_watermark_missing"
                        )
                    response = self._acknowledgement_response(
                        request, records[: acknowledgement.sequence], watermark, acknowledgement
                    )
                    projected = await self._repository.acknowledge(
                        authenticated, binding, request, response
                    )
                    if projected is None or projected != response:
                        raise AuthorityServiceError("superseded")
                    return projected
                trusted = await self._repository.read_head(binding)
                watermark: JournalRecordV1 | None = None
                pending = trusted.pending_takeover if trusted is not None else None
                if pending is not None:
                    prior = next(
                        (
                            record
                            for record in records
                            if record.sequence == pending.watermark_sequence
                            and record_digest(record) == pending.watermark_digest
                        ),
                        None,
                    )
                    if prior is None:
                        raise AuthorityServiceError(
                            "journal_conflict", reason="pending_predecessor_missing"
                        )
                    if pending.generation == request.generation:
                        if (
                            pending.authority_id != request.authority_id
                            or pending.operation_identity != request.operation_identity
                            or pending.request_digest != request.operation_digest
                        ):
                            raise AuthorityServiceError("superseded")
                        if prior.phase is JournalPhase.WATERMARK_INSTALLED:
                            watermark = prior
                        elif prior.phase is not JournalPhase.TAKEOVER_SUPERSEDED:
                            raise AuthorityServiceError(
                                "journal_conflict", reason="pending_predecessor_missing"
                            )
                    elif pending.generation >= request.generation:
                        raise AuthorityServiceError("superseded")
                    else:
                        if prior.phase is not JournalPhase.WATERMARK_INSTALLED:
                            raise AuthorityServiceError(
                                "journal_conflict", reason="pending_predecessor_missing"
                            )
                        superseded = self._build_journal_record(
                            request,
                            records,
                            JournalPhase.TAKEOVER_SUPERSEDED,
                            predecessor_generation=pending.generation,
                            watermark_sequence=pending.watermark_sequence,
                            watermark_digest=pending.watermark_digest,
                        )
                        records = await self._anchor(binding, journal, records, superseded)
                if watermark is None:
                    watermark = self._build_journal_record(
                        request, records, JournalPhase.WATERMARK_INSTALLED
                    )
                    records = await self._anchor(binding, journal, records, watermark)
                lane.watermark_generation = request.generation
                active = lane.active
                # Takeover records can share the suspended operation's identity (a System
                # teardown's is fixed per activation); only operation phases say it is unresolved.
                phases_by_operation = {
                    record.operation_identity: record.phase
                    for record in records
                    if record.phase not in _TAKEOVER_PHASES
                }
                unresolved_restart = any(
                    phase
                    in {
                        JournalPhase.ADMITTED,
                        JournalPhase.MUTATION_STARTED,
                        JournalPhase.PROVIDER_RETURNED,
                        JournalPhase.OBSERVED,
                    }
                    for phase in phases_by_operation.values()
                )
                if unresolved_restart and active is None:
                    self.metrics.set_unresolved(
                        (request.provider_kind, request.authority_instance), True
                    )
                    unresolved = next(
                        record
                        for record in reversed(records)
                        if phases_by_operation.get(record.operation_identity) == record.phase
                        and record.phase
                        in {
                            JournalPhase.ADMITTED,
                            JournalPhase.MUTATION_STARTED,
                            JournalPhase.PROVIDER_RETURNED,
                            JournalPhase.OBSERVED,
                        }
                    )
                    trusted_after_watermark = await self._repository.read_head(binding)
                    if trusted_after_watermark is None:
                        raise AuthorityServiceError(
                            "journal_conflict", reason="takeover_head_missing_after_watermark"
                        )
                    if (
                        request.operation is AuthorityOperation.TEARDOWN
                        and unresolved.operation is AuthorityOperation.PREPARE
                    ):
                        confirmed = await self._repository.resolve_allocating(
                            authenticated, request
                        )
                        if confirmed is None or not self._binding_matches(confirmed, request):
                            raise AuthorityServiceError("superseded")
                        binding = confirmed
                        if binding.preparation_plan is not None:
                            verified_materialization_receipt(binding, unresolved, records)
                    records = await self._recover_suspended(
                        binding,
                        journal,
                        records,
                        unresolved,
                        trusted_after_watermark.suspended_operation,
                    )
                if active is not None and active.generation < request.generation:
                    active.completion_binding = binding
                    if active.phase is JournalPhase.ADMITTED:
                        active.stop_before_start = True
                    self.metrics.set_unresolved(
                        (request.provider_kind, request.authority_instance), True
                    )
            except AuthorityServiceError as error:
                self._ensure_rejection(request, error)
                lane.failed = error.category == "journal_conflict"
                raise
            except BaseException:
                lane.failed = True
                raise
        if active is not None and active.generation < request.generation:
            await active.done.wait()
        await asyncio.sleep(0)
        async with lane.lock:
            try:
                if lane.watermark_generation != request.generation:
                    raise AuthorityServiceError("superseded")
                records = await self._recover(binding, journal, records)
                phases = {
                    record.operation_identity: record.phase
                    for record in records
                    if record.phase not in _TAKEOVER_PHASES
                }
                if any(
                    phase
                    in {
                        JournalPhase.ADMITTED,
                        JournalPhase.MUTATION_STARTED,
                        JournalPhase.PROVIDER_RETURNED,
                        JournalPhase.OBSERVED,
                    }
                    for phase in phases.values()
                ):
                    raise AuthorityServiceError("provider_conflict")
                acknowledgement = self._build_journal_record(
                    request,
                    records,
                    JournalPhase.TAKEOVER_ACKNOWLEDGED,
                    watermark_sequence=watermark.sequence,
                    watermark_digest=record_digest(watermark),
                )
                records = await self._anchor(binding, journal, records, acknowledgement)
            except AuthorityServiceError as error:
                self._ensure_rejection(request, error)
                lane.failed = error.category == "journal_conflict"
                raise
            except BaseException:
                lane.failed = True
                raise
            self.metrics.set_unresolved((request.provider_kind, request.authority_instance), False)
            response = self._acknowledgement_response(request, records, watermark, acknowledgement)
            projected = await self._repository.acknowledge(
                authenticated, binding, request, response
            )
            if projected is None or projected != response:
                raise AuthorityServiceError("superseded")
            return projected

    def _preparation_predecessor(
        self,
        request: AuthorityPreparationMutationRequestV1,
        records: list[JournalRecordV1],
    ) -> tuple[AuthorityPreparationMutationRequestV1 | None, str | None]:
        predecessor: AuthorityPreparationMutationRequestV1 | None = None
        predecessor_receipt_identity: str | None = None
        predecessor_record = next(
            (
                record
                for record in reversed(records)
                if record.phase is JournalPhase.TERMINAL
                and record.operation == request.operation
                and record.activation_id == request.activation_id
                and record.generation < request.generation
            ),
            None,
        )
        if predecessor_record is not None:
            if (
                predecessor_record.outcome != "target"
                or predecessor_record.observation is None
                or predecessor_record.observation.category != "target"
            ):
                raise AuthorityServiceError("journal_conflict", reason="predecessor_not_target")
            predecessor_receipt_identity = predecessor_record.observation.composite_state
            predecessor = request.model_copy(
                update={
                    "authority_id": predecessor_record.authority_id,
                    "generation": predecessor_record.generation,
                    "attempt_id": predecessor_record.attempt_id,
                    "operation_identity": predecessor_record.operation_identity,
                    "operation_digest": predecessor_record.operation_digest,
                    "expected_source_identity": predecessor_record.expected_source_identity,
                    "intended_target_identity": predecessor_record.intended_target_identity,
                    "recovery_objects": predecessor_record.recovery_objects,
                }
            )
            if not self._operation_matches(predecessor_record, predecessor):
                raise AuthorityServiceError(
                    "journal_conflict", reason="predecessor_operation_mismatch"
                )
        return predecessor, predecessor_receipt_identity

    def _adopted_release_phase(
        self, request: AuthorityMutationRequestV1, records: list[JournalRecordV1]
    ) -> AuthorityObservationV1 | None:
        adopted_release_phase: AuthorityObservationV1 | None = None
        if request.purpose == "release" and request.operation in {
            AuthorityOperation.RECOVER,
            AuthorityOperation.CLEANUP,
        }:
            prior_release_terminals = self._prior_release_terminals(records, request)
            prior_release_phase = prior_release_terminals[-1] if prior_release_terminals else None
            if prior_release_phase is not None:
                candidate = request.model_copy(
                    update={
                        "authority_id": prior_release_phase.authority_id,
                        "generation": prior_release_phase.generation,
                        "attempt_id": prior_release_phase.attempt_id,
                        "operation_identity": prior_release_phase.operation_identity,
                        "operation_digest": prior_release_phase.operation_digest,
                        "expected_source_identity": prior_release_phase.expected_source_identity,
                        "intended_target_identity": prior_release_phase.intended_target_identity,
                        "recovery_objects": prior_release_phase.recovery_objects,
                    }
                )
                expected_outcome = (
                    "source" if request.operation is AuthorityOperation.RECOVER else "absent"
                )
                if (
                    prior_release_phase.outcome != expected_outcome
                    or prior_release_phase.observation is None
                    or prior_release_phase.observation.category != expected_outcome
                    or not self._operation_matches(prior_release_phase, candidate)
                ):
                    raise AuthorityServiceError("journal_conflict", reason="release_phase_mismatch")
                adopted_release_phase = prior_release_phase.observation
        return adopted_release_phase

    async def execute_mutation(
        self, peer: AuthenticatedPeer | None, request: AuthorityMutationRequestV1
    ) -> AuthorityObservationV1:
        if not self._accepting:
            raise AuthorityServiceError("superseded")
        authenticated = self._require_peer(peer, request)
        trusted = await self._repository.resolve_current_candidate(authenticated, request)
        if trusted is None or not self._candidate_matches(trusted, request):
            raise self._reject("superseded", labels=self._trusted_labels(trusted))
        lane = self._lane(trusted.system_id)

        async def run() -> AuthorityObservationV1:
            active = _ActiveOperation(request.generation, JournalPhase.ADMITTED, asyncio.Event())
            try:
                async with lane.lock:
                    if lane.failed:
                        raise AuthorityServiceError(
                            "journal_conflict", reason="lane_failed_observe"
                        )
                    if lane.active is not None:
                        raise AuthorityServiceError("superseded")
                    journal, records = self._lane_journal(request.system_id, lane)
                    acknowledgements = [
                        record
                        for record in records
                        if record.phase is JournalPhase.TAKEOVER_ACKNOWLEDGED
                        and record.generation == request.generation
                    ]
                    if not acknowledgements:
                        raise AuthorityServiceError("superseded")
                    acknowledgement = acknowledgements[-1]
                    confirmed = await self._resolve_confirmed(
                        authenticated, request, acknowledgement
                    )
                    if confirmed is None or not self._binding_matches(confirmed, request):
                        raise AuthorityServiceError("superseded")
                    binding = confirmed
                    if isinstance(request, AuthorityTeardownMutationRequestV1):
                        # Reject a request whose acknowledged teardown binding cannot be
                        # resolved before creating any journal admission records.
                        await self._teardown_snapshot(authenticated, request, acknowledgement)
                    records = await self._recover(binding, journal, records)
                    if isinstance(request, AuthorityPreparationMutationRequestV1):
                        verify_preparation_history(request, records)
                    phases_by_operation: dict[str, JournalRecordV1] = {}
                    for record in reversed(records):
                        phases_by_operation.setdefault(record.operation_identity, record)
                    prior = phases_by_operation.get(request.operation_identity)
                    if prior is not None and prior.phase is JournalPhase.TERMINAL:
                        if not self._operation_matches(prior, request) or prior.observation is None:
                            raise AuthorityServiceError(
                                "journal_conflict", reason="terminal_replay_mismatch"
                            )
                        try:
                            await self._finalize_adapter(request, records)
                        except AuthorityServiceError:
                            await self._publish_cleanup_quarantine(
                                authenticated, binding, request, prior, records
                            )
                            raise
                        return prior.observation
                    predecessor: AuthorityPreparationMutationRequestV1 | None = None
                    predecessor_receipt_identity: str | None = None
                    if isinstance(request, AuthorityPreparationMutationRequestV1):
                        predecessor, predecessor_receipt_identity = self._preparation_predecessor(
                            request, records
                        )
                    adopted_release_phase = self._adopted_release_phase(request, records)
                    unresolved = next(
                        (
                            record
                            for record in phases_by_operation.values()
                            if record.phase
                            in {
                                JournalPhase.ADMITTED,
                                JournalPhase.MUTATION_STARTED,
                                JournalPhase.PROVIDER_RETURNED,
                                JournalPhase.OBSERVED,
                            }
                        ),
                        None,
                    )
                    if unresolved is not None:
                        head = await self._repository.read_head(binding)
                        if head is None:
                            raise AuthorityServiceError(
                                "journal_conflict", reason="unresolved_head_missing"
                            )
                        if head.suspended_operation is not None:
                            await self._recover_suspended(
                                binding,
                                journal,
                                records,
                                unresolved,
                                head.suspended_operation,
                            )
                        elif (
                            binding.state == "current"
                            and binding.authority_id == unresolved.authority_id
                            and binding.generation == unresolved.generation
                            and binding.system_id == unresolved.system_id
                            and binding.activation_id == unresolved.activation_id
                            and binding.run_id == unresolved.run_id
                            and binding.plan_identity == unresolved.plan_identity
                            and binding.purpose == unresolved.purpose
                            and binding.provider_kind == unresolved.provider_kind
                            and binding.authority_instance == unresolved.authority_instance
                        ):
                            await self._finish_recovery(binding, journal, records, unresolved)
                        else:
                            raise AuthorityServiceError(
                                "journal_conflict", reason="unresolved_binding_mismatch"
                            )
                        raise AuthorityServiceError("provider_conflict")
                    # An adopted predecessor performs no stop, and a refusal here is answered
                    # before any journal record so the same operation can be admitted again.
                    if predecessor is None and (
                        refusal := await self._prestop_refusal(
                            authenticated, request, acknowledgement
                        )
                    ):
                        raise refusal
                    records = await self._anchor(
                        binding,
                        journal,
                        records,
                        self._build_journal_record(request, records, JournalPhase.ADMITTED),
                    )
                    lane.active = active
                await asyncio.sleep(0)
                async with lane.lock:
                    if active.stop_before_start:
                        await self._anchor(
                            binding,
                            journal,
                            records,
                            self._build_journal_record(
                                request,
                                records,
                                JournalPhase.TERMINAL,
                                outcome="never-began",
                            ),
                        )
                        raise AuthorityServiceError("superseded")
                    records = await self._anchor(
                        binding,
                        journal,
                        records,
                        self._build_journal_record(request, records, JournalPhase.MUTATION_STARTED),
                    )
                    active.phase = JournalPhase.MUTATION_STARTED
                    context = AuthorityCommitContextV1.for_record(records[-1])
                rechecked = await self._resolve_confirmed(authenticated, request, acknowledgement)
                if rechecked is None or not self._binding_matches(rechecked, request):
                    raise AuthorityServiceError("superseded")
                # Both refusals here leave the operation unresolved at `mutation-started`,
                # which is the journal's design rather than a gap: `_NEXT_OPERATION_PHASES`
                # allows `mutation-started` to be followed only by `provider-returned`, so a
                # `terminal`/`never-began` record is not a legal successor. Once the anchor is
                # written, ADR-0584 treats the mutation as possibly-begun.
                #
                # The two refusals then differ, and only the first is self-healing. A
                # `superseded` recheck failure is settled by the observation cycle
                # `_finish_recovery` runs on the next admission. A `journal_conflict` from the
                # head check is not: it means the trusted head already disagrees with the
                # record this service anchored under the same operation identity, so
                # `_recover` and `_anchor`'s compare-and-set both keep failing against that
                # head and the lane answers `journal_conflict` until a takeover or an operator
                # reconciles it. That is the correct visible answer for a head the service
                # cannot reconcile, not a state it should paper over.
                if not await self._head_still_anchors(binding, context):
                    raise AuthorityServiceError("journal_conflict", reason="head_unanchored_commit")
                if isinstance(request, AuthorityConflictResolutionRequestV1):
                    observed = await self._adapter.observe(request)
                    if (
                        observed.category == "unreadable"
                        or observed.composite_state != request.expected_observed_composite
                    ):
                        raise AuthorityServiceError("superseded")
                in_provider = False
                try:
                    if self._proof_checkpoint is not None and adopted_release_phase is None:
                        await self._proof_checkpoint.checkpoint(
                            request.system_id,
                            request.run_id,
                            request.operation,
                            "before-provider",
                        )
                    in_provider = adopted_release_phase is None
                    if predecessor is not None:
                        if not isinstance(self._adapter, AuthorityPreparationAdopter):
                            raise AuthorityServiceError("provider_conflict")
                        await self._adapter.adopt_preparation(
                            cast(AuthorityPreparationMutationRequestV1, request),
                            predecessor,
                            cast(str, predecessor_receipt_identity),
                            context,
                        )
                    elif isinstance(request, AuthorityTeardownMutationRequestV1):
                        if not isinstance(self._adapter, AuthoritySystemTeardownAdapter):
                            raise AuthorityServiceError("provider_conflict")
                        prepare = interrupted_local_prepare(request, records)
                        teardown_snapshot = await self._teardown_snapshot(
                            authenticated,
                            request,
                            acknowledgement,
                            include_preparation_commit=prepare is not None,
                        )
                        await self._adapter.execute_system_teardown(
                            request,
                            local_teardown_context(
                                context, prepare, records, teardown_snapshot.binding
                            ),
                            teardown_snapshot.reservation,
                        )
                    elif adopted_release_phase is None:
                        if (
                            request.purpose,
                            request.operation,
                        ) in _CLEANUP_EVIDENCE_COMMITS and isinstance(
                            self._adapter, AuthorityCleanupAdapter
                        ):
                            if not isinstance(self._repository, AuthorityCleanupRepository):
                                raise AuthorityServiceError("provider_conflict")
                            nonce = await self._adapter.cleanup_subject(request)
                            evidence = await self._repository.resolve_cleanup_evidence(
                                authenticated,
                                rechecked,
                                request,
                                acknowledgement.sequence,
                                record_digest(acknowledgement),
                                nonce,
                            )
                            if evidence is None:
                                raise AuthorityServiceError("provider_conflict")
                            await self._adapter.commit_cleanup(request, context, evidence)
                        else:
                            await self._adapter.commit(request, context)
                    in_provider = False
                    if self._proof_checkpoint is not None and adopted_release_phase is None:
                        await self._proof_checkpoint.checkpoint(
                            request.system_id,
                            request.run_id,
                            request.operation,
                            "after-provider",
                        )
                except AuthorityServiceError as error:
                    # Already a bounded category; re-classifying it as provider_conflict would
                    # lose a superseded verdict the adapter is entitled to reach.
                    if not in_provider or error.category not in _REFUSAL_OBSERVED_CATEGORIES:
                        raise
                    refusal = error
                except Exception as error:
                    refusal = self._provider_error(request, error)
                    if not in_provider:
                        raise refusal from None
                else:
                    refusal = None
                if refusal is not None:
                    return await self._answer_refusal(
                        authenticated,
                        lane,
                        active,
                        binding,
                        journal,
                        records,
                        request,
                        refusal,
                    )
                async with lane.lock:
                    completion_binding = active.completion_binding or binding
                    records = await self._anchor(
                        completion_binding,
                        journal,
                        records,
                        self._build_journal_record(
                            request, records, JournalPhase.PROVIDER_RETURNED
                        ),
                    )
                try:
                    if (
                        isinstance(request, AuthorityTeardownMutationRequestV1)
                        and teardown_snapshot is not None
                    ):
                        observation = self._teardown_observation(
                            teardown_proof(
                                request,
                                await self._system_teardown_facts(request, context),
                            )
                        )
                    elif adopted_release_phase is not None:
                        observation = adopted_release_phase
                    else:
                        observation = await self._adapter.observe(request)
                except AuthorityServiceError:
                    # Already a bounded category; re-classifying it as provider_conflict would
                    # lose a superseded verdict the adapter is entitled to reach.
                    raise
                except Exception as error:
                    raise self._provider_error(request, error) from None
                async with lane.lock:
                    completion_binding = active.completion_binding or binding
                    records = await self._anchor(
                        completion_binding,
                        journal,
                        records,
                        self._build_journal_record(
                            request, records, JournalPhase.OBSERVED, observation=observation
                        ),
                    )
                    if completion_binding.purpose == "activate" and isinstance(
                        request, AuthorityPreparationMutationRequestV1
                    ):
                        refuse_absent_preparation(records[-1], observation)
                    outcome = (
                        observation.category
                        if observation.category in {"absent", "source", "target", "conflict"}
                        else "conflict"
                    )
                    records = await self._anchor(
                        completion_binding,
                        journal,
                        records,
                        self._build_journal_record(
                            request,
                            records,
                            JournalPhase.TERMINAL,
                            observation=observation,
                            outcome=outcome,
                        ),
                    )
                    try:
                        await self._finalize_adapter(request, records)
                    except AuthorityServiceError:
                        await self._publish_cleanup_quarantine(
                            authenticated, completion_binding, request, records[-1], records
                        )
                        raise
                    return observation
            finally:
                active.done.set()
                if lane.active is active:
                    lane.active = None
                self._release_lane(trusted.system_id, lane)

        if not self._accepting:
            self._release_lane(trusted.system_id, lane)
            raise AuthorityServiceError("superseded")
        task = asyncio.create_task(run())
        self._track_completion(task)
        try:
            return await asyncio.shield(task)
        except AuthorityServiceError as error:
            self._ensure_rejection(request, error)
            raise

    async def sweep_module_volumes(
        self, peer: AuthenticatedPeer | None, request: ModuleVolumeSweepRequestV1
    ) -> ModuleVolumeSweepResponseV1:
        """Sweep the authority's own module pool for an authenticated peer (#3386)."""
        if peer is None or self._module_volume_sweeper is None:
            raise AuthorityServiceError("provider_conflict")
        return await self._module_volume_sweeper.sweep(request)

    async def open_remote_module_attempt(
        self,
        peer: AuthenticatedPeer | None,
        begin: RemoteModulePreparationBeginRequestV1,
    ) -> RemoteModulePreparationBeginResponseV1:
        """Anchor exact PREPARE before opening its authority-only remote attempt receipt."""
        request = begin.authority
        if request.operation is not AuthorityOperation.PREPARE:
            raise AuthorityServiceError("superseded")
        mutation = cast(AuthorityMutationRequestV1, request)
        if not isinstance(self._repository, AuthorityRemoteModuleAttemptRepository):
            raise AuthorityServiceError("provider_conflict")
        if self._remote_module_host is None:
            raise AuthorityServiceError("provider_conflict")
        authenticated = self._require_peer(peer, mutation)
        trusted = await self._repository.resolve_current_candidate(authenticated, mutation)
        if trusted is None or not self._root_candidate_matches_preparation(trusted, request):
            raise self._reject("superseded", labels=self._trusted_labels(trusted))
        lane = self._lane(trusted.system_id)
        anchored_here = False
        try:
            async with lane.lock:
                if lane.failed:
                    raise AuthorityServiceError("journal_conflict", reason="lane_failed_mutation")
                journal, records = self._lane_journal(request.system_id, lane)
                acknowledgements = [
                    record
                    for record in records
                    if record.phase is JournalPhase.TAKEOVER_ACKNOWLEDGED
                    and record.generation == request.generation
                ]
                if not acknowledgements:
                    raise AuthorityServiceError("superseded")
                acknowledgement = acknowledgements[-1]
                binding = await self._resolve_confirmed(authenticated, mutation, acknowledgement)
                if binding is None or not self._binding_matches(binding, mutation):
                    raise AuthorityServiceError("superseded")
                records = await self._recover(binding, journal, records)
                verify_preparation_history(request, records)
                latest = next(
                    (
                        record
                        for record in reversed(records)
                        if record.operation_identity == request.operation_identity
                    ),
                    None,
                )
                if latest is not None:
                    if (
                        latest.phase is not JournalPhase.MUTATION_STARTED
                        or not self._operation_matches(latest, mutation)
                    ):
                        raise AuthorityServiceError(
                            "journal_conflict", reason="latest_not_mutation_started"
                        )
                else:
                    if lane.active is not None:
                        raise AuthorityServiceError("superseded")
                    latest_by_operation: dict[str, JournalRecordV1] = {}
                    for record in reversed(records):
                        latest_by_operation.setdefault(record.operation_identity, record)
                    unresolved = next(
                        (
                            record
                            for record in latest_by_operation.values()
                            if record.phase
                            in {
                                JournalPhase.ADMITTED,
                                JournalPhase.MUTATION_STARTED,
                                JournalPhase.PROVIDER_RETURNED,
                                JournalPhase.OBSERVED,
                            }
                        ),
                        None,
                    )
                    if unresolved is not None:
                        raise AuthorityServiceError("provider_conflict")
                    if refusal := await self._prestop_refusal(
                        authenticated, request, acknowledgement
                    ):
                        raise refusal
                    records = await self._anchor(
                        binding,
                        journal,
                        records,
                        self._build_journal_record(mutation, records, JournalPhase.ADMITTED),
                    )
                    records = await self._anchor(
                        binding,
                        journal,
                        records,
                        self._build_journal_record(
                            mutation, records, JournalPhase.MUTATION_STARTED
                        ),
                    )
                    anchored_here = True
                receipt = await self._repository.open_remote_module_attempt(
                    authenticated,
                    request,
                    acknowledgement.sequence,
                    record_digest(acknowledgement),
                )
                if receipt is None:
                    if anchored_here:
                        # A definitive refusal of an operation this call anchored; a re-begin
                        # of an earlier operation may belong to a live execute, and a transient
                        # host failure must stay retryable, so neither is settled.
                        await self._settle_abandoned_preparation(
                            mutation, records, journal, binding, lane, "refused", lane_locked=True
                        )
                    raise AuthorityServiceError("superseded")
                return await self._remote_module_host.begin(request, receipt, begin.budget_seconds)
        except AuthorityServiceError as error:
            self._ensure_rejection(mutation, error)
            raise
        finally:
            self._release_lane(trusted.system_id, lane)

    async def execute_remote_module_preparation(
        self,
        peer: AuthenticatedPeer | None,
        remote: RemoteModuleVolumePreparationRequestV1,
    ) -> RemoteModuleTerminalPreparationResponseV1:
        """Run the fixed host operation and finish only its already-started PREPARE journal."""
        request = remote.authority
        host = self._remote_module_host
        if host is None or request.operation is not AuthorityOperation.PREPARE:
            raise AuthorityServiceError("provider_conflict")
        if not isinstance(self._repository, AuthorityRemoteModuleAttemptRepository):
            raise AuthorityServiceError("provider_conflict")
        mutation = cast(AuthorityMutationRequestV1, request)
        authenticated = self._require_peer(peer, mutation)
        trusted = await self._repository.resolve_current_candidate(authenticated, mutation)
        if trusted is None or not self._root_candidate_matches_preparation(trusted, request):
            raise self._reject("superseded", labels=self._trusted_labels(trusted))
        lane = self._lane(trusted.system_id)

        async def run() -> RemoteModuleTerminalPreparationResponseV1:
            active: _ActiveOperation | None = None
            try:
                async with lane.lock:
                    if lane.failed:
                        raise AuthorityServiceError(
                            "journal_conflict", reason="lane_failed_terminal_preparation"
                        )
                    journal, records = self._lane_journal(request.system_id, lane)
                    acknowledgements = [
                        record
                        for record in records
                        if record.phase is JournalPhase.TAKEOVER_ACKNOWLEDGED
                        and record.generation == request.generation
                    ]
                    if not acknowledgements:
                        raise AuthorityServiceError("superseded")
                    acknowledgement = acknowledgements[-1]
                    binding = await self._resolve_confirmed(
                        authenticated, mutation, acknowledgement
                    )
                    if binding is None or not self._binding_matches(binding, mutation):
                        raise AuthorityServiceError("superseded")
                    records = await self._recover(binding, journal, records)
                    verify_preparation_history(request, records)
                    terminal = next(
                        (
                            record
                            for record in reversed(records)
                            if record.operation_identity == request.operation_identity
                            and record.phase is JournalPhase.TERMINAL
                        ),
                        None,
                    )
                    if terminal is not None:
                        if not self._operation_matches(terminal, mutation):
                            raise AuthorityServiceError(
                                "journal_conflict", reason="terminal_operation_mismatch"
                            )
                        settled = (
                            terminal.observation.composite_state
                            if terminal.outcome == "source" and terminal.observation is not None
                            else None
                        )
                        if settled == _settled_digest("abandoned", request.operation_identity):
                            raise CategorizedError(
                                "remote module preparation was abandoned",
                                category=ErrorCategory.CONFLICT,
                                details={"completion": "failed-after-mutation"},
                            )
                        if settled == _settled_digest("refused", request.operation_identity):
                            raise (
                                await self._prestop_refusal(authenticated, request, acknowledgement)
                                or AuthorityServiceError("provider_conflict")
                            )
                        result = await host.execute(remote)
                        result.validate_terminal_for(remote.operation, request)
                        return result
                    if lane.active is None:
                        started = next(
                            (
                                record
                                for record in reversed(records)
                                if record.operation_identity == request.operation_identity
                            ),
                            None,
                        )
                        if (
                            started is None
                            or started.phase is not JournalPhase.MUTATION_STARTED
                            or not self._operation_matches(started, mutation)
                        ):
                            raise AuthorityServiceError("superseded")
                        receipt = await cast(
                            AuthorityRemoteModuleAttemptRepository, self._repository
                        ).open_remote_module_attempt(
                            authenticated,
                            request,
                            acknowledgement.sequence,
                            record_digest(acknowledgement),
                        )
                        if receipt is None:
                            await self._settle_abandoned_preparation(
                                mutation,
                                records,
                                journal,
                                binding,
                                lane,
                                "refused",
                                lane_locked=True,
                            )
                            raise AuthorityServiceError("superseded")
                        active = _ActiveOperation(
                            request.generation,
                            JournalPhase.MUTATION_STARTED,
                            asyncio.Event(),
                            request=request,
                            receipt=receipt,
                        )
                        lane.active = active
                    else:
                        raise AuthorityServiceError("superseded")
                    if active.request != request or active.receipt is None:
                        raise AuthorityServiceError("superseded")
                    receipt = active.receipt.module_attempt_obligation
                    if (
                        remote.operation.system_id != str(receipt.system_id)
                        or remote.operation.run_id != str(receipt.run_id)
                        or remote.operation.operation_nonce != receipt.operation_nonce
                    ):
                        raise AuthorityServiceError("superseded")
                    started = next(
                        (
                            record
                            for record in reversed(records)
                            if record.operation_identity == request.operation_identity
                            and record.phase is JournalPhase.MUTATION_STARTED
                        ),
                        None,
                    )
                    if started is None:
                        raise AuthorityServiceError(
                            "journal_conflict", reason="finish_mutation_started_missing"
                        )
                    context = AuthorityCommitContextV1.for_record(started)
                # A resumed execute may already have stopped the System; refusing it now would
                # report "refused-before-mutation" for a mutation that happened.
                resumed = isinstance(host, RemoteModuleExecutionProbe) and host.execution_started(
                    remote
                )
                if not resumed and (
                    refusal := await self._prestop_refusal(authenticated, request, acknowledgement)
                ):
                    if refusal.category in {"system_held", "provider_conflict"}:
                        await self._settle_abandoned_preparation(
                            mutation,
                            records,
                            journal,
                            active.completion_binding or binding,
                            lane,
                            "refused",
                        )
                    raise refusal
                try:
                    result = await host.execute(remote)
                except Exception as failure:
                    if (
                        isinstance(failure, CategorizedError)
                        and failure.details.get(PREPARATION_ABANDONED) is True
                    ):
                        await self._settle_abandoned_preparation(
                            mutation,
                            records,
                            journal,
                            active.completion_binding or binding,
                            lane,
                            "abandoned",
                        )
                    raise
                result.validate_terminal_for(remote.operation, request)
                rechecked = await self._resolve_confirmed(authenticated, mutation, acknowledgement)
                if rechecked is None or not self._binding_matches(rechecked, mutation):
                    raise AuthorityServiceError("superseded")
                if not await self._head_still_anchors(rechecked, context):
                    raise AuthorityServiceError(
                        "journal_conflict", reason="head_unanchored_terminal"
                    )
                try:
                    await self._adapter.commit(mutation, context)
                except AuthorityServiceError:
                    raise
                except Exception as error:
                    raise self._provider_error(request, error) from None
                async with lane.lock:
                    completion_binding = active.completion_binding or binding
                    records = await self._anchor(
                        completion_binding,
                        journal,
                        records,
                        self._build_journal_record(
                            mutation, records, JournalPhase.PROVIDER_RETURNED
                        ),
                    )
                try:
                    observation = await self._adapter.observe(mutation)
                except AuthorityServiceError:
                    raise
                except Exception as error:
                    raise self._provider_error(request, error) from None
                async with lane.lock:
                    completion_binding = active.completion_binding or binding
                    records = await self._anchor(
                        completion_binding,
                        journal,
                        records,
                        self._build_journal_record(
                            mutation, records, JournalPhase.OBSERVED, observation=observation
                        ),
                    )
                    if completion_binding.purpose == "activate":
                        refuse_absent_preparation(records[-1], observation)
                    outcome = (
                        observation.category
                        if observation.category in {"absent", "source", "target", "conflict"}
                        else "conflict"
                    )
                    records = await self._anchor(
                        completion_binding,
                        journal,
                        records,
                        self._build_journal_record(
                            mutation,
                            records,
                            JournalPhase.TERMINAL,
                            observation=observation,
                            outcome=outcome,
                        ),
                    )
                    await self._finalize_adapter(mutation, records)
                return result
            finally:
                if active is not None:
                    active.done.set()
                    if lane.active is active:
                        lane.active = None
                self._release_lane(trusted.system_id, lane)

        task = asyncio.create_task(run())
        self._track_completion(task)
        try:
            return await asyncio.shield(task)
        except AuthorityServiceError as error:
            self._ensure_rejection(mutation, error)
            raise

    async def execute_remote_module_lifecycle(
        self,
        peer: AuthenticatedPeer | None,
        remote: RemoteModuleLifecycleRequestV1,
    ) -> RemoteModuleLifecycleResponseV1:
        """Run one fixed lifecycle action only under the exact current acknowledged authority."""
        host = self._remote_module_host
        if host is None:
            raise AuthorityServiceError("provider_conflict")
        request = remote.authority
        authenticated = self._require_peer(peer, request)
        trusted = await self._repository.resolve_current_candidate(authenticated, request)
        if trusted is None or not self._candidate_matches(trusted, request):
            raise self._reject("superseded", labels=self._trusted_labels(trusted))
        lane = self._lane(trusted.system_id)

        async def run() -> RemoteModuleLifecycleResponseV1:
            try:
                async with lane.lock:
                    if lane.failed:
                        raise AuthorityServiceError(
                            "journal_conflict", reason="lane_failed_lifecycle"
                        )
                    journal, records = self._lane_journal(request.system_id, lane)
                    records = await self._recover(trusted, journal, records)
                    acknowledgement = next(
                        (
                            record
                            for record in reversed(records)
                            if record.phase is JournalPhase.TAKEOVER_ACKNOWLEDGED
                            and record.authority_id == request.authority_id
                            and record.generation == request.generation
                        ),
                        None,
                    )
                    if acknowledgement is None:
                        raise AuthorityServiceError("superseded")
                    confirmed = await self._resolve_confirmed(
                        authenticated, request, acknowledgement
                    )
                    if confirmed is None or not self._binding_matches(confirmed, request):
                        raise AuthorityServiceError("superseded")
                    if completed := await host.observe_lifecycle(remote):
                        return completed
                    return await host.execute_lifecycle(remote)
            finally:
                self._release_lane(trusted.system_id, lane)

        task = asyncio.create_task(run())
        self._track_completion(task)
        try:
            return await asyncio.shield(task)
        except AuthorityServiceError as error:
            self._ensure_rejection(request, error)
            raise

    async def _settle_abandoned_preparation(
        self,
        mutation: AuthorityMutationRequestV1,
        records: list[JournalRecordV1],
        journal: FileAuthorityJournal,
        binding: AuthorityBinding,
        lane: _Lane,
        kind: Literal["abandoned", "refused"],
        *,
        lane_locked: bool = False,
    ) -> None:
        """Close a PREPARE that was refused or abandoned, so a retry or teardown is not refused.

        A pre-stop refusal mutated nothing, and the provider restored the System before reporting
        an abandon, so nothing was adopted:
        the op ends ``source`` through the same PROVIDER_RETURNED, OBSERVED, TERMINAL anchors a
        recovered op uses. A failure here leaves the op unresolved, which is today's state, so it
        is logged and never replaces the provider's failure.
        """
        digest = _settled_digest(kind, mutation.operation_identity)
        observation = AuthorityObservationV1(
            observation_id=uuid5(NAMESPACE_URL, digest), category="source", composite_state=digest
        )
        try:
            async with nullcontext() if lane_locked else lane.lock:
                records = await self._anchor(
                    binding,
                    journal,
                    records,
                    self._build_journal_record(mutation, records, JournalPhase.PROVIDER_RETURNED),
                )
                records = await self._anchor(
                    binding,
                    journal,
                    records,
                    self._build_journal_record(
                        mutation, records, JournalPhase.OBSERVED, observation=observation
                    ),
                )
                await self._anchor(
                    binding,
                    journal,
                    records,
                    self._build_journal_record(
                        mutation,
                        records,
                        JournalPhase.TERMINAL,
                        observation=observation,
                        outcome="source",
                    ),
                )
        except Exception as error:  # noqa: BLE001 -- the provider's failure is the one reported
            superseded = getattr(error, "category", None) == "superseded"
            (self._logger.warning if superseded else self._logger.error)(
                "abandoned remote module preparation could not be settled",
                extra={
                    "error": type(error).__qualname__,
                    "category": getattr(error, "category", None),
                    "reason": getattr(error, "reason", None),
                },
            )

    async def execute_conflict_resolution(
        self, peer: AuthenticatedPeer | None, request: AuthorityConflictResolutionRequestV1
    ) -> AuthorityObservationV1:
        """Mutate only after the authority re-observes the caller-bound conflict identity."""
        return await self.execute_mutation(peer, request)

    async def _teardown_snapshot(
        self,
        peer: AuthenticatedPeer,
        request: AuthorityTeardownMutationRequestV1,
        acknowledgement: JournalRecordV1,
        *,
        include_preparation_commit: bool = False,
    ) -> AuthorityTeardownSnapshot:
        if not isinstance(self._repository, AuthorityTeardownRepository):
            raise AuthorityServiceError("provider_conflict")
        snapshot = await self._repository.resolve_current_teardown(
            peer,
            request,
            acknowledgement.sequence,
            record_digest(acknowledgement),
            include_preparation_commit=include_preparation_commit,
        )
        if snapshot is None or not self._binding_matches(
            snapshot.binding, cast(AuthorityMutationRequestV1, request)
        ):
            raise AuthorityServiceError("superseded")
        return snapshot

    async def _system_teardown_facts(
        self, request: AuthorityTeardownMutationRequestV1, context: AuthorityCommitContextV1
    ) -> AuthoritySystemTeardownFacts:
        if not isinstance(self._adapter, AuthoritySystemTeardownAdapter):
            raise AuthorityServiceError("provider_conflict")
        try:
            facts = await self._adapter.observe_system_teardown(request, context)
        except SystemTeardownSupersededError:
            # ADR-0620 (#2921): a later generation owns the host record; this one proves nothing.
            raise AuthorityServiceError("superseded") from None
        if not isinstance(facts, AuthoritySystemTeardownFacts):
            raise AuthorityServiceError("provider_conflict")
        try:
            return AuthoritySystemTeardownFacts.model_validate(facts.model_dump(warnings=False))
        except ValueError:
            raise AuthorityServiceError("provider_conflict") from None

    @staticmethod
    def _teardown_observation(proof: AuthorityTeardownProofV1) -> AuthorityObservationV1:
        digest = teardown_proof_digest(proof)
        return AuthorityObservationV1(
            observation_id=uuid5(NAMESPACE_URL, digest),
            category="conflict" if proof.disposition == "retained_quarantine" else "absent",
            composite_state=digest,
        )

    async def execute_teardown(
        self, peer: AuthenticatedPeer | None, request: AuthorityTeardownMutationRequestV1
    ) -> AuthorityTeardownResponseV1:
        """Return only an anchored proof whose exact ownership is still current."""
        if not self._accepting:
            raise AuthorityServiceError("superseded")
        task = asyncio.create_task(self._execute_teardown(peer, request))
        self._track_completion(task)
        return await asyncio.shield(task)

    async def _execute_teardown(
        self, peer: AuthenticatedPeer | None, request: AuthorityTeardownMutationRequestV1
    ) -> AuthorityTeardownResponseV1:
        mutation = cast(AuthorityMutationRequestV1, request)
        observation = await self.execute_mutation(peer, mutation)
        authenticated = self._require_peer(peer, mutation)
        journal = self._journal_factory(request.system_id)
        try:
            records = list(journal.load())
        finally:
            journal.close()
        # Bind this generation's own anchor: a recovered predecessor of the same teardown
        # shares its operation identity and attempt id.
        operation_records = [
            record
            for record in records
            if record.operation_identity == request.operation_identity
            and record.attempt_id == request.attempt_id
            and record.authority_id == request.authority_id
            and record.generation == request.generation
        ]
        started = next(
            (
                record
                for record in operation_records
                if record.phase is JournalPhase.MUTATION_STARTED
            ),
            None,
        )
        terminal = next(
            (
                record
                for record in reversed(operation_records)
                if record.phase is JournalPhase.TERMINAL and record.observation == observation
            ),
            None,
        )
        acknowledgement = next(
            (
                record
                for record in reversed(records)
                if record.phase is JournalPhase.TAKEOVER_ACKNOWLEDGED
                and record.generation == request.generation
            ),
            None,
        )
        if started is None or terminal is None or acknowledgement is None:
            raise AuthorityServiceError("journal_conflict", reason="completion_evidence_missing")
        facts = await self._system_teardown_facts(
            request, AuthorityCommitContextV1.for_record(started)
        )
        proof = teardown_proof(request, facts)
        if self._teardown_observation(proof) != observation:
            raise AuthorityServiceError("provider_conflict")
        # The provider persists this reservation as the host-side teardown intent before it
        # destroys anything.  A concurrent release may change current accounting from ready to
        # released while that intent is in flight; that is a valid completion, not a reason to
        # discard host-proved absence.  The final lookup still fences the acknowledgement and
        # current authority binding, but its mutable reservation must not replace the intent.
        await self._teardown_snapshot(authenticated, request, acknowledgement)
        return AuthorityTeardownResponseV1(
            observation=observation,
            proof=proof,
            journal_sequence=terminal.sequence,
            journal_digest=record_digest(terminal),
        )

    async def observe_stranded_activation(
        self, peer: AuthenticatedPeer | None, request: AuthorityStrandedObservationRequestV1
    ) -> AuthorityStrandedObservationResponseV1:
        """Prove this lane quiescent, read its own daemon and store, and record absence.

        The request names only an activation, so a peer cannot choose what this authority
        testifies about. Nothing here journals: the recorder pins the head read under the lock.
        """
        if not self._accepting:
            raise AuthorityServiceError("superseded")
        task = asyncio.create_task(self._observe_stranded(peer, request))
        self._track_completion(task)
        return await asyncio.shield(task)

    async def _observe_stranded(
        self, peer: AuthenticatedPeer | None, request: AuthorityStrandedObservationRequestV1
    ) -> AuthorityStrandedObservationResponseV1:
        try:
            if peer is None:
                raise AuthorityServiceError("unauthenticated")
            repository = self._stranded_observations
            observer = self._adapter
            if repository is None or not isinstance(observer, AuthorityStrandedObserver):
                raise AuthorityServiceError("provider_conflict")
            probe = await repository.read_target(request.activation_id)
            if probe is None:
                raise AuthorityServiceError("superseded")
            lane = self._lane(probe.system_id)
            try:
                async with lane.lock:
                    return await self._observe_stranded_locked(
                        request.activation_id, probe.system_id, lane, repository, observer
                    )
            finally:
                self._release_lane(probe.system_id, lane)
        except AuthorityServiceError as error:
            self._logger.warning(
                "authority stranded observation rejected",
                extra={"category": error.category, "reason": error.reason},
            )
            raise

    async def _observe_stranded_locked(
        self,
        activation_id: UUID,
        system_id: UUID,
        lane: _Lane,
        repository: StrandedObservationRepository,
        observer: AuthorityStrandedObserver,
    ) -> AuthorityStrandedObservationResponseV1:
        if lane.failed:
            raise AuthorityServiceError("journal_conflict", reason="stranded_lane_failed")
        if lane.active is not None:
            raise AuthorityServiceError("superseded")
        _journal, records = self._lane_journal(system_id, lane)
        target = await repository.read_target(activation_id)
        if target is None or target.system_id != system_id:
            raise AuthorityServiceError("superseded")
        tail = (records[-1].sequence, record_digest(records[-1])) if records else (None, None)
        if tail != (target.journal_sequence, target.journal_digest):
            raise AuthorityServiceError("journal_conflict", reason="stranded_head_mismatch")
        try:
            facts = await observer.observe_stranded_absence(activation_id, target)
        except AuthorityServiceError:
            raise
        except Exception as error:
            self._logger.exception("authority stranded observation failed")
            raise AuthorityServiceError("provider_conflict") from error
        if not facts.domain_absent:
            return AuthorityStrandedObservationResponseV1(disposition="domain_present")
        if not facts.store_absent:
            return AuthorityStrandedObservationResponseV1(
                disposition="objects_present",
                objects=(facts.recovery_ref, *target.object_refs),
            )
        composite_state = stranded_composite_state(activation_id, target)
        if not await repository.record_absence(activation_id, target, composite_state):
            raise AuthorityServiceError("superseded")
        return AuthorityStrandedObservationResponseV1(disposition="recorded")

    async def observe_authority(
        self, peer: AuthenticatedPeer | None, request: AuthorityMutationRequestV1
    ) -> AuthorityObservationV1:
        """Read one current authority-bound provider state without changing its journal or provider.

        The acknowledgement and current authority are checked both before and after the provider
        read.  A concurrent takeover therefore cannot turn an observation made under a stale
        generation into an admission fact for a later mutation.
        """
        return await self._observe_current(peer, request, self._adapter.observe)

    async def observe_running(
        self, peer: AuthenticatedPeer | None, request: AuthorityMutationRequestV1
    ) -> AuthorityRunningObservationV1:
        """Read bounded kernel evidence through the same authenticated read-only lane."""

        async def read(request: AuthorityMutationRequestV1) -> AuthorityRunningObservationV1:
            if not isinstance(self._adapter, AuthorityRunningObserver):
                raise AuthorityServiceError("provider_conflict")
            observed = await self._adapter.observe_running(request)
            return AuthorityRunningObservationV1.from_observation(observed)

        return await self._observe_current(peer, request, read)

    async def _observe_current[T](
        self,
        peer: AuthenticatedPeer | None,
        request: AuthorityMutationRequestV1,
        read: Callable[[AuthorityMutationRequestV1], Awaitable[T]],
    ) -> T:
        authenticated = self._require_peer(peer, request)
        trusted = await self._repository.resolve_current_candidate(authenticated, request)
        if trusted is None or not self._candidate_matches(trusted, request):
            raise self._reject("superseded", labels=self._trusted_labels(trusted))
        lane = self._lane(trusted.system_id)

        async def run() -> T:
            try:
                async with lane.lock:
                    if lane.failed:
                        raise AuthorityServiceError(
                            "journal_conflict", reason="lane_failed_current_read"
                        )
                    if lane.active is not None:
                        raise AuthorityServiceError("superseded")
                    _journal, records = self._lane_journal(request.system_id, lane)
                    await self._require_current_observation_head(trusted, records)
                    acknowledgements = [
                        record
                        for record in records
                        if record.phase is JournalPhase.TAKEOVER_ACKNOWLEDGED
                        and record.generation == request.generation
                    ]
                    if not acknowledgements:
                        raise AuthorityServiceError("superseded")
                    acknowledgement = acknowledgements[-1]
                    confirmed = await self._resolve_confirmed(
                        authenticated, request, acknowledgement
                    )
                    if confirmed is None or not self._binding_matches(confirmed, request):
                        raise AuthorityServiceError("superseded")
                    try:
                        observation = await read(request)
                    except AuthorityServiceError:
                        raise
                    except Exception as error:
                        raise self._provider_error(request, error) from None
                    rechecked = await self._resolve_confirmed(
                        authenticated, request, acknowledgement
                    )
                    if rechecked is None or not self._binding_matches(rechecked, request):
                        raise AuthorityServiceError("superseded")
                    await self._require_current_observation_head(rechecked, records)
                    return observation
            finally:
                self._release_lane(trusted.system_id, lane)

        task = asyncio.create_task(run())
        try:
            return await asyncio.shield(task)
        except AuthorityServiceError as error:
            self._ensure_rejection(request, error)
            raise

    async def execute_preparation(
        self,
        peer: AuthenticatedPeer | None,
        request: AuthorityPreparationMutationRequestV1,
    ) -> AuthorityPreparationResponseV1:
        """Execute through the authenticated lane, then reopen its durable receipt."""
        if not self._accepting:
            raise AuthorityServiceError("superseded")
        task = asyncio.create_task(self._execute_preparation(peer, request))
        self._track_completion(task)
        return await asyncio.shield(task)

    async def _execute_preparation(
        self,
        peer: AuthenticatedPeer | None,
        request: AuthorityPreparationMutationRequestV1,
    ) -> AuthorityPreparationResponseV1:
        observation = await self.execute_mutation(peer, cast(AuthorityMutationRequestV1, request))
        if not isinstance(self._adapter, AuthorityPreparationAdapter):
            raise self._provider_error(request)
        try:
            receipt = await self._adapter.preparation_receipt(request)
        except AuthorityServiceError:
            raise
        except Exception as error:
            raise self._provider_error(request, error) from None
        if receipt.identity != observation.composite_state:
            raise self._provider_error(request)
        journal = self._journal_factory(request.system_id)
        try:
            terminal = next(
                (
                    record
                    for record in reversed(list(journal.load()))
                    if record.operation_identity == request.operation_identity
                    and record.attempt_id == request.attempt_id
                    and record.phase is JournalPhase.TERMINAL
                    and record.observation == observation
                ),
                None,
            )
        finally:
            journal.close()
        if terminal is None:
            raise AuthorityServiceError("journal_conflict", reason="terminal_record_missing")
        return AuthorityPreparationResponseV1(
            observation=observation,
            receipt=receipt,
            journal_sequence=terminal.sequence,
            journal_digest=record_digest(terminal),
        )
