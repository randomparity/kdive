"""Claims, Resource binding and actual handlers agree on a durable retry invocation."""

import asyncio

import pytest

from tests.integration.ownership import retries
from tests.integration.ownership.resources import Bucket
from tests.integration.ownership.retries import QUEUED, exercise_ordinary_boundary, exercise_retry


@pytest.mark.parametrize("method", QUEUED)
@pytest.mark.parametrize("fault", [False, True])
def test_queued_retry(migrated_url: str, bucket: Bucket, method: str, fault: bool) -> None:
    exercise_retry(migrated_url, bucket, method, fault=fault)


@pytest.mark.parametrize("method", ["diagnostic_sysrq", "gdbstub"])
def test_ordinary_fake_keeps_unsupported_and_no_probe_boundaries(
    migrated_url: str, bucket: Bucket, method: str
) -> None:
    exercise_ordinary_boundary(migrated_url, bucket, method)


def test_a_parent_slower_than_the_first_lease_keeps_the_claim_proof(
    migrated_url: str, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    dequeue = retries.queue.dequeue
    slowed: list[int] = []

    async def slow_dequeue(*args, **kwargs):
        claimed = await dequeue(*args, **kwargs)
        if claimed and kwargs["lease"] == retries._LEASE:
            await asyncio.sleep(retries._LEASE.total_seconds() + 0.1)
            slowed.append(claimed.attempt)
        return claimed

    monkeypatch.setattr(retries.queue, "dequeue", slow_dequeue)
    exercise_ordinary_boundary(migrated_url, bucket, "gdbstub")
    assert slowed == [1]


@pytest.mark.parametrize("method", ["diagnostic_sysrq", "gdbstub"])
def test_failed_delegate_is_not_successful_retry(
    migrated_url: str, bucket: Bucket, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from functools import wraps

    from kdive.domain.errors import CategorizedError, ErrorCategory
    from tests.integration.ownership.retries import METHODS

    _, delegate = METHODS[method]
    operation = "open_transport" if method == "gdbstub" else method

    @wraps(getattr(delegate, operation))
    def fail(*_args, **_kwargs):
        raise CategorizedError(
            "test delegate failed", category=ErrorCategory.INFRASTRUCTURE_FAILURE
        )

    monkeypatch.setattr(delegate, operation, fail)
    with pytest.raises(AssertionError, match="fault-disabled retry did not succeed"):
        exercise_retry(migrated_url, bucket, method, fault=False)


def test_wrong_queued_transport_is_rejected(
    migrated_url: str, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kdive.providers.fault_inject.lifecycle.faulted import FaultedConnect

    open_transport = FaultedConnect.open_transport

    def substitute(port, system, kind, *, ssh_forward_port=None):
        return open_transport(port, system, "drgn-live", ssh_forward_port=ssh_forward_port)

    monkeypatch.setattr(FaultedConnect, "open_transport", substitute)
    with pytest.raises(AssertionError, match="wrong queued transport"):
        exercise_retry(migrated_url, bucket, "gdbstub", fault=False)


def test_post_delegate_gdbstub_failure_is_not_successful_retry(
    migrated_url: str, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kdive.domain.errors import CategorizedError, ErrorCategory
    from kdive.providers.fault_inject.lifecycle.faulted import FaultedConnect

    open_transport = FaultedConnect.open_transport

    def fail_after_return(port, system, kind, *, ssh_forward_port=None):
        open_transport(port, system, kind, ssh_forward_port=ssh_forward_port)
        raise CategorizedError("test probe failed", category=ErrorCategory.DEBUG_ATTACH_FAILURE)

    monkeypatch.setattr(FaultedConnect, "open_transport", fail_after_return)
    with pytest.raises(AssertionError, match="fault-disabled retry did not succeed"):
        exercise_retry(migrated_url, bucket, "gdbstub", fault=False)


def test_wrong_completed_gdbstub_outcome_is_rejected(
    migrated_url: str, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kdive.jobs.handlers.runs import boot

    save = boot.run_step

    async def wrong_outcome(conn, run_id, step, result):
        async def wrong():
            return {**await result(), "boot_outcome": "ready"}

        return await save(conn, run_id, step, wrong)

    monkeypatch.setattr(boot, "run_step", wrong_outcome)
    with pytest.raises(AssertionError, match="wrong completed gdbstub outcome"):
        exercise_retry(migrated_url, bucket, "gdbstub", fault=False)


@pytest.mark.parametrize("method", QUEUED)
def test_attempt_one_substitution_is_rejected(
    migrated_url: str, bucket: Bucket, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kdive.providers.fault_inject.faulting.engine import FaultEngine

    decide = FaultEngine.decide

    def substitute(engine, *, system_id, plane, attempt):
        return decide(engine, system_id=system_id, plane=plane, attempt=1)

    monkeypatch.setattr(FaultEngine, "decide", substitute)
    with pytest.raises(AssertionError, match="wrong durable retry draw"):
        exercise_retry(migrated_url, bucket, method, fault=False)


@pytest.mark.parametrize("method", QUEUED)
def test_wrong_invocation_identity_is_rejected(
    migrated_url: str, bucket: Bucket, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace
    from uuid import uuid4

    from kdive.providers.core.runtime import ProviderRuntime

    bind = ProviderRuntime.for_resource

    def substitute(runtime, name, capabilities=None, *, invocation):
        if invocation.attempt == 2:
            invocation = replace(invocation, identity=uuid4())
        return bind(runtime, name, capabilities, invocation=invocation)

    monkeypatch.setattr(ProviderRuntime, "for_resource", substitute)
    with pytest.raises(AssertionError, match="wrong bound invocation identity"):
        exercise_retry(migrated_url, bucket, method, fault=False)


@pytest.mark.parametrize(
    "method",
    [
        "provision",
        "install",
        "boot",
        "gdbstub",
        "drgn-live",
        "power",
        "diagnostic_sysrq",
        "force_crash",
        "capture",
    ],
)
def test_synchronous_construction_identity_reuse_is_rejected(
    migrated_url: str, bucket: Bucket, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kdive.providers.core.runtime import ProviderRuntime
    from tests.integration.ownership import faults

    factory = faults.build_runtime
    construction = []
    bind = ProviderRuntime.for_resource

    def construct(**kwargs):
        construction.append(kwargs["invocation"])
        return factory(**kwargs)

    def substitute(runtime, name, capabilities=None, *, invocation):
        return bind(runtime, name, capabilities, invocation=construction[0])

    monkeypatch.setattr(faults, "build_runtime", construct)
    monkeypatch.setattr(ProviderRuntime, "for_resource", substitute)
    with pytest.raises(AssertionError, match="wrong bound invocation identity"):
        faults.exercise(migrated_url, bucket, method, fault=False, latency_s=3.0)
