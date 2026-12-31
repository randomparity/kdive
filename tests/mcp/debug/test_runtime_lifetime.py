"""Attachment ownership and cancellation proofs without a database or GDB process."""

import asyncio
import threading
from collections.abc import Callable
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import UUID, uuid4

import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.catalog.read_model import ArtifactReadRef
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import DebugSession
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.debug.operations import runtime as ops
from kdive.mcp.tools.debug.operations.runtime import DebugEngineRuntime
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.ports.debug import GdbController, GdbMiAttachment, GdbMiEngine
from kdive.providers.shared.debug_common.gdbmi.policy import debuginfo
from tests.mcp.debug.session_support import (
    idle_changes,
    live_session,
    request_context,
    unrecorded_runtime,
)


def test_reap_kills_gdb_before_removing_staged_symbols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(debuginfo.tempfile, "tempdir", str(tmp_path))
    paths: list[Path] = []
    controller = Mock(spec=GdbController)
    controller.kill.side_effect = lambda: paths[0].read_bytes()
    attachment = GdbMiAttachment(controller, "127.0.0.1", 1, tmp_path / "transcript")

    def attach(path: Path) -> GdbMiAttachment:
        paths.append(path)
        return attachment

    resolver = debuginfo.DebuginfoResolver(
        read_debuginfo_ref=lambda _: ArtifactReadRef("key", None), fetch_object=lambda _: b"symbols"
    )
    debuginfo.stage_and_attach(run_id="r", attach=attach, resolver=resolver)
    runtime = unrecorded_runtime(
        engine=cast(GdbMiEngine, Mock()), attach=Mock(), transcript_dir=tmp_path
    )
    runtime._registry.register("session", attachment)
    runtime.reap("session")
    controller.kill.assert_called_once()
    assert not paths[0].parent.exists()


def _owned(tmp_path: Path) -> tuple[DebugEngineRuntime, GdbMiAttachment]:
    root = tmp_path / "symbols"
    root.mkdir()
    attachment = GdbMiAttachment(
        Mock(spec=GdbController), "127.0.0.1", 1, tmp_path / "transcript", staging_dir=root
    )
    runtime = unrecorded_runtime(
        engine=cast(GdbMiEngine, Mock()),
        attach=Mock(return_value=attachment),
        transcript_dir=tmp_path,
    )
    return runtime, attachment


async def _call(
    runtime: DebugEngineRuntime,
    session: DebugSession,
    op: Callable[[GdbMiEngine, GdbMiAttachment], ToolResponse],
) -> ToolResponse:
    async with runtime.lock_for(str(session.id)):  # as the tools do
        return await runtime.run(session, op, request_context())


def _owner(runtime: DebugEngineRuntime) -> ops.DebugRuntimeResolver:
    owner = ops.DebugRuntimeResolver(cast(ProviderResolver, Mock()), changes=idle_changes())
    owner._runtimes[(ResourceKind.LOCAL_LIBVIRT, None)] = runtime
    return owner


def _pool(row: tuple[str] | None = None) -> AsyncConnectionPool:
    pool = MagicMock()
    connection, cursor = MagicMock(), MagicMock()
    pool.connection.return_value.__aenter__.return_value = connection
    connection.cursor.return_value.__aenter__.return_value = cursor
    cursor.execute = AsyncMock()
    cursor.fetchone = AsyncMock(return_value=row)
    return cast(AsyncConnectionPool, pool)


