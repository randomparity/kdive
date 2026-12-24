"""Integration test: handler provider-kind tag flows into WorkerTelemetry (ADR-0191 F).

The contextvar tag is what connects a handler to the provider-op series; a handler that
forgets ``set_provider_kind`` silently emits nothing with green unit tests. This test drives
a claimed teardown job inside a ``WorkerTelemetry.job_span`` backed by an
``InMemoryMetricReader``, then asserts ``kdive.provider.op.duration`` emits with
``provider="local-libvirt"``.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID, uuid4

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from kdive.domain.capacity.state import SystemState
from kdive.domain.operations.jobs import JobKind
from kdive.jobs.handlers.systems import teardown_handler
from kdive.jobs.payloads import Authorizing, TeardownPayload
from kdive.jobs.provider_context import clear_provider_kind
from kdive.jobs.worker_telemetry import WorkerTelemetry
from tests.mcp.systems_support import provider_resolver
from tests.reconciler.conftest import connect, seed_system
from tests.support.object_store import INERT_OBJECT_STORE
from tests.support.otel import tracer_provider
from tests.support.worker_fence import enqueue_and_claim, run_claimed

_AUTHORIZING = Authorizing(principal="u", agent_session="s", project="proj")


class _FakeTeardown:
    def __init__(self) -> None:
        self.teardown_calls: list[str] = []

    def teardown(self, domain_name: str) -> None:
        self.teardown_calls.append(domain_name)


async def _tear_down(
    url: str, telemetry: WorkerTelemetry, *, stored_name: str | None, exists: bool = True
) -> tuple[UUID, list[str], str | None]:
    """Run a claimed teardown and return its System, the domains torn down and the result."""
    provisioner = _FakeTeardown()
    async with await connect(url) as conn:
        system_id = uuid4()
        if exists:
            system_id = await seed_system(conn, system_state=SystemState.READY)
            await conn.execute("UPDATE systems SET domain_name = %s", (stored_name,))
        payload = TeardownPayload(system_id=str(system_id))
        job = await enqueue_and_claim(conn, JobKind.TEARDOWN, payload, _AUTHORIZING, "teardown")
        clear_provider_kind()
        with telemetry.job_span("teardown") as span:
            result = await run_claimed(
                teardown_handler,
                conn,
                job,
                resolver=provider_resolver(provisioner=provisioner),
                artifact_store=INERT_OBJECT_STORE,
            )
            span.set_outcome("ok")
    return system_id, provisioner.teardown_calls, result


def _telemetry() -> tuple[WorkerTelemetry, InMemoryMetricReader]:
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("test")
    return WorkerTelemetry(tracer=tracer_provider().get_tracer("test"), meter=meter), reader


def _provider_points(reader: InMemoryMetricReader) -> list[Any]:
    data = reader.get_metrics_data()
    return [
        point
        for resource in (data.resource_metrics if data else ())
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == "kdive.provider.op.duration"
        for point in metric.data.data_points
    ]


@pytest.mark.parametrize("stored_name", ["kdive-custom-stored-name", None])
def test_teardown_handler_tags_provider_kind_and_metric_is_emitted(
    migrated_url: str, stored_name: str | None
) -> None:
    """The handler's set_provider_kind call is visible in the provider-op series.

    This proves the contextvar signal flows from handler → WorkerTelemetry._record: if the handler
    forgot ``set_provider_kind``, the assertion would fail. The provider is given the stored domain
    name, or the derived one when the System has none.
    """
    telemetry, reader = _telemetry()
    system_id, torn_down, result = asyncio.run(
        _tear_down(migrated_url, telemetry, stored_name=stored_name)
    )
    points = _provider_points(reader)
    assert points, "kdive.provider.op.duration was not emitted — handler did not tag provider kind"
    assert points[0].attributes["provider"] == "local-libvirt"
    assert points[0].attributes["job_kind"] == "teardown"
    assert torn_down == [stored_name or f"kdive-{system_id}"]
    assert result == str(system_id)


def test_teardown_handler_returns_none_when_system_missing(migrated_url: str) -> None:
    """A missing System short-circuits to ``None`` and never touches the provider."""
    telemetry, reader = _telemetry()
    _, torn_down, result = asyncio.run(
        _tear_down(migrated_url, telemetry, stored_name=None, exists=False)
    )
    assert result is None
    assert torn_down == []
    assert _provider_points(reader) == []
