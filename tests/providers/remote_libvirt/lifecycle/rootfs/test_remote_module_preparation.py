"""Completion ownership for verified remote-module preparation."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.remote_libvirt.module_preparation.remote_module_preparation import (
    CompletionDeadlineExecutor,
    RemoteModulePreparationExecutor,
)
from kdive.services.remote_module_volume_preparation import prepare_verified_remote_module_attempt


def test_asyncio_runner_shutdown_waits_for_provider_completion() -> None:
    executor = RemoteModulePreparationExecutor()
    started = threading.Event()
    release = threading.Event()
    operation_finished = threading.Event()
    scope_exited = threading.Event()
    release_expired = threading.Event()
    shutdown_cancelled = threading.Event()
    shutdown_peers: list[asyncio.Task[None]] = []
    exited_before_completion: list[bool] = []
    owner_exited_before_release: list[bool] = []

    def blocked() -> None:
        started.set()
        if not release.wait(timeout=5):
            release_expired.set()
        operation_finished.set()

    async def owning_scope() -> None:
        try:
            await executor.run(blocked)
        finally:
            exited_before_completion.append(not operation_finished.is_set())
            scope_exited.set()

    async def release_on_shutdown(ready: asyncio.Event) -> None:
        ready.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            shutdown_cancelled.set()
            await asyncio.sleep(0.1)
            raise
        finally:
            owner_exited_before_release.append(scope_exited.is_set())
            release.set()

    async def main() -> None:
        task = asyncio.create_task(owning_scope())
        try:
            assert await asyncio.to_thread(started.wait, 2), "preparation did not start"
            ready = asyncio.Event()
            shutdown_peers.append(asyncio.create_task(release_on_shutdown(ready)))
            try:
                await asyncio.wait_for(ready.wait(), timeout=2)
            except TimeoutError:
                pytest.fail("shutdown release peer did not become ready within two seconds")
        except BaseException:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            raise

    try:
        asyncio.run(main())
        assert shutdown_cancelled.is_set()
        assert len(shutdown_peers) == 1 and shutdown_peers[0].cancelled()
        assert exited_before_completion == [False]
        assert owner_exited_before_release == [False]
        assert operation_finished.is_set()
        assert scope_exited.is_set()
        assert not release_expired.is_set(), "preparation release expired"
    finally:
        release.set()
        executor.shutdown()


@pytest.mark.anyio
async def test_capacity_is_retained_until_underlying_calls_complete() -> None:
    executor = RemoteModulePreparationExecutor()
    release = threading.Event()
    release_expired = threading.Event()
    started = threading.Barrier(5)

    def blocked() -> None:
        started.wait(timeout=2)
        if not release.wait(timeout=5):
            release_expired.set()

    tasks = [asyncio.create_task(executor.run(blocked)) for _ in range(4)]
    try:
        await asyncio.to_thread(started.wait, 2)
        with pytest.raises(CategorizedError) as caught:
            await executor.run(lambda: None)
        assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
        release.set()
        await asyncio.gather(*tasks)
        await executor.run(lambda: None)
    finally:
        release.set()
        started.abort()
        await asyncio.gather(*tasks, return_exceptions=True)
        executor.shutdown()
    assert not release_expired.is_set(), "preparation release expired"


@pytest.mark.anyio
async def test_repeated_cancellation_drains_completion_and_restores_state() -> None:
    executor = RemoteModulePreparationExecutor()
    started = threading.Event()
    release = threading.Event()
    release_expired = threading.Event()

    def blocked() -> None:
        started.set()
        if not release.wait(timeout=5):
            release_expired.set()

    task = asyncio.create_task(executor.run(blocked))
    try:
        assert await asyncio.to_thread(started.wait, 2), "preparation did not start"
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelling() == 2
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        executor.shutdown()
    assert not release_expired.is_set(), "preparation release expired"


@pytest.mark.anyio
async def test_cancellation_wins_when_underlying_operation_fails() -> None:
    executor = RemoteModulePreparationExecutor()
    started = threading.Event()
    release = threading.Event()
    release_expired = threading.Event()

    def blocked_failure() -> None:
        started.set()
        if not release.wait(timeout=5):
            release_expired.set()
        raise TimeoutError("provider deadline")

    task = asyncio.create_task(executor.run(blocked_failure))
    try:
        assert await asyncio.to_thread(started.wait, 2), "failing preparation did not start"
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelling() == 2
        assert task.cancelled()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        executor.shutdown()
    assert not release_expired.is_set(), "failing preparation release expired"


@pytest.mark.anyio
async def test_cancellation_does_not_interrupt_callers_async_cleanup() -> None:
    executor = RemoteModulePreparationExecutor()
    started = threading.Event()
    release = threading.Event()
    release_expired = threading.Event()
    cleanup_finished = False

    def blocked() -> None:
        started.set()
        if not release.wait(timeout=5):
            release_expired.set()

    async def caller() -> None:
        nonlocal cleanup_finished
        try:
            await executor.run(blocked)
        finally:
            await asyncio.sleep(0)
            cleanup_finished = True

    task = asyncio.create_task(caller())
    try:
        assert await asyncio.to_thread(started.wait, 2), "caller preparation did not start"
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cleanup_finished
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        executor.shutdown()
    assert not release_expired.is_set(), "caller preparation release expired"


@pytest.mark.anyio
async def test_shutdown_is_nonwaiting_and_rejects_new_work() -> None:
    executor = RemoteModulePreparationExecutor()
    started = threading.Event()
    release = threading.Event()
    release_expired = threading.Event()

    def blocked() -> None:
        started.set()
        if not release.wait(timeout=5):
            release_expired.set()

    task = asyncio.create_task(executor.run(blocked))
    try:
        assert await asyncio.to_thread(started.wait, 2), "shutdown preparation did not start"
        executor.shutdown()
        assert not task.done()
        with pytest.raises(CategorizedError):
            await executor.run(lambda: None)
        release.set()
        await task
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        executor.shutdown()
    assert not release_expired.is_set(), "shutdown preparation release expired"


@pytest.mark.anyio
async def test_queued_shutdown_preserves_repeated_caller_cancellation() -> None:
    worker_reached = threading.Event()
    release_worker = threading.Event()
    release_expired = threading.Event()
    trace_entered = threading.Event()
    trace_completed = threading.Event()
    provider_effects: list[str] = []
    prior_trace = threading.gettrace()

    def trace(frame: Any, event: str, _arg: object) -> Any:
        if (
            event == "call"
            and frame.f_code.co_name == "_worker"
            and threading.current_thread().name.startswith("kdive-remote-module-prepare")
        ):
            trace_entered.set()
            try:
                worker_reached.set()
                if not release_worker.wait(timeout=5):
                    release_expired.set()
            finally:
                trace_completed.set()
        return trace

    threading.settrace(trace)
    try:
        executor = RemoteModulePreparationExecutor()
        task: asyncio.Task[None] | None = None
        try:
            task = asyncio.create_task(executor.run(lambda: provider_effects.append("started")))
            assert await asyncio.to_thread(worker_reached.wait, 2), "executor worker did not start"
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            executor.shutdown()
            release_worker.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert task.cancelling() == 2
            assert task.cancelled()
            assert provider_effects == []
        finally:
            executor.shutdown()
            release_worker.set()
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
            if trace_entered.is_set():
                assert await asyncio.to_thread(trace_completed.wait, 2), (
                    "executor worker trace did not complete"
                )
    finally:
        threading.settrace(prior_trace)
    assert not release_expired.is_set(), "executor worker release expired"


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["coroutine", "future"])
async def test_verified_consumer_receives_attempt_and_deadline(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    observed: list[object] = []
    expected_attempt = object()

    async def verify(
        _pool: object,
        _repository: object,
        _request: object,
        attempt: object,
        consumer: Any,
        **_kwargs: object,
    ) -> object:
        assert attempt is expected_attempt
        return await consumer(attempt)

    monkeypatch.setattr(
        "kdive.services.remote_module_volume_preparation.run_verified_module_attempt_preparation",
        verify,
    )

    async def completed() -> str:
        return "done"

    def operation(attempt: object, check_deadline: Any) -> Any:
        check_deadline()
        observed.append(attempt)
        if kind == "coroutine":
            return completed()
        future = asyncio.get_running_loop().create_future()
        future.set_result("done")
        return future

    result = await prepare_verified_remote_module_attempt(
        cast(Any, object()),
        cast(Any, object()),
        cast(Any, object()),
        cast(Any, expected_attempt),
        10.0,
        operation,
        clock=lambda: 9.0,
    )

    assert result == "done"
    assert observed == [expected_attempt]


@pytest.mark.anyio
async def test_awaited_consumer_cancellation_retains_verifier_until_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    verifier_exited = asyncio.Event()

    async def verify(
        _pool: object,
        _repository: object,
        _request: object,
        attempt: object,
        consumer: Any,
        **_kwargs: object,
    ) -> object:
        try:
            return await consumer(attempt)
        finally:
            verifier_exited.set()

    async def operation(attempt: object, check_deadline: Any) -> str:
        del attempt
        check_deadline()
        started.set()
        await release.wait()
        return "terminal"

    monkeypatch.setattr(
        "kdive.services.remote_module_volume_preparation.run_verified_module_attempt_preparation",
        verify,
    )
    task = asyncio.create_task(
        prepare_verified_remote_module_attempt(
            cast(Any, object()),
            cast(Any, object()),
            cast(Any, object()),
            cast(Any, object()),
            10.0,
            operation,
            clock=lambda: 9.0,
        )
    )
    await started.wait()
    task.cancel("caller stopped")
    await asyncio.sleep(0)
    task.cancel("later cancellation")
    await asyncio.sleep(0)
    assert not verifier_exited.is_set()
    release.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    assert caught.value.args == ("caller stopped",)
    assert task.cancelling() == 2
    assert verifier_exited.is_set()


@pytest.mark.anyio
async def test_cancellation_retains_verified_consumer_until_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    verifier_active = False

    async def verify(
        _pool: object,
        _repository: object,
        _request: object,
        attempt: object,
        consumer: Any,
        **_kwargs: object,
    ) -> object:
        nonlocal verifier_active
        verifier_active = True
        try:
            return await consumer(attempt)
        finally:
            verifier_active = False

    monkeypatch.setattr(
        "kdive.services.remote_module_volume_preparation.run_verified_module_attempt_preparation",
        verify,
    )

    async def blocked(_attempt: object, check_deadline: Any) -> None:
        check_deadline()
        started.set()
        await release.wait()

    task = asyncio.create_task(
        prepare_verified_remote_module_attempt(
            cast(Any, object()),
            cast(Any, object()),
            cast(Any, object()),
            cast(Any, object()),
            10.0,
            cast(Any, blocked),
            clock=lambda: 9.0,
        )
    )
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert verifier_active
    assert not task.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not verifier_active


@pytest.mark.anyio
async def test_expired_deadline_reaches_no_provider_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    async def verify(
        _pool: object,
        _repository: object,
        _request: object,
        attempt: object,
        consumer: Any,
        **_kwargs: object,
    ) -> object:
        return await consumer(attempt)

    monkeypatch.setattr(
        "kdive.services.remote_module_volume_preparation.run_verified_module_attempt_preparation",
        verify,
    )
    reached = False

    async def operation(_attempt: object, check_deadline: Any) -> None:
        nonlocal reached
        check_deadline()
        reached = True

    with pytest.raises(TimeoutError):
        await prepare_verified_remote_module_attempt(
            cast(Any, object()),
            cast(Any, object()),
            cast(Any, object()),
            cast(Any, object()),
            10.0,
            cast(Any, operation),
            clock=lambda: 10.0,
        )
    assert not reached


@pytest.mark.anyio
async def test_completion_edge_cancellation_precedes_verifier_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    committed = False

    class CompletionEdgeEvent(asyncio.Event):
        async def wait(self) -> Literal[True]:
            ready = await super().wait()
            # Inject cancellation in the scheduler boundary after completion wakes the waiter.
            caller = asyncio.current_task()
            assert caller is not None
            caller.cancel("completion edge")
            return ready

    async def verify(
        _pool: object,
        _repository: object,
        _request: object,
        attempt: object,
        consumer: Any,
        **_kwargs: object,
    ) -> object:
        nonlocal committed
        result = await consumer(attempt)
        committed = True
        return result

    async def operation(_attempt: object, check_deadline: Any) -> str:
        check_deadline()
        return "terminal"

    monkeypatch.setattr(
        "kdive.services.remote_module_volume_preparation.run_verified_module_attempt_preparation",
        verify,
    )
    monkeypatch.setattr(
        "kdive.services.remote_module_volume_preparation.asyncio",
        SimpleNamespace(**{**vars(asyncio), "Event": CompletionEdgeEvent}),
    )
    task = asyncio.create_task(
        prepare_verified_remote_module_attempt(
            cast(Any, object()),
            cast(Any, object()),
            cast(Any, object()),
            cast(Any, object()),
            10.0,
            operation,
            clock=lambda: 9.0,
        )
    )
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    assert caught.value.args == ("completion edge",)
    assert task.cancelling() == 1
    assert not committed


class Clock:
    def __init__(self) -> None:
        self.now = 1.0

    def __call__(self) -> float:
        return self.now


def test_deadline_executor_rejects_without_starting_after_deadline() -> None:
    clock = Clock()
    called = False

    def operation() -> None:
        nonlocal called
        called = True

    with pytest.raises(TimeoutError, match="before start"):
        CompletionDeadlineExecutor(clock).call(operation, 1.0)
    assert called is False


def test_deadline_executor_waits_for_completion_then_reports_expiry() -> None:
    clock = Clock()
    completed = False

    def operation() -> None:
        nonlocal completed
        clock.now = 3.0
        completed = True

    with pytest.raises(TimeoutError, match="during completion"):
        CompletionDeadlineExecutor(clock).call(operation, 2.0)
    assert completed is True


def test_deadline_executor_returns_completed_result_within_same_deadline() -> None:
    clock = Clock()
    assert CompletionDeadlineExecutor(clock).call(lambda: "done", 2.0) == "done"
