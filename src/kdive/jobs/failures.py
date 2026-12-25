"""How a handler's error is recorded on its job, for the worker and for handlers that save it."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from psycopg.errors import InsufficientPrivilege

from kdive.domain.errors import CategorizedError, ErrorCategory, retryable_category
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.payloads import PayloadValidationError
from kdive.security.secrets.redaction import Redactor
from kdive.security.secrets.secret_registry import SecretRegistry

_CONTEXT_VALUE_MAX = 1000
_CONTEXT_KEY = re.compile(r"[^a-zA-Z0-9_.-]+")


@dataclass(frozen=True, slots=True)
class JobFailure:
    category: ErrorCategory
    terminal: bool
    context: dict[str, str]


def describe_failure(job: Job, exc: Exception, registry: SecretRegistry) -> JobFailure:
    """Classify ``exc`` and redact what is saved about it."""
    category = failure_category(exc)
    terminal = _is_terminal(exc, category)
    context = failure_context(exc, registry)
    if job.kind is JobKind.TEARDOWN:
        # Category alone loses terminal escalation; persist the actual decision (ADR-0843).
        reason = "teardown_terminal_failure" if terminal else teardown_replay_reason(job.payload)
        context["teardown_recovery_reason"] = reason
    return JobFailure(category, terminal, context)


def teardown_replay_reason(payload: Mapping[str, object]) -> str:
    """Say whether this teardown request still has its one automatic retry (ADR-0843)."""
    if payload.get("automatic_teardown_replay_v1") is not None:
        return "teardown_automatic_replay_exhausted"
    return "teardown_automatic_replay_available"


def failure_category(exc: Exception) -> ErrorCategory:
    if isinstance(exc, CategorizedError):
        return exc.category
    if isinstance(exc, PayloadValidationError):
        return ErrorCategory.CONFIGURATION_ERROR
    if isinstance(exc, InsufficientPrivilege):
        # A missing role grant is operator-fixable, not a transient fault (#2329): retrying
        # cannot succeed until the grant is added, so this must not fall through to the
        # retryable INFRASTRUCTURE_FAILURE default below.
        return ErrorCategory.CONFIGURATION_ERROR
    return ErrorCategory.INFRASTRUCTURE_FAILURE


def _is_terminal(exc: Exception, category: ErrorCategory) -> bool:
    """Return whether to dead-letter; an explicit terminal flag overrides retryability."""
    if isinstance(exc, CategorizedError) and exc.terminal:
        return True
    return not retryable_category(category)


def failure_context(exc: Exception, registry: SecretRegistry) -> dict[str, str]:
    redactor = Redactor(registry=registry)
    context = {"failure_message": _redacted(redactor, str(exc))}
    if isinstance(exc, CategorizedError):
        for key, value in exc.details.items():
            if _safe_detail(value):
                context[f"failure_detail_{_context_key(str(key))}"] = _redacted(
                    redactor, "" if value is None else str(value)
                )
    elif isinstance(exc, InsufficientPrivilege):
        # Postgres's own message — already in failure_message above — names the denied
        # object (e.g. "permission denied for table jobs"); a bare ACL-check failure leaves
        # diag.table_name/schema_name unset (verified against a live grant denial, #2329), so
        # the fix stays generic rather than guessing a role or grant it cannot see.
        context["failure_detail_fix"] = _redacted(
            redactor,
            "grant the missing privilege named above to the role this worker incarnation "
            "runs as, then retry",
        )
    return context


def _safe_detail(value: Any) -> bool:
    return value is None or isinstance(value, str | int | float | bool | UUID)


def _context_key(key: str) -> str:
    cleaned = _CONTEXT_KEY.sub("_", key).strip("_.-")
    return cleaned or "value"


def _redacted(redactor: Redactor, value: str) -> str:
    return redactor.redact_text(value)[:_CONTEXT_VALUE_MAX]
