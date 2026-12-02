"""Short-lived database adapter for the external-boot authority service (ADR-0584)."""

from __future__ import annotations

import hashlib
import json
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from typing import Any, Protocol
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from kdive.db.external_boot_authority_journal import (
    AdvanceStatus,
    AuthorityBinding,
    JournalHead,
    MaterializationCommit,
    PrestopHolders,
    advance_journal_head,
    external_boot_prestop_system_holders,
    read_journal_head,
    resolve_allocating_authority_binding,
    resolve_current_authority_binding,
    resolve_current_authority_candidate,
    resolve_current_preparation_authority_binding,
    resolve_current_release_phase_authority_binding,
)
from kdive.domain.external_boot_activation import ExternalBootReleaseEvidenceV1
from kdive.domain.external_boot_values import (
    ExternalBootPlan,
    OpaqueProviderRef,
    RecoveryObjectObservation,
)
from kdive.domain.remote_module_attempt_preparation import ModuleAttemptPreparationRequestV1
from kdive.providers.external_boot_authority.journal import record_digest
from kdive.providers.external_boot_authority.protocol import (
    AuthenticatedPeer,
    AuthorityAcknowledgementV1,
    AuthorityCleanupEvidenceContextV1,
    AuthorityMutationRequestV1,
    AuthorityOperation,
    AuthorityPreparationMutationRequestV1,
    AuthorityServiceError,
    AuthorityTakeoverRequestV1,
    AuthorityTeardownMutationRequestV1,
    JournalRecordV1,
)
from kdive.providers.external_boot_authority.teardown import (
    AuthorityTeardownReservationV1,
    AuthorityTeardownSnapshot,
)


class AuthorityConnectionFactory(Protocol):
    """Open one already validated authority-role database connection."""

    def __call__(self) -> AbstractAsyncContextManager[AsyncConnection]: ...


