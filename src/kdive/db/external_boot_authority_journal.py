"""Trusted external-boot authority journal-head repository (ADR-0584)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Literal, cast
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, PositiveInt, SecretStr

from kdive.domain.external_boot_values import Digest, ExternalBootMaterialization, ExternalBootPlan
from kdive.providers.external_boot_authority.protocol import (
    AuthenticatedPeer,
    AuthorityOperation,
    AuthorityPreparationMutationRequestV1,
    AuthorityPreparationResponseV1,
    JournalPhase,
    JournalRecordV1,
    canonical_record_bytes,
    record_digest,
)
from kdive.serialization import validate_stored

type AdvanceStatus = Literal["advanced", "superseded", "conflict"]
type PreparationCommitStatus = Literal["applied", "superseded", "conflict"]


def _uuid(value: object) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


def _bounded(value: object, maximum: int = 255) -> str:
    text = str(value)
    if not text or len(text.encode("utf-8")) > maximum:
        raise ValueError("journal-head text value is outside its byte bound")
    return text


def _positive(value: object) -> int:
    integer = int(str(value))
    if not 1 <= integer <= 9_223_372_036_854_775_807:
        raise ValueError("journal-head integer is outside signed positive bigint")
    return integer


class MaterializationCommit(BaseModel):
    """Protected SQL commit and same-job owners eligible to adopt its receipt."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    prepare_owner: UUID
    prepare_generation: PositiveInt
    materialization: ExternalBootMaterialization
    sequence: PositiveInt
    digest: Digest
    authority_id: UUID
    generation: PositiveInt
    operation_identity: str
    operation_digest: Digest
    owners: dict[int, UUID]


@dataclass(frozen=True, slots=True)
class AuthorityBinding:
    """Opaque immutable authority facts resolved from migration 0122."""

    peer_incarnation_id: str
    authority_id: UUID
    generation: int
    system_id: UUID
    activation_id: UUID
    run_id: UUID
    plan_identity: str
    purpose: str
    operation: AuthorityOperation
    provider_kind: str
    authority_instance: str
    operation_identity: str
    operation_digest: str
    state: Literal["allocating", "current"]
    preparation_plan: ExternalBootPlan | None = None
    materialization_commit: MaterializationCommit | None = None


@dataclass(frozen=True, slots=True)
class PendingTakeover:
    authority_id: UUID
    generation: int
    operation_identity: str
    attempt_id: UUID
    request_digest: str
    watermark_sequence: int
    watermark_digest: str


@dataclass(frozen=True, slots=True)
class SuspendedOperation:
    authority_id: UUID
    generation: int
    system_id: UUID
    activation_id: UUID
    run_id: UUID
    plan_identity: str
    operation_identity: str
    attempt_id: UUID
    purpose: str
    operation: str
    provider_kind: str
    authority_instance: str
    request_digest: str
    phase: Literal["admitted", "mutation-started", "provider-returned", "observed"]
    source_identity: str | None
    target_identity: str | None
    ownership_digest: str


@dataclass(frozen=True, slots=True)
class JournalHead:
    authority_instance: str
    system_id: UUID
    sequence: int
    digest: str
    phase: JournalPhase
    authority_id: UUID
    generation: int
    operation_identity: str
    pending_takeover: PendingTakeover | None
    suspended_operation: SuspendedOperation | None

    def matches_record(
        self, record: JournalRecordV1, *, inventory_watermark: JournalRecordV1 | None = None
    ) -> bool:
        """Verify a file record against the database writer's exact anchored head."""
        if not (
            self.authority_instance == record.authority_instance
            and self.system_id == record.system_id
            and self.sequence == record.sequence
            and self.digest == record_digest(record)
            and self.phase is record.phase
            and self.operation_identity == record.operation_identity
        ):
            return False
        if (self.authority_id, self.generation) == (record.authority_id, record.generation):
            return True
        if inventory_watermark is not None:
            # The bounded startup inventory omits pending JSON. The validated file chain ending
            # at the SQL digest supplies its last takeover event, including the exact writer.
            return (
                inventory_watermark.phase is JournalPhase.WATERMARK_INSTALLED
                and inventory_watermark.authority_id == self.authority_id
                and inventory_watermark.generation == self.generation
                and inventory_watermark.system_id == self.system_id
                and inventory_watermark.authority_instance == self.authority_instance
                and inventory_watermark.sequence < record.sequence
                and record.generation < self.generation
                and record.phase
                in {JournalPhase.PROVIDER_RETURNED, JournalPhase.OBSERVED, JournalPhase.TERMINAL}
            )
        pending = self.pending_takeover
        if (
            pending is None
            or (self.authority_id, self.generation) != (pending.authority_id, pending.generation)
            or record.generation >= self.generation
        ):
            return False
        suspended = self.suspended_operation
        if record.phase is JournalPhase.TERMINAL:
            return suspended is None
        return (
            record.phase in {JournalPhase.PROVIDER_RETURNED, JournalPhase.OBSERVED}
            and suspended is not None
            and suspended.authority_id == record.authority_id
            and suspended.generation == record.generation
            and suspended.operation_identity == record.operation_identity
            and suspended.attempt_id == record.attempt_id
            and suspended.phase == record.phase.value
        )


