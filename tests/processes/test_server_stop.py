"""Stop a real server process while its debugger is attached to guests (#3989)."""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import signal
import socket
import threading
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastmcp.server.auth.providers.jwt import JWTVerifier

from kdive.domain.catalog.resources import ResourceKind
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.debug.operations.runtime import DebugRuntimeResolver
from kdive.processes.server import run_server
from kdive.providers.ports.debug import GdbController, GdbMiAttachment, GdbMiEngine
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.mcp.conftest import AUDIENCE, ISSUER, make_keypair
from tests.mcp.debug.session_support import (
    live_session,
    request_context,
    unrecorded_runtime,
)

_IDLE = "11111111-1111-4111-8111-111111111111"


def _attached(session: str, root: Path) -> GdbMiAttachment:
    return GdbMiAttachment(Mock(spec=GdbController), session, 1, root / session)


def _serve(dsn: str, port: int, root: Path, events: Any, early: bool) -> None:
    """Run the server with two fake gdb sessions, one of them in a call."""
    os.environ |= {"KDIVE_DATABASE_URL": dsn, "KDIVE_HEALTH_BIND_ADDR": "127.0.0.1:0"}
    session = live_session()
    verifier = JWTVerifier(public_key=make_keypair().public_key, issuer=ISSUER, audience=AUDIENCE)

    def detach(attachment: GdbMiAttachment) -> None:
        time.sleep(1)  # without the handler of the server the process is dead by then
        events.put("idle left" if attachment.rsp_host == _IDLE else "busy left")

    engine = cast(GdbMiEngine, Mock(detach=detach))
    runtime = unrecorded_runtime(engine=engine, attach=Mock(), transcript_dir=root)
    for name in (_IDLE, str(session.id)):
        runtime._registry.register(name, _attached(name, root))
    lifespan = DebugRuntimeResolver.lifespan

    def call(*_: object) -> ToolResponse:
        events.put("in the call")
        time.sleep(4)
        events.put("call done")
        return ToolResponse.success("s", "live")

    async def make_call() -> None:
        async with runtime.lock_for(str(session.id)):
            await runtime.run(session, call, request_context())

    @asynccontextmanager
    async def with_sessions(
        owner: DebugRuntimeResolver, *args: Any, **kwargs: Any
    ) -> AsyncGenerator[None]:
        owner._runtimes[(ResourceKind.LOCAL_LIBVIRT, None)] = runtime
        with patch.object(runtime, "sweep_once", AsyncMock()):
            async with lifespan(owner, *args, **kwargs):
                running = asyncio.create_task(make_call())
                if early:
                    await asyncio.sleep(0.5)  # until the call runs
                    signal.raise_signal(signal.SIGTERM)
                try:
                    yield
                finally:
                    await running  # as uvicorn waits for the calls of its clients

    telemetry = Mock(scrape_reader=None)
    with (
        patch.object(DebugRuntimeResolver, "lifespan", with_sessions),
        patch("kdive.mcp.assembly.app.build_verifier", Mock(return_value=verifier)),
        patch("kdive.store.assembly.object_store_from_env", Mock()),
    ):
        asyncio.run(run_server("127.0.0.1", port, SecretRegistry(), telemetry, trace_enabled=False))
    events.put("ended")


def _wait_until_it_serves(port: int) -> None:
    while True:
        try:
            socket.create_connection(("127.0.0.1", port), 1).close()
            return
        except OSError:
            time.sleep(0.05)


@pytest.mark.parametrize("early", [False, True])
def test_at_the_stop_signal_gdb_leaves_every_guest(
    migrated_url: str, tmp_path: Path, early: bool
) -> None:
    """Also at a signal that comes before the server serves, and at once for an unused session."""
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    context = multiprocessing.get_context("spawn")
    events = context.Queue()
    server = context.Process(target=_serve, args=(migrated_url, port, tmp_path, events, early))
    server.start()
    try:
        assert events.get(timeout=60) == "in the call"
        if not early:
            _limited(lambda: _wait_until_it_serves(port))
            assert server.pid is not None
            os.kill(server.pid, signal.SIGTERM)
        told = [events.get(timeout=20) for _ in range(4)]
        assert told == ["idle left", "call done", "busy left", "ended"]
        server.join(20)
        assert server.exitcode == 0
    finally:
        if server.is_alive():
            server.kill()
        server.join(10)


def _limited(wait: Callable[[], None]) -> None:
    waiting = threading.Thread(target=wait, daemon=True)
    waiting.start()
    waiting.join(20)
    assert not waiting.is_alive(), "the server does not serve"
