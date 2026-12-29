"""Ask a provider whether work it accepted earlier has ended (#3987).

A worker can die while its provider call is still running. This read-only port lets recovery ask
about that call afterwards. Only ``FINISHED`` is proof, and only about calls the provider has
already accepted. The caller must know by other means that the worker will send no more.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol
from uuid import UUID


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
    UNKNOWN = "unknown"  # it has ended, and nobody can tell what it did


@dataclass(frozen=True, slots=True)
class RecordedChange:
    """One provider call, named by the job claim that made it, or by itself if no job made it.

    ``operation`` is the recorded operation, such as ``provision`` or ``capture_vmcore``. It is
    named after the provider port method or the job that runs it. A job's claim number never
    repeats, even when the job is recycled, so a later claim's calls have other names. It is never
    0, so no call :meth:`without_job` has the name of a job's call.
    """

    call_id: UUID
    claim_number: int
    operation: str

    @classmethod
    def without_job(cls, change_id: UUID, operation: str) -> RecordedChange:
        """Name the one call of a recorded change that a service run made."""
        return cls(change_id, 0, operation)


@dataclass(frozen=True, slots=True)
class ChangeTarget:
    system_id: UUID
    domain_name: str


@dataclass(frozen=True, slots=True)
class WorkAnswer:
    """The provider's answer; ``found`` is set exactly when the work has finished.

    ``detail`` says for the host operator why nothing is proved yet.
    """

    state: WorkState
    found: WorkFound | None = None
    detail: str = field(default="", compare=False)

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