class AuthorityPeerAuthenticationError(RuntimeError):
    """A credential did not identify an active fence-protocol-4 worker."""


def _binding(row: dict[str, Any] | None) -> AuthorityBinding | None:
    if row is None:
        return None
    return AuthorityBinding(
        peer_incarnation_id=_bounded(row["peer_incarnation_id"], 512),
        authority_id=_uuid(row["authority_id"]),
        generation=_positive(row["generation"]),
        system_id=_uuid(row["system_id"]),
        activation_id=_uuid(row["activation_id"]),
        run_id=_uuid(row["run_id"]),
        plan_identity=_bounded(row["plan_identity"]),
        purpose=_bounded(row["purpose"]),
        operation=AuthorityOperation(_bounded(row["operation"])),
        provider_kind=_bounded(row["provider_kind"]),
        authority_instance=_bounded(row["authority_instance"]),
        operation_identity=_bounded(row["operation_identity"]),
        operation_digest=_bounded(row["operation_digest"]),
        state=row["state"],
        preparation_plan=(
            validate_stored(ExternalBootPlan, row["preparation_plan"])
            if row.get("preparation_plan") is not None
            else None
        ),
    )


async def resolve_allocating_authority_binding(
    conn: AsyncConnection,
    *,
    peer_incarnation_id: str,
    authority_id: UUID,
    generation: int,
) -> AuthorityBinding | None:
    """Resolve only the newest allocating authority for an active peer."""
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            "SELECT * FROM resolve_allocating_external_boot_authority(%s, %s, %s)",
            (peer_incarnation_id, authority_id, generation),
        )
        return _binding(await cursor.fetchone())


async def resolve_current_authority_binding(
    conn: AsyncConnection,
    *,
    peer_incarnation_id: str,
    authority_id: UUID,
    generation: int,
    acknowledgement_sequence: int,
    acknowledgement_digest: str,
) -> AuthorityBinding | None:
    """Resolve a current authority carrying the exact anchored acknowledgement."""
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            "SELECT * FROM resolve_current_external_boot_authority(%s, %s, %s, %s, %s)",
            (
                peer_incarnation_id,
                authority_id,
                generation,
                acknowledgement_sequence,
                acknowledgement_digest,
            ),
        )
        return _binding(await cursor.fetchone())


async def resolve_current_authority_candidate(
    conn: AsyncConnection,
    *,
    peer_incarnation_id: str,
    authority_id: UUID,
    generation: int,
) -> AuthorityBinding | None:
    """Resolve an authenticated current binding before consulting provider-host storage."""
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            "SELECT * FROM resolve_current_external_boot_authority_candidate(%s, %s, %s)",
            (peer_incarnation_id, authority_id, generation),
        )
        return _binding(await cursor.fetchone())


async def resolve_current_preparation_authority_binding(
    conn: AsyncConnection,
    *,
    peer_incarnation_id: str,
    authority_id: UUID,
    generation: int,
    acknowledgement_sequence: int,
    acknowledgement_digest: str,
    operation: Literal["materialize", "prepare"],
) -> AuthorityBinding | None:
    """Resolve one SQL-derived preparation binding and its exact durable plan."""
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            "SELECT * FROM resolve_current_external_boot_preparation_authority"
            "(%s, %s, %s, %s, %s, %s)",
            (
                peer_incarnation_id,
                authority_id,
                generation,
                acknowledgement_sequence,
                acknowledgement_digest,
                operation,
            ),
        )
        return _binding(await cursor.fetchone())


