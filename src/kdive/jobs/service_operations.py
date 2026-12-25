"""Jobs-layer implementation of application-service job ports."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from psycopg import AsyncConnection

from kdive.db.locks import LockScope, advisory_xact_lock
from kdive.db.repositories import SYSTEMS, ObjectNotFound
from kdive.domain.capacity.state import JobState
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs import queue
from kdive.jobs.context import authorizing
from kdive.jobs.payloads import SystemPayload
from kdive.providers.system_authority.protocol import AuthoritySystemMarkerV1
from kdive.security import audit
from kdive.security.authz.context import RequestContext
from kdive.services.systems.authority_owned import (
    authority_system_binding,
    enqueue_control_teardown,
)


@dataclass(frozen=True, slots=True)
class JobOperations:
    """Translate service-level lifecycle intent into queue records."""

    async def enqueue_provision(
        self,
        conn: AsyncConnection,
        ctx: RequestContext,
        *,
        project: str,
        allocation_id: UUID,
        system_id: UUID,
        authority_marker: AuthoritySystemMarkerV1 | None = None,
    ) -> Job:
        return await queue.enqueue(
            conn,
            JobKind.PROVISION,
            SystemPayload(system_id=str(system_id), authority_system_v1=authority_marker),
            authorizing(ctx, project),
            f"{allocation_id}:provision",
        )

    async def enqueue_teardown(
        self,
        conn: AsyncConnection,
        ctx: RequestContext,
        *,
        project: str,
        system_id: UUID,
    ) -> Job:
        async with advisory_xact_lock(conn, LockScope.SYSTEM, system_id):
            system = await SYSTEMS.get(conn, system_id)
            if system is None:
                raise ObjectNotFound("system", system_id)
            # The close has nothing else that removes the System: an ended teardown is not repeated
            # by itself, and a rebuild would even become ready afterwards (#3941). A teardown that
            # the provider-host authority owns is restarted only by a teardown tool (ADR-0620).
            binding = await authority_system_binding(conn, system_id)
            authority_owned = binding is not None and binding.ownership_state != "activated"
            prior = await queue.get_by_dedup_key(conn, f"{system_id}:teardown")
            job = await enqueue_control_teardown(
                conn,
                system,
                authorizing(ctx, project),
                recycle=queue.JobRecyclePolicy.NEVER
                if authority_owned
                else queue.JobRecyclePolicy.FAILED_OR_CANCELED,
            )
            if prior is not None and job.state is JobState.QUEUED and prior.state is not job.state:
                # A restarted job keeps its first requester (ADR-0447), so record this one.
                await audit.record(
                    conn,
                    ctx,
                    audit.AuditEvent(
                        tool="investigations.close",
                        object_kind="systems",
                        object_id=system_id,
                        transition="teardown:recycled",
                        args={"system_id": str(system_id), "job_id": str(job.id)},
                        project=project,
                    ),
                )
            return job

    async def find_by_dedup_key(self, conn: AsyncConnection, dedup_key: str) -> Job | None:
        return await queue.get_by_dedup_key(conn, dedup_key)

    async def latest_succeeded_for_system(
        self, conn: AsyncConnection, kind: JobKind, system_id: UUID
    ) -> Job | None:
        return await queue.latest_succeeded_job_for_system(conn, kind, system_id)
