"""Construct teardown evidence from authenticated ownership and host facts (ADR-0620)."""

from kdive.db.external_boot_authority_journal import AuthorityBinding
from kdive.domain.external_boot_activation import (
    ExternalBootCleanupEvidenceV1,
    ExternalBootReleaseEvidenceV1,
    ExternalBootTeardownEvidenceV1,
)
from kdive.domain.external_boot_values import (
    Digest,
    ExternalBootActivationBinding,
    ExternalBootPreparationObservation,
    OpaqueProviderRef,
)
from kdive.providers.external_boot_authority.protocol import (
    AuthorityCommitContextV1,
    AuthorityOperation,
    AuthorityServiceError,
    AuthorityTeardownCompletePendingV1,
    AuthorityTeardownCompleteReadyV1,
    AuthorityTeardownCompleteReleasedV1,
    AuthorityTeardownMutationRequestV1,
    AuthorityTeardownProofV1,
    AuthorityTeardownRetainedQuarantineV1,
    JournalPhase,
    JournalRecordV1,
    record_digest,
)
from kdive.providers.external_boot_authority.teardown import (
    AuthoritySystemTeardownFacts,
)


class InterruptedPreparationCommit(AuthorityCommitContextV1):
    """Internal local teardown context authenticating the original materialization receipt."""

    materialization_receipt: Digest


def verified_materialization_receipt(
    binding: AuthorityBinding, prepare: JournalRecordV1, records: list[JournalRecordV1]
) -> str:
    """Recreate each materialize receipt from the committed bytes and exact attempt."""
    proof = binding.materialization_commit
    refused = AuthorityServiceError("journal_conflict", reason="suspended_state_mismatch")
    if proof is None or proof.sequence >= prepare.sequence or prepare.sequence > len(records):
        raise refused
    if (
        (proof.prepare_owner, proof.prepare_generation)
        != (prepare.authority_id, prepare.generation)
        or proof.materialization.plan_identity != prepare.plan_identity
        or proof.materialization.ownership.system_id != str(prepare.system_id)
        or proof.materialization.ownership.run_id != str(prepare.run_id)
    ):
        raise refused
    source = records[proof.sequence - 1]
    if (
        source.phase is not JournalPhase.TERMINAL
        or source.operation is not AuthorityOperation.MATERIALIZE
        or record_digest(source) != proof.digest
        or (
            source.authority_id,
            source.generation,
            source.operation_identity,
            source.operation_digest,
        )
        != (proof.authority_id, proof.generation, proof.operation_identity, proof.operation_digest)
    ):
        raise refused
    subject = ExternalBootActivationBinding(
        activation_id=str(prepare.activation_id),
        run_id=str(prepare.run_id),
        system_id=str(prepare.system_id),
    )
    last_generation = 0
    identity = None
    for record in records[proof.sequence - 1 : prepare.sequence - 1]:
        if (
            record.operation is not AuthorityOperation.MATERIALIZE
            or record.phase is not JournalPhase.TERMINAL
        ):
            continue
        if (
            (
                record.system_id,
                record.run_id,
                record.activation_id,
                record.plan_identity,
                record.authority_instance,
                record.provider_kind,
                record.purpose,
            )
            != (
                prepare.system_id,
                prepare.run_id,
                prepare.activation_id,
                prepare.plan_identity,
                prepare.authority_instance,
                prepare.provider_kind,
                "activate",
            )
            or record.generation <= last_generation
            or proof.owners.get(record.generation) != record.authority_id
            or record.outcome != "target"
            or record.observation is None
            or record.observation.category != "target"
        ):
            raise refused
        authority = OpaqueProviderRef(
            ref=f"authority/{record.authority_id}/{record.generation}/{record.attempt_id}"
        )
        identity = ExternalBootPreparationObservation(
            state="materialized",
            binding=subject,
            plan_identity=prepare.plan_identity,
            authority=authority,
            operation_identity=record.operation_identity,
            materialization=proof.materialization,
        ).identity
        if identity != record.observation.composite_state:
            raise refused
        last_generation = record.generation
    if identity is None or last_generation != prepare.generation:
        raise refused
    return identity


def interrupted_local_prepare(
    request: AuthorityTeardownMutationRequestV1,
    records: list[JournalRecordV1],
) -> JournalRecordV1 | None:
    """Find a prepare completed under a later teardown watermark."""
    if request.provider_kind != "local-libvirt":
        return None
    watermark = None
    prepare = None
    for record in records:
        if (
            record.system_id != request.system_id
            or record.activation_id != request.activation_id
            or record.run_id != request.run_id
            or record.plan_identity != request.plan_identity
            or record.authority_instance != request.authority_instance
            or record.provider_kind != request.provider_kind
        ):
            continue
        if record.phase is JournalPhase.WATERMARK_INSTALLED:
            watermark = record
        elif (
            record.operation is AuthorityOperation.PREPARE and record.phase is JournalPhase.TERMINAL
        ):
            prepare = None
            if (
                watermark is not None
                and watermark.operation is AuthorityOperation.TEARDOWN
                and record.generation < watermark.generation <= request.generation
            ):
                prepare = record
    return prepare


def local_teardown_context(
    context: AuthorityCommitContextV1,
    prepare: JournalRecordV1 | None,
    records: list[JournalRecordV1],
    binding: AuthorityBinding,
) -> AuthorityCommitContextV1:
    if prepare is None:
        return context
    receipt = verified_materialization_receipt(binding, prepare, records)
    return InterruptedPreparationCommit(
        **context.model_dump(by_alias=True), materialization_receipt=receipt
    )


def teardown_proof(
    request: AuthorityTeardownMutationRequestV1, facts: AuthoritySystemTeardownFacts
) -> AuthorityTeardownProofV1:
    """Never infer capacity credit from a partial observation or synthesize its timestamp."""
    if not facts.complete or facts.completed_at is None or facts.reservation is None:
        return AuthorityTeardownRetainedQuarantineV1(disposition="retained_quarantine")
    reservation = facts.reservation
    teardown = ExternalBootTeardownEvidenceV1(
        system_id=request.system_id, observed_at=facts.completed_at
    )
    if reservation.disposition == "released":
        return AuthorityTeardownCompleteReleasedV1(
            disposition="complete_released", teardown_evidence=teardown
        )
    if reservation.disposition == "pending":
        return AuthorityTeardownCompletePendingV1(
            disposition="complete_pending",
            teardown_evidence=teardown,
            cleanup_evidence=ExternalBootCleanupEvidenceV1(
                activation_id=request.activation_id,
                system_id=request.system_id,
                mode="pending_system_teardown",
                teardown_identity=teardown.identity,
                completed_at=facts.completed_at,
            ),
        )
    release = ExternalBootReleaseEvidenceV1(
        activation_id=request.activation_id,
        system_id=request.system_id,
        store_identity=reservation.store_identity,
        owner_key=reservation.owner_key,
        reserved_bytes=reservation.reserved_bytes,
        objects=(),
        verified_at=facts.completed_at,
    )
    return AuthorityTeardownCompleteReadyV1(
        disposition="complete_ready",
        teardown_evidence=teardown,
        release_evidence=release,
        release_identity=release.identity,
        cleanup_evidence=ExternalBootCleanupEvidenceV1(
            activation_id=request.activation_id,
            system_id=request.system_id,
            mode="system_teardown",
            release_identity=release.identity,
            teardown_identity=teardown.identity,
            completed_at=facts.completed_at,
        ),
    )
