"""Shared worker claim, durable runner and role-scoped connection fixtures."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, cast

import psycopg
from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.domain.capacity.state import ExternalBootActivationState
from kdive.domain.external_boot_activation import ExternalBootActivation
from kdive.domain.external_boot_values import (
    RunningKernelObservation,
)
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.external_boot_models import (
    ExternalBootAuthorityMarkerV1,
    ExternalBootAuthorityResultV1,
)
from kdive.jobs.handlers.external_boot.ports import ExternalBootHandlerPorts
from kdive.jobs.handlers.external_boot.runner import (
    OperationContext,
    authority_ref,
    run_operation,
)
from kdive.providers.core.resolver import ProviderResolver
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.external_boot.routing import AuthorityReservationGeometry
from tests.jobs.handlers.external_boot.conftest import role_connection
from tests.jobs.handlers.external_boot.seeding import (
    RESERVED_BYTES,
    SeededCase,
    store_identity,
)
from tests.jobs.handlers.external_boot.support import build_job

ACTIVATING = frozenset({ExternalBootActivationState.ACTIVATING})
NO_EVIDENCE: frozenset[str] = frozenset()


async def _no_preconditions(
    _conn: AsyncConnection,
    _activation: ExternalBootActivation,
    _marker: ExternalBootAuthorityMarkerV1,
) -> Mapping[str, Any]:
    return {}


def _marker(case: SeededCase, **overrides: Any) -> ExternalBootAuthorityMarkerV1:
    return ExternalBootAuthorityMarkerV1.model_validate(case.marker | overrides)


def _job(case: SeededCase) -> Job:
    kind = JobKind.TEARDOWN if case.purpose == "teardown" else JobKind.BOOT
    key = "system_id" if kind is JobKind.TEARDOWN else "run_id"
    value = case.vehicle.system_id if kind is JobKind.TEARDOWN else case.vehicle.run_id
    job = build_job(
        kind,
        {
            key: str(value),
            "external_boot_authority_v1": case.marker,
            "external_boot_plan_v1": case.vehicle.plan.model_dump(mode="json", by_alias=True),
        },
    )
    return job.model_copy(
        update={
            "id": case.job_id,
            "attempt": case.attempt,
            "claim_number": case.attempt,
            "worker_id": case.worker_incarnation,
        }
    )


def _observe(context: OperationContext) -> RunningKernelObservation:
    recovery = context.activation.recovery_point
    assert recovery is not None
    assert context.port is not None
    return context.port.observe(recovery, authority_ref(context))


def _ports(
    case: SeededCase, *, resolver: ProviderResolver, acknowledger: object | None = None
) -> ExternalBootHandlerPorts:
    return ExternalBootHandlerPorts(
        resolver=resolver,
        incarnation_credential=SecretStr(case.credential),
        secret_registry=SecretRegistry(),
        acknowledger=cast(Any, acknowledger),
        reservation_geometry=lambda _binding: AuthorityReservationGeometry(
            store_identity(case.vehicle), RESERVED_BYTES, RESERVED_BYTES * 2
        ),
    )


async def _run(
    conn: AsyncConnection,
    case: SeededCase,
    *,
    ports: ExternalBootHandlerPorts,
    marker: ExternalBootAuthorityMarkerV1 | None = None,
    job: Job | None = None,
    require_activation_state: frozenset[ExternalBootActivationState] = ACTIVATING,
    require_activation_evidence: frozenset[str] = NO_EVIDENCE,
    require_preconditions: Callable[..., Awaitable[Mapping[str, Any]]] = _no_preconditions,
    call_port: Callable[[OperationContext], RunningKernelObservation | None] = _observe,
) -> tuple[OperationContext, RunningKernelObservation | None]:
    """Drive one operation and hand back what ``build_result`` was given.

    ``build_result`` returns a ``None`` the runner only passes through — Task 3 is about the
    admission order and the failure wrapping, and composing real evidence is the operation
    handlers' job. The cast is confined to this helper so no production path sees it.
    """
    captured: list[tuple[OperationContext, RunningKernelObservation | None]] = []

    def build(
        context: OperationContext, observation: RunningKernelObservation | None
    ) -> ExternalBootAuthorityResultV1:
        captured.append((context, observation))
        return cast(ExternalBootAuthorityResultV1, None)

    await run_operation(
        conn,
        _job(case) if job is None else job,
        marker or _marker(case),
        ports=ports,
        require_activation_state=require_activation_state,
        require_activation_evidence=require_activation_evidence,
        require_preconditions=require_preconditions,
        call_port=call_port,
        build_result=build,
    )
    return captured[0]


def _drive(migrated_url: str, body: Callable[..., Awaitable[None]], dsn: str | None = None) -> None:
    async def _main() -> None:
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as seed:
            if dsn is None:
                await body(seed, seed)
                return
            async with await role_connection(dsn) as worker:
                await body(seed, worker)

    asyncio.run(_main())
