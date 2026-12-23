"""Ask a provider whether work it accepted earlier has ended (#3987).

A worker can die while its provider call is still running. This read-only port lets recovery ask
about that call afterwards. Only ``FINISHED`` is proof, and only about calls the provider has
already accepted. The caller must know by other means that the worker will send no more.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from kdive.providers.core.invocation import ProviderInvocation


class WorkState(StrEnum):
    FINISHED = "finished"
    RUNNING = "running"
    UNKNOWN = "unknown"
    WRONG_TARGET = "wrong_target"


class WorkFound(StrEnum):
    """What finished work left on its target."""

    COMPLETED = "completed"
    NOTHING = "nothing"
    PARTIAL = "partial"


@dataclass(frozen=True, slots=True)
class RecordedChange:
    """One provider call, named by what the provider was given when it was made.

    ``operation`` is the port method that was called, such as ``provision``. A recycled job can
    repeat an attempt number, so until jobs have claim numbers (#3940) this can name several calls.
    """

    invocation: ProviderInvocation
    operation: str


@dataclass(frozen=True, slots=True)
class ChangeTarget:
    system_id: UUID
    domain_name: str


@dataclass(frozen=True, slots=True)
class WorkAnswer:
    """The provider's answer; ``found`` is set exactly when the work has finished."""

    state: WorkState
    found: WorkFound | None = None

    def __post_init__(self) -> None:
        if (self.state is WorkState.FINISHED) != (self.found is not None):
            raise ValueError("a work answer reports what was found exactly when work finished")


class WorkStatusPort(Protocol):
    def check_work(self, change: RecordedChange, target: ChangeTarget) -> WorkAnswer:
        """Report on ``change`` without altering the provider or ``target``.

        ``WRONG_TARGET`` means the change was made to something else, or that the name now belongs
        to another System. Answer ``UNKNOWN`` when there is no record of the change, when the
        target cannot be reached, or when the evidence is ambiguous.
        """
        ...