type PrestopHolders = Literal["clear", "session_active", "job_active"]


async def external_boot_prestop_system_holders(
    conn: AsyncConnection,
    *,
    peer_incarnation_id: str,
    authority_id: UUID,
    generation: int,
    acknowledgement_sequence: int,
    acknowledgement_digest: str,
) -> PrestopHolders | None:
    """Ask whether a session or another job holds the System, bound to the PREPARE authority.

    ``None`` means the authority no longer resolves, exactly as for the preparation resolver.
    """
    row = await (
        await conn.execute(
            "SELECT external_boot_prestop_system_holders(%s, %s, %s, %s, %s)",
            (
                peer_incarnation_id,
                authority_id,
                generation,
                acknowledgement_sequence,
                acknowledgement_digest,
            ),
        )
    ).fetchone()
    if row is None or row[0] is None:
        return None
    if row[0] not in {"clear", "session_active", "job_active"}:
        raise ValueError(f"unexpected pre-stop System-holder answer {row[0]!r}")
    return cast(PrestopHolders, row[0])


async def resolve_current_release_phase_authority_binding(
    conn: AsyncConnection,
    *,
    peer_incarnation_id: str,
    authority_id: UUID,
    generation: int,
    acknowledgement_sequence: int,
    acknowledgement_digest: str,
    operation: Literal["recover", "cleanup"],
) -> AuthorityBinding | None:
    """Resolve one SQL-derived mutation under an immutable release authority."""
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            "SELECT * FROM resolve_current_external_boot_release_phase_authority"
            "(%s, %s, %s, %s, %s, %s)",
            (
                peer_incarnation_id,
                authority_id,
                generation,
                acknowledgement_sequence,
                acknowledgement_digest,
                operation,
            ),
        )
        return _binding(await cursor.fetchone())


def _pending(value: dict[str, Any] | None) -> PendingTakeover | None:
    if value is None:
        return None
    return PendingTakeover(
        authority_id=_uuid(value["authority_id"]),
        generation=_positive(value["generation"]),
        operation_identity=_bounded(value["operation_identity"]),
        attempt_id=_uuid(value["attempt_id"]),
        request_digest=_bounded(value["request_digest"]),
        watermark_sequence=_positive(value["watermark_sequence"]),
        watermark_digest=_bounded(value["watermark_digest"]),
    )


def _suspended(value: dict[str, Any] | None) -> SuspendedOperation | None:
    if value is None:
        return None
    purpose = _bounded(value["purpose"])
    operation = _bounded(value["operation"])
    source_identity = value["source_identity"]
    target_identity = value["target_identity"]
    if source_identity is None or target_identity is None:
        if (
            source_identity is not None
            or target_identity is not None
            or purpose != "teardown"
            or operation != "teardown"
        ):
            raise ValueError("suspended operation has invalid paired identities")
    else:
        source_identity = _bounded(source_identity, 1024)
        target_identity = _bounded(target_identity, 1024)
    return SuspendedOperation(
        authority_id=_uuid(value["authority_id"]),
        generation=_positive(value["generation"]),
        system_id=_uuid(value["system_id"]),
        activation_id=_uuid(value["activation_id"]),
        run_id=_uuid(value["run_id"]),
        plan_identity=_bounded(value["plan_identity"]),
        operation_identity=_bounded(value["operation_identity"]),
        attempt_id=_uuid(value["attempt_id"]),
        purpose=purpose,
        operation=operation,
        provider_kind=_bounded(value["provider_kind"]),
        authority_instance=_bounded(value["authority_instance"]),
        request_digest=_bounded(value["request_digest"]),
        phase=value["phase"],
        source_identity=source_identity,
        target_identity=target_identity,
        ownership_digest=_bounded(value["ownership_digest"]),
    )