def test_cached_debug_engine_does_not_reuse_operation_invocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from kdive.profiles.provisioning import ProvisioningProfile
    from kdive.providers.core.invocation import ProviderInvocation
    from kdive.providers.core.resolver import ProviderBinding
    from kdive.providers.fault_inject.composition import build_runtime
    from kdive.providers.fault_inject.faulting.engine import FaultEngine, FaultPlane
    from kdive.providers.fault_inject.lifecycle.faulted import FaultedProvisioning

    template = build_runtime(
        invocation=ProviderInvocation.synchronous(),
        engine=FaultEngine(seed=73, fault_rate={"provision": 0.0}, max_latency_s={}),
    )
    owner = ops.DebugRuntimeResolver(
        ProviderResolver({ResourceKind.FAULT_INJECT: template}), changes=idle_changes()
    )
    first = ProviderInvocation(identity=uuid4(), attempt=2, claim_number=2, origin="queued")
    invocations = (first, replace(first, attempt=3, claim_number=3))
    bindings = [
        ProviderBinding(
            ResourceKind.FAULT_INJECT,
            template.for_resource("r1", invocation=invocation),
            "r1",
        )
        for invocation in invocations
    ]
    cached = [owner.runtime_for_binding(binding) for binding in bindings]
    assert cached[0] is cached[1]
    assert isinstance(cached[0], DebugEngineRuntime)
    assert template.debug is not None
    assert cached[0].engine is template.debug.engine
    assert cached[0]._attach is template.debug.attach_seam
    observed: list[int] = []
    decide = FaultEngine.decide

    def observe(engine: FaultEngine, *, system_id: UUID, plane: FaultPlane, attempt: int):
        observed.append(attempt)
        return decide(engine, system_id=system_id, plane=plane, attempt=attempt)

    monkeypatch.setattr(FaultEngine, "decide", observe)
    for binding, invocation in zip(bindings, invocations, strict=True):
        port = binding.runtime.provisioner
        assert isinstance(port, FaultedProvisioning)
        assert port._invocation == invocation
        # One System each: a second guest of one System would be refused (#3949).
        port.provision(uuid4(), cast(ProvisioningProfile, object()))
    assert observed == [2, 3]


@pytest.mark.parametrize("kill_fails", [False, True])
def test_reap_retains_owner_until_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kill_fails: bool
) -> None:
    runtime, attachment = _owned(tmp_path)
    runtime._registry.register("s", attachment)
    controller = cast(Mock, attachment.controller)
    if kill_fails:
        controller.kill.side_effect = [OSError("synthetic"), None]
    else:
        original = ops.shutil.rmtree
        failures = iter([True, False])

        def remove(path: Path) -> None:
            if next(failures):
                raise OSError("synthetic")
            original(path)

        monkeypatch.setattr(ops.shutil, "rmtree", remove)
    with pytest.raises(OSError, match="synthetic"):
        runtime.reap("s")
    assert runtime._registry.get("s") is attachment
    assert attachment.staging_dir is not None and attachment.staging_dir.exists()
    runtime.reap("s")
    assert runtime._registry.get("s") is None and not attachment.staging_dir.exists()
    assert controller.kill.call_count == (2 if kill_fails else 1)


@pytest.mark.parametrize("row", [None, ("detached",), ("live",)])
def test_owner_sweep_observes_durable_state(tmp_path: Path, row: tuple[str] | None) -> None:
    runtime, attachment = _owned(tmp_path)
    sid = str(uuid4())
    runtime._registry.register(sid, attachment)
    asyncio.run(_owner(runtime).sweep_once(_pool(row)))
    assert attachment.staging_dir is not None
    assert attachment.staging_dir.exists() == (row == ("live",))


def test_owner_outage_and_pending_retry(tmp_path: Path) -> None:
    runtime, attachment = _owned(tmp_path)
    sid = str(uuid4())
    runtime._registry.register(sid, attachment)
    pool = _pool()
    cast(MagicMock, pool).connection.side_effect = OSError("synthetic")
    owner = _owner(runtime)
    asyncio.run(owner.sweep_once(pool))
    assert runtime._registry.get(sid) is attachment
    attachment.cleanup_pending = True
    asyncio.run(owner.sweep_once(pool))
    assert runtime._registry.get(sid) is None


def test_shutdown_lets_gdb_leave_every_guest_at_the_same_time(tmp_path: Path) -> None:
    owner = ops.DebugRuntimeResolver(cast(ProviderResolver, Mock()), changes=idle_changes())
    together = threading.Barrier(2, timeout=30)
    attachments = []
    for number in ("1", "2"):
        (tmp_path / number).mkdir()
        runtime, attachment = _owned(tmp_path / number)
        cast(Mock, runtime.engine).detach.side_effect = lambda _attachment: together.wait()
        runtime._registry.register(str(uuid4()), attachment)
        owner._runtimes[(ResourceKind.LOCAL_LIBVIRT, number)] = runtime
        attachments.append((runtime, attachment))

    async def check() -> None:
        with patch.object(DebugEngineRuntime, "sweep_once", AsyncMock()):
            async with owner.lifespan(_pool()):
                pass

    asyncio.run(check())
    for runtime, attachment in attachments:
        cast(Mock, runtime.engine).detach.assert_called_once_with(attachment)
        assert not attachment.failed
        cast(Mock, attachment.controller).kill.assert_called_once()


