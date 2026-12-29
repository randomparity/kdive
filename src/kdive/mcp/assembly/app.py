"""FastMCP application assembly facade."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import JWTVerifier
from opentelemetry import metrics, trace
from opentelemetry.metrics import Meter
from opentelemetry.trace import Tracer
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

from kdive.assembly import ProcessAssembly, build_process_assembly
from kdive.mcp.assembly.tool_registration import AppAssembly, build_plane_registrars
from kdive.mcp.auth import build_verifier
from kdive.mcp.exposure import gateway_enabled
from kdive.mcp.middleware.binding_errors import BindingErrorMiddleware
from kdive.mcp.middleware.compact import CompactResponseMiddleware
from kdive.mcp.middleware.denial_audit import DenialAuditMiddleware
from kdive.mcp.middleware.doc_exposure import DocExposureMiddleware
from kdive.mcp.middleware.exposure import ToolExposureMiddleware
from kdive.mcp.middleware.server_fault import ServerFaultMiddleware
from kdive.mcp.middleware.telemetry import TelemetryMiddleware
from kdive.mcp.middleware.usage import UsageTrackingMiddleware
from kdive.mcp.schema.schema_advertising import advertise_envelope_output_schema
from kdive.mcp.schema.tool_index import build_instructions
from kdive.mcp.tools.debug.operations.runtime import DebugRuntimeResolver
from kdive.mcp.verbosity import compact_responses_enabled
from kdive.observability.debug_session_telemetry import DebugSessionTelemetry
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.services.debug.changes import DebugChanges
from kdive.worker_lifecycle.contracts import WorkerDeathVerifier

_log = logging.getLogger(__name__)


def build_app_from_assembly(
    pool: AsyncConnectionPool,
    *,
    process_assembly: ProcessAssembly,
    verifier: JWTVerifier | None = None,
    tracer: Tracer | None = None,
    meter: Meter | None = None,
    worker_death_verifier: WorkerDeathVerifier | None = None,
    service_credential: SecretStr | None = None,
    stop: asyncio.Event | None = None,
) -> FastMCP:
    """Construct the FastMCP app and register every plane's tools.

    Args:
        pool: The Postgres pool the recording middlewares and tool handlers write through.
        verifier: Token verifier; defaults to the configured one.
        process_assembly: Completed provider/object-store/lifecycle wiring.
        tracer: Span emitter for ``TelemetryMiddleware``; defaults to the process-global
            tracer. Injectable per ADR-0487 so telemetry can be observed for one app.
        meter: RED-metric emitter for ``TelemetryMiddleware``; defaults to the
            process-global meter, on the same terms as ``tracer``.
        worker_death_verifier: Optional override for
            ``process_assembly.worker_death_verifier``. When configured, build-use recovery tools
            are registered. This is only a registration marker; recovery requires the
            witness's durable exact-holder termination row (ADR-0722).
        service_credential: Names this start of the server as the owner of the changes that its
            debugger makes, or ``None`` where no witness recorded the start (ADR 0902).
        stop: Set at the stop signal of the process, so that the debugger leaves the guests at once.

    Returns:
        The assembled FastMCP app.
    """
    process = process_assembly
    stores = process.object_stores
    composition = process.providers
    resolver = composition.build_provider_resolver()
    runtime = DebugRuntimeResolver(resolver, changes=DebugChanges(pool, service_credential))

    @asynccontextmanager
    async def debug_lifespan(_app: FastMCP) -> AsyncGenerator[dict[str, object]]:
        async with runtime.lifespan(pool, stop):
            yield {}

    app: FastMCP = FastMCP(
        name="kdive",
        lifespan=debug_lifespan,
        auth=verifier or build_verifier(),
        instructions=build_instructions(gateway_enabled()),
    )
    app.add_middleware(CompactResponseMiddleware())  # first == outermost (ADR-0314)
    if compact_responses_enabled():
        _log.info("compact_responses enabled")
    # Both handles default to the process globals the observability facade installs, and
    # are overridable per app (ADR-0487): the OTel globals are set-once per process, so an
    # app's telemetry is otherwise only observable by mutating state every other app in the
    # process shares.
    effective_meter = meter or metrics.get_meter("kdive.mcp")
    app.add_middleware(
        TelemetryMiddleware(
            tracer=tracer or trace.get_tracer("kdive.mcp"),
            meter=effective_meter,
        )
    )
    app.add_middleware(UsageTrackingMiddleware(pool, secret_registry=composition.secret_registry))
    app.add_middleware(ToolExposureMiddleware(resolver))
    app.add_middleware(DocExposureMiddleware())
    app.add_middleware(DenialAuditMiddleware(pool))
    app.add_middleware(BindingErrorMiddleware())
    app.add_middleware(ServerFaultMiddleware())  # innermost (ADR-0709)

    assembly = AppAssembly(
        resolver=resolver,
        debug_runtime=runtime,
        secret_registry=composition.secret_registry,
        reaper=composition.build_reconciler_reaper(),
        dump_volume_reaper=composition.build_reconciler_dump_volume_reaper(),
        capture_reapers=composition.build_reconciler_capture_reapers(),
        object_stores=stores,
        debug_session_telemetry=DebugSessionTelemetry(meter=effective_meter),
        worker_death_verifier=(
            worker_death_verifier
            if worker_death_verifier is not None
            else process.worker_death_verifier
        ),
    )
    for register in build_plane_registrars(assembly):
        register(app, pool)
    advertise_envelope_output_schema(app)
    return app


def build_app(
    pool: AsyncConnectionPool,
    *,
    verifier: JWTVerifier | None = None,
    secret_registry: SecretRegistry,
    tracer: Tracer | None = None,
    meter: Meter | None = None,
    worker_death_verifier: WorkerDeathVerifier | None = None,
    service_credential: SecretStr | None = None,
    stop: asyncio.Event | None = None,
) -> FastMCP:
    """Construct the production FastMCP app from environment-backed process assembly."""
    return build_app_from_assembly(
        pool,
        process_assembly=build_process_assembly(secret_registry),
        verifier=verifier,
        tracer=tracer,
        meter=meter,
        worker_death_verifier=worker_death_verifier,
        service_credential=service_credential,
        stop=stop,
    )
