"""The shutdown check of a call on an attached gdb waits for a thread, as an attach does (#3946)."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from kdive.domain.errors import CategorizedError
from kdive.providers.ports.debug import GdbMiAttachment
from tests.mcp.debug.session_support import live_session, request_context, unrecorded_runtime


def test_a_shutdown_that_begins_while_a_call_waits_for_a_thread_refuses_it(tmp_path: Path) -> None:
    session, op = live_session(), Mock()
    runtime = unrecorded_runtime(engine=Mock(), attach=Mock(), transcript_dir=tmp_path)
    runtime._registry.register(
        str(session.id), GdbMiAttachment(Mock(), "127.0.0.1", 1, tmp_path / "transcript")
    )

    async def drive() -> None:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))  # closed with the loop
        release = threading.Event()
        busy = loop.run_in_executor(None, release.wait, 30)
        try:
            call = asyncio.create_task(runtime.run(session, op, request_context()))
            for _ in range(5):
                await asyncio.sleep(0)
            assert not call.done(), "the call did not wait for a thread"
            runtime.begin_close()
        finally:
            release.set()
        with pytest.raises(CategorizedError, match="shutting down"):
            await call
        await busy
        op.assert_not_called()

    asyncio.run(drive())
