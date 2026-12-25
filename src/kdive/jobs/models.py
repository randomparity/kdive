"""Job-handler type and registry for the durable queue (ADR-0018).

A :data:`JobHandler` is the async callable a worker invokes for one claimed
:class:`~kdive.domain.operations.jobs.Job`; it runs the op and returns a ``result_ref``
(object-store key), ``None``, a :class:`Finalized` job, or a typed authority completion, or raises
to fail the job.
:class:`HandlerRegistry` binds one handler per
:class:`~kdive.domain.operations.jobs.JobKind`; plane registrars
populate it at worker startup and the worker dispatches by ``Job.kind``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from psycopg import AsyncConnection

from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs import external_boot_models as _authority_models
from kdive.providers.system_authority.protocol import AuthoritySystemResponseV1


@dataclass(frozen=True, slots=True)
class Finalized:
    """The handler saved its job's end together with its change, so the worker must not (#3940).

    ``job`` is the row as saved, or ``None`` when the claim had already ended and nothing was saved
    but the call's own result. ``failure`` is what the handler's work raised, saved or not.
    """

    job: Job | None
    failure: Exception | None = None


type JobHandlerResult = (
    str
    | None
    | Finalized
    | _authority_models.ExternalBootAuthorityHandlerResult
    | AuthoritySystemResponseV1
)
type JobHandler = Callable[[AsyncConnection, Job], Awaitable[JobHandlerResult]]


class DuplicateHandler(RuntimeError):
    """A second handler was registered for a kind that already has one."""


class HandlerRegistry:
    """A one-handler-per-kind registry the worker dispatches through."""

    def __init__(self) -> None:
        self._handlers: dict[JobKind, JobHandler] = {}

    def register(self, kind: JobKind, handler: JobHandler) -> None:
        """Bind ``handler`` to ``kind``.

        Raises:
            DuplicateHandler: A handler is already registered for ``kind`` — two
                registrars must not silently both claim a kind.
        """
        if kind in self._handlers:
            raise DuplicateHandler(f"a handler is already registered for {kind}")
        self._handlers[kind] = handler

    def get(self, kind: JobKind) -> JobHandler | None:
        return self._handlers.get(kind)