class DatabaseAuthorityRepository:
    """Adapt trusted SQL functions without retaining connections between calls."""

    def __init__(self, connections: AuthorityConnectionFactory) -> None:
        self._connections = connections

    async def resolve_allocating(
        self, peer: AuthenticatedPeer, request: AuthorityTakeoverRequestV1
    ) -> AuthorityBinding | None:
        async with self._connections() as conn, conn.transaction():
            binding = await resolve_allocating_authority_binding(
                conn,
                peer_incarnation_id=str(peer.incarnation_id),
                authority_id=request.authority_id,
                generation=request.generation,
            )
            if binding is None or binding.purpose not in {"activate", "teardown"}:
                return binding
            return await self._with_preparation(conn, binding)

    @staticmethod
    async def _with_preparation(
        conn: AsyncConnection, binding: AuthorityBinding
    ) -> AuthorityBinding:
        row = await conn.execute(
            "SELECT resolve_allocating_external_boot_preparation_plan(%s,%s,%s)",
            (binding.peer_incarnation_id, binding.authority_id, binding.generation),
        )
        result = await row.fetchone()
        if result is None or result[0] is None:
            return binding
        if binding.purpose == "activate":
            return replace(binding, preparation_plan=ExternalBootPlan.model_validate(result[0]))
        try:
            plan = (
                ExternalBootPlan.model_validate(result[0].get("plan"))
                if binding.state == "allocating"
                else None
            )
            commit = MaterializationCommit.model_validate(result[0].get("commit"))
        except ValidationError as error:
            raise AuthorityServiceError(
                "journal_conflict", reason="suspended_state_mismatch"
            ) from error
        return replace(binding, preparation_plan=plan, materialization_commit=commit)

    async def resolve_current(
        self,
        peer: AuthenticatedPeer,
        request: AuthorityMutationRequestV1,
        acknowledgement_sequence: int,
        acknowledgement_digest: str,
    ) -> AuthorityBinding | None:
        async with self._connections() as conn, conn.transaction():
            return await resolve_current_authority_binding(
                conn,
                peer_incarnation_id=str(peer.incarnation_id),
                authority_id=request.authority_id,
                generation=request.generation,
                acknowledgement_sequence=acknowledgement_sequence,
                acknowledgement_digest=acknowledgement_digest,
            )

    async def resolve_current_candidate(
        self, peer: AuthenticatedPeer, request: AuthorityMutationRequestV1
    ) -> AuthorityBinding | None:
        async with self._connections() as conn, conn.transaction():
            return await resolve_current_authority_candidate(
                conn,
                peer_incarnation_id=str(peer.incarnation_id),
                authority_id=request.authority_id,
                generation=request.generation,
            )

    async def resolve_current_preparation(
        self,
        peer: AuthenticatedPeer,
        request: AuthorityPreparationMutationRequestV1,
        acknowledgement_sequence: int,
        acknowledgement_digest: str,
    ) -> AuthorityBinding | None:
        operation = request.operation.value
        if operation not in {"materialize", "prepare"}:
            raise ValueError("preparation authority operation must be materialize or prepare")
        async with self._connections() as conn, conn.transaction():
            return await resolve_current_preparation_authority_binding(
                conn,
                peer_incarnation_id=str(peer.incarnation_id),
                authority_id=request.authority_id,
                generation=request.generation,
                acknowledgement_sequence=acknowledgement_sequence,
                acknowledgement_digest=acknowledgement_digest,
                operation=operation,
            )

    async def prestop_system_holders(
        self,
        peer: AuthenticatedPeer,
        request: AuthorityPreparationMutationRequestV1,
        acknowledgement_sequence: int,
        acknowledgement_digest: str,
    ) -> PrestopHolders | None:
        async with self._connections() as conn, conn.transaction():
            return await external_boot_prestop_system_holders(
                conn,
                peer_incarnation_id=str(peer.incarnation_id),
                authority_id=request.authority_id,
                generation=request.generation,
                acknowledgement_sequence=acknowledgement_sequence,
                acknowledgement_digest=acknowledgement_digest,
            )

    async def open_remote_module_attempt(
        self,
        peer: AuthenticatedPeer,
        request: AuthorityPreparationMutationRequestV1,
        acknowledgement_sequence: int,
        acknowledgement_digest: str,
    ) -> ModuleAttemptPreparationRequestV1 | None:
        """Open/replay the authority-only 0146 receipt after PREPARE is journal-started."""
        async with self._connections() as conn, conn.transaction():
            row = await conn.execute(
                "SELECT open_external_boot_remote_module_attempt(%s,%s,%s,%s,%s,%s,%s,%s)::text",
                (
                    str(peer.incarnation_id),
                    request.authority_id,
                    request.generation,
                    acknowledgement_sequence,
                    acknowledgement_digest,
                    request.attempt_id,
                    request.operation_identity,
                    request.operation_digest,
                ),
            )
            result = await row.fetchone()
            if result is None or result[0] is None:
                return None
            # The closed model is strict: UUIDs parse only from JSON text, not from a dict.
            return ModuleAttemptPreparationRequestV1.model_validate_json(result[0])

    async def resolve_current_release_phase(
        self,
        peer: AuthenticatedPeer,
        request: AuthorityMutationRequestV1,
        acknowledgement_sequence: int,
        acknowledgement_digest: str,
    ) -> AuthorityBinding | None:
        operation = request.operation.value
        if operation not in {"recover", "cleanup"}:
            raise ValueError("release phase operation must be recover or cleanup")
        async with self._connections() as conn, conn.transaction():
            return await resolve_current_release_phase_authority_binding(
                conn,
                peer_incarnation_id=str(peer.incarnation_id),
                authority_id=request.authority_id,
                generation=request.generation,
                acknowledgement_sequence=acknowledgement_sequence,
                acknowledgement_digest=acknowledgement_digest,
                operation=operation,
            )

    async def resolve_current_teardown(
        self,
        peer: AuthenticatedPeer,
        request: AuthorityTeardownMutationRequestV1,
        acknowledgement_sequence: int,
        acknowledgement_digest: str,
        *,
        include_preparation_commit: bool = False,
    ) -> AuthorityTeardownSnapshot | None:
        """Resolve one ACK-fenced teardown binding and its immutable reservation snapshot."""
        async with (
            self._connections() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cursor,
        ):
            await cursor.execute(
                "SELECT * FROM resolve_current_external_boot_teardown_authority"
                "(%s, %s, %s, %s, %s)",
                (
                    str(peer.incarnation_id),
                    request.authority_id,
                    request.generation,
                    acknowledgement_sequence,
                    acknowledgement_digest,
                ),
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            snapshot = _teardown_snapshot(row, peer, request)
            if include_preparation_commit and request.provider_kind == "local-libvirt":
                binding = await self._with_preparation(conn, snapshot.binding)
                return replace(snapshot, binding=binding)
            return snapshot

    async def read_head(self, binding: AuthorityBinding) -> JournalHead | None:
        async with self._connections() as conn, conn.transaction():
            return await read_journal_head(conn, binding=binding)

    async def resolve_cleanup_evidence(
        self,
        peer: AuthenticatedPeer,
        binding: AuthorityBinding,
        request: AuthorityMutationRequestV1,
        acknowledgement_sequence: int,
        acknowledgement_digest: str,
        operation_nonce: str,
    ) -> AuthorityCleanupEvidenceContextV1 | None:
        async with self._connections() as conn, conn.transaction():
            row = await conn.execute(
                "SELECT cleanup_state,recovery_reference FROM "
                "read_authorized_remote_module_cleanup_evidence(" + ",".join(["%s"] * 16) + ")",
                (
                    str(peer.incarnation_id),
                    binding.authority_id,
                    binding.generation,
                    acknowledgement_sequence,
                    acknowledgement_digest,
                    binding.system_id,
                    binding.activation_id,
                    binding.run_id,
                    binding.plan_identity,
                    binding.purpose,
                    binding.operation.value,
                    binding.provider_kind,
                    binding.authority_instance,
                    binding.operation_identity,
                    binding.operation_digest,
                    operation_nonce,
                ),
            )
            found = await row.fetchone()
            if found is None:
                return None
            return AuthorityCleanupEvidenceContextV1(
                operation_identity=request.operation_identity,
                attempt_id=request.attempt_id,
                operation_nonce=operation_nonce,
                cleanup_state=found[0],
                recovery_reference_json=json.dumps(found[1], sort_keys=True, separators=(",", ":")),
            )

    async def acknowledge(
        self,
        peer: AuthenticatedPeer,
        binding: AuthorityBinding,
        request: AuthorityTakeoverRequestV1,
        acknowledgement: AuthorityAcknowledgementV1,
    ) -> AuthorityAcknowledgementV1 | None:
        """Project an exact journal acknowledgement into the trusted core transaction."""
        if (
            binding.peer_incarnation_id != str(peer.incarnation_id)
            or binding.authority_id != request.authority_id
            or binding.generation != request.generation
            or binding.system_id != request.system_id
            or binding.activation_id != request.activation_id
            or binding.run_id != request.run_id
            or binding.plan_identity != request.plan_identity
            or binding.purpose != request.purpose
            or binding.operation != request.operation
            or binding.provider_kind != request.provider_kind
            or binding.authority_instance != request.authority_instance
            or binding.operation_identity != request.operation_identity
            or binding.operation_digest != request.operation_digest
            or acknowledgement.authority_id != request.authority_id
            or acknowledgement.generation != request.generation
            or acknowledgement.system_id != request.system_id
        ):
            return None
        async with self._connections() as conn, conn.transaction():
            cursor = await conn.execute(
                "SELECT allocation_id, job_id, job_attempt, worker_incarnation "
                "FROM external_boot_authorities WHERE id = %s",
                (binding.authority_id,),
            )
            authority = await cursor.fetchone()
            if authority is None or str(authority[3]) != str(peer.incarnation_id):
                return None
            cursor = await conn.execute(
                "SELECT status, journal_sequence, journal_digest, "
                "positive_quiescence_digest FROM acknowledge_external_boot_authority("
                "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    request.authority_id,
                    request.generation,
                    authority[0],
                    request.activation_id,
                    request.run_id,
                    request.system_id,
                    request.plan_identity,
                    authority[1],
                    authority[2],
                    request.purpose,
                    request.provider_kind,
                    request.authority_instance,
                    str(peer.incarnation_id),
                    request.operation.value,
                    request.operation_identity,
                    request.operation_digest,
                    acknowledgement.journal_sequence,
                    acknowledgement.journal_digest,
                    acknowledgement.positive_quiescence_digest,
                ),
            )
            result = await cursor.fetchone()
            if result is None or result[0] != "applied":
                return None
            return AuthorityAcknowledgementV1(
                authority_id=request.authority_id,
                generation=request.generation,
                system_id=request.system_id,
                journal_sequence=result[1],
                journal_digest=result[2],
                positive_quiescence_digest=result[3],
            )

    async def advance(
        self,
        binding: AuthorityBinding,
        expected_sequence: int,
        expected_digest: str,
        record: JournalRecordV1,
    ) -> AdvanceStatus:
        async with self._connections() as conn, conn.transaction():
            return await advance_journal_head(
                conn,
                binding=binding,
                expected_sequence=expected_sequence,
                expected_digest=expected_digest,
                record=record,
            )

    async def publish_cleanup_quarantine(
        self,
        peer: AuthenticatedPeer,
        binding: AuthorityBinding,
        terminal: JournalRecordV1,
        observations: tuple[RecoveryObjectObservation, ...],
    ) -> None:
        """Publish bounded private receipt evidence only under the current terminal authority."""
        if terminal.system_id != binding.system_id or terminal.phase.value != "terminal":
            raise ValueError("cleanup quarantine terminal record does not match authority")
        objects = []
        for observation in observations:
            object_binding = observation.binding
            if (
                not observation.present
                or observation.managed
                or object_binding.binding.system_id != str(binding.system_id)
                or object_binding.binding.activation_id != str(binding.activation_id)
                or object_binding.binding.run_id != str(binding.run_id)
                or (
                    # A release retry publishes the adopted cleanup's receipt; migration 0186
                    # admits that identity only from this activation's own release lineage.
                    object_binding.operation_identity != binding.operation_identity
                    and binding.purpose != "release"
                )
            ):
                raise ValueError("cleanup quarantine receipt does not match current authority")
            identity = (
                "sha256:"
                + hashlib.sha256(
                    (
                        "kdive-recovery-quarantine-object-v1\0"
                        f"{object_binding.record_id}\0{object_binding.reference.ref}\0"
                        f"{object_binding.ownership_digest}\0{object_binding.mutation_journal_digest}"
                    ).encode()
                ).hexdigest()
            )
            objects.append(
                {
                    "id": str(object_binding.record_id),
                    "object_identity": identity,
                    "object_kind": object_binding.kind,
                    "object_reference": object_binding.reference.ref,
                    "ownership_digest": object_binding.ownership_digest,
                    "observed_digest": observation.observed_digest,
                    "operation_identity": object_binding.operation_identity,
                    "attempt_id": str(object_binding.attempt_id),
                    "mutation_journal_sequence": object_binding.mutation_journal_sequence,
                    "mutation_journal_digest": object_binding.mutation_journal_digest,
                    "reserved_bytes": object_binding.reserved_bytes,
                }
            )
        async with self._connections() as conn, conn.transaction():
            row = await conn.execute(
                "SELECT publish_external_boot_recovery_quarantine_authority(%s,%s,%s,%s,%s,%s,%s)",
                (
                    str(peer.incarnation_id),
                    binding.authority_id,
                    binding.generation,
                    binding.operation_identity,
                    terminal.sequence,
                    record_digest(terminal),
                    Jsonb(objects),
                ),
            )
            result = await row.fetchone()
        if result is None or result[0] != len(objects):
            raise RuntimeError("cleanup quarantine publication was not applied")


