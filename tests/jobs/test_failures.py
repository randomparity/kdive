"""How a handler's error is classified, redacted and saved on its job."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from kdive.domain.capacity.state import JobState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.failures import describe_failure
from kdive.security.secrets.secret_registry import SecretRegistry


def _job(kind: JobKind, **payload: object) -> Job:
    now = datetime.now(UTC)
    return Job(
        id=uuid4(),
        created_at=now,
        updated_at=now,
        kind=kind,
        payload={"system_id": str(uuid4()), **payload},
        state=JobState.RUNNING,
        attempt=1,
        max_attempts=3,
        worker_id="w",
        authorizing={"principal": "p", "agent_session": None, "project": "proj"},
        dedup_key="d",
    )


@pytest.mark.parametrize(
    ("terminal", "payload", "reason"),
    [
        (True, {}, "teardown_terminal_failure"),
        (False, {}, "teardown_automatic_replay_available"),
        (False, {"automatic_teardown_replay_v1": {}}, "teardown_automatic_replay_exhausted"),
    ],
)
def test_teardown_failure_says_whether_a_retry_is_left(
    terminal: bool, payload: dict[str, object], reason: str
) -> None:
    error = CategorizedError("no", category=ErrorCategory.INFRASTRUCTURE_FAILURE, terminal=terminal)
    teardown = describe_failure(_job(JobKind.TEARDOWN, **payload), error, SecretRegistry())
    assert teardown.terminal is terminal
    assert teardown.context["teardown_recovery_reason"] == reason
    other = describe_failure(_job(JobKind.PROVISION, **payload), error, SecretRegistry())
    assert other.context == {"failure_message": "no"}


def test_an_unclassified_error_is_retryable_and_redacted() -> None:
    secrets = SecretRegistry()
    secrets.register("hunter2", scope=None)
    failure = describe_failure(_job(JobKind.PROVISION), RuntimeError("bad hunter2"), secrets)
    assert failure.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert not failure.terminal
    assert failure.context == {"failure_message": "bad [REDACTED]"}