async def read_journal_head(
    conn: AsyncConnection, *, binding: AuthorityBinding
) -> JournalHead | None:
    """Read a lane head only through its complete binding."""
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            "SELECT * FROM read_external_boot_authority_journal_head(%s, %s, %s, %s)",
            (
                binding.peer_incarnation_id,
                binding.authority_id,
                binding.generation,
                binding.authority_instance,
            ),
        )
        row = await cursor.fetchone()
    if row is None:
        return None
    row["authority_instance"] = _bounded(row["authority_instance"])
    row["system_id"] = _uuid(row["system_id"])
    row["sequence"] = _positive(row["sequence"])
    row["digest"] = _bounded(row["digest"])
    row["phase"] = JournalPhase(row["phase"])
    row["authority_id"] = _uuid(row["authority_id"])
    row["generation"] = _positive(row["generation"])
    row["operation_identity"] = _bounded(row["operation_identity"])
    row["pending_takeover"] = _pending(row["pending_takeover"])
    row["suspended_operation"] = _suspended(row["suspended_operation"])
    return JournalHead(**row)


async def list_journal_heads(
    conn: AsyncConnection, authority_instance: str
) -> tuple[JournalHead, ...]:
    """List the fixed bounded inventory for one authority instance."""
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            "SELECT * FROM public.list_external_boot_authority_journal_heads(%s)",
            (_bounded(authority_instance),),
        )
        rows = await cursor.fetchall()
    return tuple(
        JournalHead(
            authority_instance=_bounded(row["authority_instance"]),
            system_id=_uuid(row["system_id"]),
            sequence=_positive(row["sequence"]),
            digest=_bounded(row["digest"]),
            phase=JournalPhase(row["phase"]),
            authority_id=_uuid(row["authority_id"]),
            generation=_positive(row["generation"]),
            operation_identity=_bounded(row["operation_identity"]),
            pending_takeover=None,
            suspended_operation=None,
        )
        for row in rows
    )


async def authenticate_authority_peer(
    conn: AsyncConnection, credential: SecretStr
) -> AuthenticatedPeer:
    """Authenticate one active peer without sending its raw credential to SQL."""
    credential_hash = hashlib.sha256(credential.get_secret_value().encode("utf-8")).digest()
    async with conn.cursor() as cursor:
        await cursor.execute(
            "SELECT peer_incarnation_id FROM public.authenticate_external_boot_authority_peer(%s)",
            (credential_hash,),
        )
        row = await cursor.fetchone()
    if row is None:
        raise AuthorityPeerAuthenticationError(
            "worker credential does not identify an active fence-protocol-4 incarnation"
        )
    return AuthenticatedPeer(incarnation_id=_bounded(row[0], 512))


async def advance_journal_head(
    conn: AsyncConnection,
    *,
    binding: AuthorityBinding,
    expected_sequence: int,
    expected_digest: str,
    record: JournalRecordV1,
) -> AdvanceStatus:
    """Advance one exact trusted head without translating database failures."""
    async with conn.cursor() as cursor:
        await cursor.execute(
            "SELECT advance_external_boot_authority_journal_head(%s, %s, %s, %s, %s, %s)",
            (
                binding.peer_incarnation_id,
                binding.authority_id,
                binding.generation,
                expected_sequence,
                expected_digest,
                Jsonb(
                    record.model_dump(mode="json", by_alias=True)
                    | {"canonical_record": canonical_record_bytes(record).decode("utf-8")}
                ),
            ),
        )
        row = await cursor.fetchone()
    if row is None or row[0] not in {"advanced", "superseded", "conflict"}:
        raise RuntimeError("journal-head advance returned an invalid status")
    return row[0]


async def commit_external_boot_preparation_result(
    conn: AsyncConnection,
    *,
    credential: SecretStr,
    job_id: UUID,
    job_attempt: int,
    request: AuthorityPreparationMutationRequestV1,
    response: AuthorityPreparationResponseV1,
) -> PreparationCommitStatus:
    """Commit one journal-anchored preparation receipt without completing its job."""
    credential_hash = hashlib.sha256(credential.get_secret_value().encode("utf-8")).digest()
    async with conn.cursor() as cursor:
        await cursor.execute(
            "SELECT commit_external_boot_preparation_result("
            "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                credential_hash,
                job_id,
                job_attempt,
                request.authority_id,
                request.generation,
                request.operation.value,
                request.attempt_id,
                request.operation_identity,
                request.operation_digest,
                response.journal_sequence,
                response.journal_digest,
                request.plan_identity,
                Jsonb(response.receipt.model_dump(mode="json", by_alias=True)),
            ),
        )
        row = await cursor.fetchone()
    if row is None or row[0] not in {"applied", "superseded", "conflict"}:
        raise RuntimeError("preparation receipt commit returned an invalid status")
    return row[0]
