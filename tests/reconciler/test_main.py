"""CLI wiring for the `python -m kdive reconciler` subcommand (issue #12)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator, Callable
from typing import cast

import pytest

from kdive.__main__ import build_parser
from kdive.assembly import ProcessAssembly
from kdive.observability.console_telemetry import ConsoleTelemetry
from kdive.observability.debug_session_telemetry import DebugSessionTelemetry
from kdive.observability.facade import Telemetry
from kdive.processes.runtime import (
    POOL_CLOSE_TIMEOUT_SECONDS,
    POOL_OPEN_TIMEOUT_SECONDS,
)
from kdive.providers.assembly.composition import ProviderComposition
from kdive.reconciler.loop import ReconcileConfig
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.store.assembly import ObjectStoreAssembly
from kdive.store.objectstore import ObjectStore


def _warm_open() -> list[str]:
    """The warm-up the runtime must perform: open, then take one connection (ADR-0449)."""
    return ["open", f"acquire(timeout={POOL_OPEN_TIMEOUT_SECONDS})"]


def _close() -> str:
    """Teardown, at the bounded timeout that keeps a stuck worker off the fail-fast path."""
    return f"close(timeout={POOL_CLOSE_TIMEOUT_SECONDS})"


def test_reconciler_subcommand_parses() -> None:
    args = build_parser().parse_args(["reconciler"])
    assert args.command == "reconciler"
    # No flag → None; the INFO default is supplied by the config registry, not argparse.
    assert args.log_level is None


def test_reconciler_subcommand_with_log_level() -> None:
    args = build_parser().parse_args(["--log-level", "DEBUG", "reconciler"])
    assert args.command == "reconciler"
    assert args.log_level == "DEBUG"


def _fake_telemetry() -> Telemetry:
    """A Telemetry the reconciler runner reaches for (providers + scrape reader)."""
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    from tests.support.otel import tracer_provider

    reader = InMemoryMetricReader()
    return Telemetry(
        logger_provider=LoggerProvider(),
        tracer_provider=tracer_provider(),
        meter_provider=MeterProvider(metric_readers=[reader]),
        scrape_reader=reader,
    )


def test_run_reconciler_builds_and_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_run_reconciler` opens a pool, constructs a Reconciler, runs, closes."""
    from kdive import __main__
    from kdive.providers.infra.reaping import NullCaptureReaper
    from kdive.reconciler import loop

    events: list[str] = []
    discovery_release = asyncio.Event()

    class _FakePool:
        # Mirrors the `AsyncConnectionPool` surface the runtime uses. Record the warm-up,
        # not just the open: the runtime must establish one connection at start (ADR-0449),
        # and a fake that discards that lets a revert to the cold default pass.
        async def open(self, wait: bool = False, timeout: float = 30.0) -> None:
            events.append("open" if not wait else f"open(wait=True, timeout={timeout})")

        @contextlib.asynccontextmanager
        async def connection(self, timeout: float | None = None) -> AsyncGenerator[object]:
            events.append(f"acquire(timeout={timeout})")
            yield object()

        async def close(self, timeout: float = 5.0) -> None:
            events.append(f"close(timeout={timeout})")

    monkeypatch.setattr("kdive.processes.reconciler.create_pool", lambda **kw: _FakePool())
    monkeypatch.setattr(
        "kdive.processes.reconciler.install_stop", lambda: __import__("asyncio").Event()
    )

    async def _no_serve(*a: object, **k: object) -> None:
        return None

    monkeypatch.setattr("kdive.health.aux_listener.serve_aux", _no_serve)
    monkeypatch.setattr(
        "kdive.health.processes.server.build_postgres_ping", lambda pool: lambda: None
    )

    class _FakeResolver:
        async def register_all_discovery(self, pool: object) -> None:
            events.append("discover-start")
            await discovery_release.wait()
            events.append("discover-end")

    expected_reaper = object()
    expected_resetter = object()
    expected_dump_volume_reaper = object()
    expected_capture_reapers = {"remote-libvirt": NullCaptureReaper()}
    expected_registry = SecretRegistry()
    sentinel_store = cast(ObjectStore, object())
    constructed: dict[str, object] = {}
    readiness_store_factory: Callable[[], object] | None = None

    def _fresh_readiness_store() -> object:
        return object()

    monkeypatch.setattr("kdive.store.objectstore.object_store_from_env", _fresh_readiness_store)

    def _capture_readiness_store_factory(**kwargs: object) -> object:
        nonlocal readiness_store_factory
        readiness_store_factory = cast(Callable[[], object], kwargs["object_store_factory"])
        return object()

    monkeypatch.setattr(
        "kdive.health.processes.worker.build_worker_probe", _capture_readiness_store_factory
    )

    class _FakeConsoleHosting:
        def __init__(self) -> None:
            self.registry = object()
            self.is_leader = False

        async def run(self, stop: asyncio.Event) -> None:
            events.append("hosting-run")
            await stop.wait()

        async def close(self) -> None:
            events.append("hosting-close")

    expected_hosting = _FakeConsoleHosting()

    class _FakeProviderComposition:
        def __init__(
            self, *, secret_registry: SecretRegistry | None = None, object_store: object
        ) -> None:
            assert secret_registry is expected_registry
            constructed["object_store"] = object_store

        def build_provider_resolver(self) -> _FakeResolver:
            return _FakeResolver()

        def build_reconciler_reaper(self) -> object:
            return expected_reaper

        def build_reconciler_transport_resetter(self) -> object:
            return expected_resetter

        def build_reconciler_dump_volume_reaper(self) -> object:
            return expected_dump_volume_reaper

        def build_reconciler_capture_reapers(self) -> object:
            return expected_capture_reapers

        async def build_reconciler_console_hosting(
            self,
            *,
            enable_remote_libvirt: bool | None = None,
            console_telemetry: object | None = None,
        ) -> _FakeConsoleHosting:
            del enable_remote_libvirt
            # Capture rather than discard: the runner builds this instance from the
            # process meter, so a fake that drops it lets the wiring go dead unseen.
            constructed["console_telemetry"] = console_telemetry
            return expected_hosting

    provider_composition = _FakeProviderComposition(
        secret_registry=expected_registry, object_store=sentinel_store
    )
    monkeypatch.setattr(
        "kdive.processes.reconciler.build_process_assembly",
        lambda _registry: ProcessAssembly(
            ObjectStoreAssembly(sentinel_store),
            cast(ProviderComposition, provider_composition),
        ),
    )

    def _fake_init(self: object, pool: object, reaper: object, **kw: object) -> None:
        constructed["reaper"] = reaper
        config = cast(ReconcileConfig, kw["config"])
        constructed["resetter"] = config.resetter
        constructed["records_host_ids"] = config.records_host_ids
        constructed["dump_volume_reaper"] = config.dump_volume_reaper
        constructed["capture_reapers"] = config.capture_reapers
        constructed["debug_session_telemetry"] = config.debug_session_telemetry
        constructed["system_object_hosting_gate"] = config.system_object_hosting_gate
        constructed["upload_store"] = config.upload_store
        constructed["image_store"] = config.image_store

    async def _fake_run(self: object, stop: object) -> None:
        events.append("run")
        discovery_release.set()
        await asyncio.sleep(0)

    monkeypatch.setattr(loop.Reconciler, "__init__", _fake_init)
    monkeypatch.setattr(loop.Reconciler, "run", _fake_run)

    asyncio.run(__main__._run_reconciler(expected_registry, _fake_telemetry()))

    assert events[:2] == _warm_open()
    assert events[-1] == _close()
    assert "discover-end" in events
    assert events.index("run") < events.index("discover-end")
    assert constructed["reaper"] is expected_reaper
    assert constructed["resetter"] is expected_resetter
    assert constructed["records_host_ids"] is True
    assert constructed["dump_volume_reaper"] is expected_dump_volume_reaper
    assert constructed["capture_reapers"] is expected_capture_reapers
    assert constructed["system_object_hosting_gate"] is expected_hosting
    assert constructed["object_store"] is sentinel_store
    assert constructed["upload_store"] is sentinel_store
    assert constructed["image_store"] is sentinel_store
    assert readiness_store_factory is not None
    assert readiness_store_factory() is not readiness_store_factory()

    # Assembly must hand both telemetry planes a *live* instance built from the process
    # meter. Both classes default to a no-op `.disabled()` elsewhere, so asserting the
    # object merely exists would pass for silently dead instrumentation (issue #1705).
    console_telemetry = constructed["console_telemetry"]
    assert isinstance(console_telemetry, ConsoleTelemetry)
    assert console_telemetry.enabled
    debug_session_telemetry = constructed["debug_session_telemetry"]
    assert isinstance(debug_session_telemetry, DebugSessionTelemetry)
    assert debug_session_telemetry.enabled
