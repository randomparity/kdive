"""Shared job attribution helpers for MCP tools and worker handlers."""

from __future__ import annotations

from kdive.domain.operations.jobs import Job
from kdive.jobs.payloads import Authorizing, load_authorizing
from kdive.providers.core.invocation import ProviderInvocation
from kdive.security.authz.context import RequestContext


def invocation_from_job(job: Job) -> ProviderInvocation:
    """Carry exactly the claimed Job identity and durable attempt into Resource binding."""
    return ProviderInvocation(
        identity=job.id, attempt=job.attempt, claim_number=job.claim_number, origin="queued"
    )


def authorizing(ctx: RequestContext, project: str) -> Authorizing:
    return Authorizing(principal=ctx.principal, agent_session=ctx.agent_session, project=project)


def context_from_job(job: Job, project: str) -> RequestContext:
    auth = load_authorizing(job)
    return RequestContext(
        principal=auth.principal,
        agent_session=auth.agent_session,
        projects=(project,),
        roles={},
    )