@pytest.mark.parametrize("variant", ["upper", "hex"])
def test_variant_identity_cancellation_and_waiters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variant: str
) -> None:
    async def check() -> None:
        runtime, attachment = _owned(tmp_path)
        session = live_session()
        key = str(session.id)
        monkeypatch.setattr(ops, "_live_session", AsyncMock(return_value=session))
        entered, release = threading.Event(), threading.Event()

        def work(_engine: GdbMiEngine, _attachment: GdbMiAttachment) -> ToolResponse:
            entered.set()
            assert release.wait(30)
            return ToolResponse.success(key, "live")

        raw = key.upper() if variant == "upper" else session.id.hex
        task = asyncio.create_task(
            ops.run_engine_op_with_runtime(_pool(), request_context(), raw, runtime, work)
        )
        waiter = None
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            lock = runtime.lock_for(key)
            assert lock.locked()

            async def reap() -> None:
                async with lock:
                    runtime.reap(key)

            waiter = asyncio.create_task(reap())
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not waiter.done() and lock.locked()
            assert runtime.lock_for(key) is lock
        finally:
            release.set()
            if not task.done() and not task.cancelling():
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            if waiter is not None:
                await waiter
        assert attachment.staging_dir is not None and not attachment.staging_dir.exists()

    asyncio.run(check())


