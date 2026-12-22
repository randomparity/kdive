"""Two admitted execution paths and separately counted admission refusals."""

import pytest

from tests.integration.ownership.kdump import admitted, refused
from tests.integration.ownership.resources import Bucket


@pytest.mark.parametrize("fault", [False, True])
def test_admitted_kdump(migrated_url: str, bucket: Bucket, fault: bool) -> None:
    admitted(migrated_url, bucket, fault=fault)


@pytest.mark.parametrize("reason", ["state", "project"])
def test_admission_refusals_are_not_execution(
    migrated_url: str, bucket: Bucket, reason: str
) -> None:
    refused(migrated_url, bucket, reason)


def test_admitted_capture_cannot_reduce_ordinary_retry_budget(
    migrated_url: str, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kdive.domain.operations.jobs import JobKind
    from kdive.jobs import queue

    enqueue = queue.enqueue

    async def reduce_budget(conn, kind, *args, **kwargs):
        if kind is JobKind.CAPTURE_VMCORE:
            kwargs["max_attempts"] = 1
        return await enqueue(conn, kind, *args, **kwargs)

    monkeypatch.setattr(queue, "enqueue", reduce_budget)
    with pytest.raises(AssertionError, match="ordinary capture retry budget changed"):
        admitted(migrated_url, bucket, fault=True)