def _teardown_snapshot(
    row: dict[str, Any],
    peer: AuthenticatedPeer,
    request: AuthorityTeardownMutationRequestV1,
) -> AuthorityTeardownSnapshot:
    state = str(row["state"])
    if state != "current":
        raise ValueError("teardown snapshot authority binding does not match request")
    binding = AuthorityBinding(
        peer_incarnation_id=str(row["peer_incarnation_id"]),
        authority_id=_uuid(row["authority_id"]),
        generation=int(row["generation"]),
        system_id=_uuid(row["system_id"]),
        activation_id=_uuid(row["activation_id"]),
        run_id=_uuid(row["run_id"]),
        plan_identity=str(row["plan_identity"]),
        purpose=str(row["purpose"]),
        operation=AuthorityOperation(str(row["operation"])),
        provider_kind=str(row["provider_kind"]),
        authority_instance=str(row["authority_instance"]),
        operation_identity=str(row["operation_identity"]),
        operation_digest=str(row["operation_digest"]),
        state="current",
    )
    if (
        binding.peer_incarnation_id,
        binding.authority_id,
        binding.generation,
        binding.system_id,
        binding.activation_id,
        binding.run_id,
        binding.plan_identity,
        binding.purpose,
        binding.operation,
        binding.provider_kind,
        binding.authority_instance,
        binding.operation_identity,
        binding.operation_digest,
    ) != (
        str(peer.incarnation_id),
        request.authority_id,
        request.generation,
        request.system_id,
        request.activation_id,
        request.run_id,
        request.plan_identity,
        request.purpose,
        request.operation,
        request.provider_kind,
        request.authority_instance,
        request.operation_identity,
        request.operation_digest,
    ):
        raise ValueError("teardown snapshot authority binding does not match request")
    disposition = str(row["reservation_disposition"])
    if disposition not in {"pending", "ready", "released"}:
        raise ValueError("teardown snapshot reservation disposition is invalid")
    release = row["release_evidence"]
    return AuthorityTeardownSnapshot(
        binding=binding,
        reservation=AuthorityTeardownReservationV1(
            disposition=disposition,
            store_identity=OpaqueProviderRef(ref=str(row["store_identity"])),
            owner_key=OpaqueProviderRef(ref=str(row["owner_key"])),
            reserved_bytes=int(row["reserved_bytes"]),
        ),
        release_identity=(
            str(row["release_identity"]) if row["release_identity"] is not None else None
        ),
        release_evidence=(
            ExternalBootReleaseEvidenceV1.model_validate(release) if release is not None else None
        ),
    )


def _uuid(value: object) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))