def test_a_long_sweep_does_not_delay_the_shutdown(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def check() -> None:
        runtime, attachment = _owned(tmp_path)
        runtime._registry.register(str(uuid4()), attachment)
        with (
            patch.object(runtime, "sweep_once", lambda _pool: asyncio.sleep(3)),
            patch.object(ops, "_SHUTDOWN_S", 0.5),
        ):
            async with _owner(runtime).lifespan(_pool()):
                await asyncio.sleep(0)
        cast(Mock, runtime.engine).detach.assert_called_once()

    asyncio.run(check())
    assert "not every gdb has left its guest in time" in caplog.text


def test_a_first_attach_does_not_wait_for_the_call_of_another_session(tmp_path: Path) -> None:
    async def check() -> None:
        runtime, attachment = _owned(tmp_path)
        busy, new = live_session(), live_session()
        busy.id = uuid4()
        used = GdbMiAttachment(Mock(spec=GdbController), "127.0.0.1", 2, tmp_path / "used")
        runtime._registry.register(str(busy.id), used)
        attaching, release, end_call = threading.Event(), threading.Event(), threading.Event()

        def attach(**_kwargs: object) -> GdbMiAttachment:
            attaching.set()
            assert release.wait(30)
            return attachment

        def wait(*_: object) -> ToolResponse:
            assert end_call.wait(30)
            return ToolResponse.success("s", "live")

        runtime._attach = attach
        calls = [
            asyncio.create_task(_call(runtime, busy, wait)),
            asyncio.create_task(
                _call(runtime, new, lambda _e, _a: ToolResponse.success("s", "live"))
            ),
        ]
        try:
            assert await asyncio.to_thread(attaching.wait, 5)
            runtime.begin_close()
            closing = asyncio.create_task(runtime.shut_down())
            await asyncio.sleep(0)
            release.set()
            async with asyncio.timeout(10):
                while str(new.id) in runtime.owned_session_ids() or not calls[1].done():
                    await asyncio.sleep(0.01)
            assert runtime.owned_session_ids() == (str(busy.id),) and not closing.done()
        finally:
            release.set()
            end_call.set()
            await asyncio.gather(*calls)
        await closing
        assert not runtime.owned_session_ids()

    asyncio.run(check())


def test_shutdown_drains_unpublished_first_attach(tmp_path: Path) -> None:
    async def check() -> None:
        runtime, attachment = _owned(tmp_path)
        entered, release = threading.Event(), threading.Event()

        def attach(**_kwargs: object) -> GdbMiAttachment:
            entered.set()
            assert release.wait(30)
            return attachment

        runtime._attach = attach
        session = live_session()
        owner = _owner(runtime)
        context = owner.lifespan(_pool(("live",)))
        await context.__aenter__()
        running = asyncio.create_task(
            _call(runtime, session, lambda _e, _a: ToolResponse.success("s", "live"))
        )
        closing = None
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert not runtime.owned_session_ids()
            closing = asyncio.create_task(context.__aexit__(None, None, None))
            # The shutdown must not return at once, although no session owns a gdb yet.
            await asyncio.sleep(0.5)
            assert not closing.done()
        finally:
            release.set()
            await running
            if closing is not None:
                await closing
            else:
                await context.__aexit__(None, None, None)
        assert attachment.staging_dir is not None and not attachment.staging_dir.exists()
        with pytest.raises(CategorizedError):
            await runtime.run(
                session, lambda _e, _a: ToolResponse.success("s", "live"), request_context()
            )

    asyncio.run(check())


def test_repeated_live_cleanup_failure_is_typed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, attachment = _owned(tmp_path)
    session = live_session()
    assert attachment.staging_dir is not None
    runtime._pending_roots[str(session.id)] = attachment.staging_dir
    monkeypatch.setattr(ops.shutil, "rmtree", Mock(side_effect=OSError("synthetic")))
    for _ in range(2):
        with pytest.raises(CategorizedError) as failure:
            runtime.attach_or_reuse(session)
        response = ops._op_failure(str(session.id), failure.value)
        assert response.error_category == "infrastructure_failure"
        assert response.data["reason"] == "debug_cleanup_pending"
        assert response.suggested_next_actions == ["debug.end_session", "debug.get_session"]
    assert attachment.staging_dir.exists() and runtime._pending_roots


def test_a_failed_detach_survives_a_failed_cleanup(tmp_path: Path) -> None:
    runtime, attachment = _owned(tmp_path)
    session = str(uuid4())
    cast(Mock, runtime.engine).detach.side_effect = OSError("synthetic detach")
    cast(Mock, attachment.controller).kill.side_effect = OSError("synthetic exit")
    runtime._registry.register(session, attachment)
    with pytest.raises(ops.ReapFailure) as failure:
        asyncio.run(runtime.end(session))
    assert failure.value.guest == "unknown"
    assert attachment.staging_dir is not None and attachment.staging_dir.exists()
    assert runtime._registry.get(session) is attachment


def test_cancelled_caller_still_retrieves_the_task_error() -> None:
    async def check() -> None:
        started = asyncio.Event()

        async def work() -> None:
            started.set()
            await asyncio.sleep(0.05)
            raise OSError("synthetic")

        task = asyncio.ensure_future(work())
        waiter = asyncio.create_task(ops._finish_task(task))
        await started.wait()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert task.done()
        assert task._log_traceback is False  # Retrieved, so no "never retrieved" log at GC.

    asyncio.run(check())


class _EngineLifecycleBoundary:
    def __init__(self, engine: DebugEngineRuntime, events: list[str], name: str) -> None:
        self.engine = engine
        self.events = events
        self.name = name

    def owned_session_ids(self) -> tuple[str, ...]:
        return self.engine.owned_session_ids()

    async def sweep_once(self, pool: AsyncConnectionPool) -> None:
        self.events.append(f"{self.name}:sweep")
        await self.engine.sweep_once(pool)

    async def shut_down(self) -> None:
        self.events.append(f"{self.name}:shutdown")
        await self.engine.shut_down()

    def begin_close(self) -> None:
        self.events.append(f"{self.name}:close")
        self.engine.begin_close()


def test_resolver_uses_engine_lifecycle_without_private_bookkeeping(tmp_path: Path) -> None:
    async def check() -> None:
        runtime, attachment = _owned(tmp_path)
        session = live_session()
        runtime.attach_or_reuse(session)
        pending_id = str(uuid4())
        pending_root = tmp_path / "pending"
        pending_root.mkdir()
        runtime._pending_roots[pending_id] = pending_root
        events: list[str] = []
        boundary = cast(DebugEngineRuntime, _EngineLifecycleBoundary(runtime, events, "engine"))
        owner = _owner(boundary)
        assert set(runtime.owned_session_ids()) == {str(session.id), pending_id}
        await owner.sweep_once(_pool(("live",)))
        assert not pending_root.exists()
        assert attachment.staging_dir is not None and attachment.staging_dir.exists()
        assert runtime.owned_session_ids() == (str(session.id),)
        async with owner.lifespan(_pool(("live",))):
            pass
        assert not attachment.staging_dir.exists()
        assert runtime.owned_session_ids() == ()
        assert events[-2:] == ["engine:close", "engine:shutdown"]

    asyncio.run(check())


@pytest.mark.parametrize("operation", ["attach", "run"])
def test_engine_close_rejects_new_admission(tmp_path: Path, operation: str) -> None:
    async def check() -> None:
        runtime, _attachment = _owned(tmp_path)
        runtime.begin_close()
        runtime.begin_close()
        with pytest.raises(CategorizedError) as caught:
            if operation == "attach":
                runtime.attach_or_reuse(live_session())
            else:
                await runtime.run(
                    live_session(),
                    lambda _engine, _attachment: ToolResponse.success("s", "live"),
                    request_context(),
                )
        assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
        assert runtime.owned_session_ids() == ()

    asyncio.run(check())


def test_a_close_that_overtakes_a_call_refuses_it_although_gdb_is_attached(tmp_path: Path) -> None:
    async def check() -> None:
        runtime, attachment = _owned(tmp_path)
        session = live_session()
        runtime._registry.register(str(session.id), attachment)
        op = Mock()
        call = asyncio.create_task(runtime.run(session, op, request_context()))
        await asyncio.sleep(0)  # The call is admitted, and its own task has not started.
        assert runtime._active
        runtime.begin_close()
        with pytest.raises(CategorizedError, match="shutting down"):
            await call
        op.assert_not_called()

    asyncio.run(check())


def test_shutdown_closes_all_engines_before_it_ends_a_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        first_root, second_root = tmp_path / "first", tmp_path / "second"
        first_root.mkdir()
        second_root.mkdir()
        first, first_attachment = _owned(first_root)
        second, second_attachment = _owned(second_root)
        first_entered, first_release = threading.Event(), threading.Event()
        second_entered, second_release = threading.Event(), threading.Event()

        def attach_first(**_kwargs: object) -> GdbMiAttachment:
            first_entered.set()
            assert first_release.wait(30)
            return first_attachment

        def attach_second(**_kwargs: object) -> GdbMiAttachment:
            second_entered.set()
            assert second_release.wait(30)
            return second_attachment

        first._attach = attach_first
        second._attach = attach_second
        events: list[str] = []
        first_boundary = cast(DebugEngineRuntime, _EngineLifecycleBoundary(first, events, "first"))
        second_boundary = cast(
            DebugEngineRuntime, _EngineLifecycleBoundary(second, events, "second")
        )
        owner = _owner(first_boundary)
        owner._runtimes[(ResourceKind.REMOTE_LIBVIRT, "second")] = second_boundary
        first_session, second_session = live_session(), live_session()
        second_session.id = uuid4()
        context = owner.lifespan(_pool(("live",)))
        await context.__aenter__()
        running = [
            asyncio.create_task(
                _call(first, first_session, lambda _e, _a: ToolResponse.success("a", "live"))
            ),
            asyncio.create_task(
                _call(second, second_session, lambda _e, _a: ToolResponse.success("b", "live"))
            ),
        ]
        closing = None
        try:
            assert await asyncio.to_thread(first_entered.wait, 5)
            assert await asyncio.to_thread(second_entered.wait, 5)
            assert first.owned_session_ids() == second.owned_session_ids() == ()
            closing = asyncio.create_task(context.__aexit__(None, None, None))
            while "first:shutdown" not in events:
                await asyncio.sleep(0.01)
            # An admission regression must fail immediately, not block another fake attach.
            for engine in (first, second):
                monkeypatch.setattr(
                    engine, "_attach", Mock(side_effect=AssertionError("attach after shutdown"))
                )
            for engine, session in ((first, first_session), (second, second_session)):
                with pytest.raises(CategorizedError) as caught:
                    await engine.run(
                        session,
                        lambda _e, _a: ToolResponse.success("new", "live"),
                        request_context(),
                    )
                assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
            assert events.index("second:close") < events.index("first:shutdown")
            assert not closing.done()
            first_release.set()
            await running[0]
            assert not closing.done()
            assert (
                second_attachment.staging_dir is not None and second_attachment.staging_dir.exists()
            )
        finally:
            first_release.set()
            second_release.set()
            await asyncio.gather(*running)
            if closing is None:
                await context.__aexit__(None, None, None)
            else:
                await closing
        assert (
            first_attachment.staging_dir is not None and not first_attachment.staging_dir.exists()
        )
        assert (
            second_attachment.staging_dir is not None and not second_attachment.staging_dir.exists()
        )
        assert first.owned_session_ids() == second.owned_session_ids() == ()

    asyncio.run(check())
