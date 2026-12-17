"""Interpret preparation evidence across authority generations (ADR-0584, ADR-0713)."""

from kdive.domain.external_boot_values import (
    ExternalBootActivationBinding,
    ExternalBootPreparationObservation,
    OpaqueProviderRef,
)
from kdive.providers.external_boot_authority.protocol import (
    AuthorityObservationV1,
    AuthorityOperation,
    AuthorityPreparationMutationRequestV1,
    AuthorityServiceError,
    JournalPhase,
    JournalRecordV1,
)


def refuse_absent_preparation(record: JournalRecordV1, observation: AuthorityObservationV1) -> None:
    """An absent receipt leaves physical preparation state unproven."""
    if observation.category == "target":
        # Earlier adapters reported typed absence as a target, with its canonical receipt digest.
        absent = ExternalBootPreparationObservation(
            state="absent",
            binding=ExternalBootActivationBinding(
                system_id=str(record.system_id),
                run_id=str(record.run_id),
                activation_id=str(record.activation_id),
            ),
            plan_identity=record.plan_identity,
            authority=OpaqueProviderRef(
                ref=f"authority/{record.authority_id}/{record.generation}/{record.attempt_id}"
            ),
            operation_identity=record.operation_identity,
        )
        if observation.composite_state != absent.identity:
            return
    elif observation.category != "absent":
        return
    raise AuthorityServiceError("provider_conflict", reason="predecessor_not_target")


def verify_preparation_history(
    request: AuthorityPreparationMutationRequestV1, records: list[JournalRecordV1]
) -> None:
    """Refuse missing phase evidence before another attempt can alter either private receipt."""
    phases = {request.operation, AuthorityOperation.PREPARE}
    for record in reversed(records):
        if (
            record.phase is JournalPhase.TERMINAL
            and record.operation in phases
            and record.activation_id == request.activation_id
            and record.generation <= request.generation
            and record.observation is not None
            and record.observation.category in {"absent", "target"}
        ):
            refuse_absent_preparation(record, record.observation)
            phases.remove(record.operation)
            if not phases:
                return
