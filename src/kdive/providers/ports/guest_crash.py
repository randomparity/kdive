"""Ask a provider whether a guest crashed (#3989)."""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol

from kdive.domain.errors import CategorizedError, ErrorCategory


def guest_not_running(domain_name: str) -> CategorizedError:
    """Refuse to crash a guest that is off or has stopped, because it could not crash again."""
    return CategorizedError(
        "the guest is not running, so it cannot be crashed; it may have crashed or shut down by "
        "itself, or a debugger may have stopped it, so look at the console",
        category=ErrorCategory.CONFIGURATION_ERROR,
        details={"reason": "guest_not_running", "domain": domain_name},
        terminal=True,
    )


class CrashAnswer(StrEnum):
    CRASHED = "crashed"
    NOT_SEEN = "not_seen"
    UNKNOWN = "unknown"


class GuestCrashPort(Protocol):
    """Read-only: neither call changes the guest."""

    def mark(self, domain_name: str) -> str:
        """Return where the guest is now, for a later :meth:`crashed_since`.

        Raises:
            CategorizedError: The guest cannot be read, does not run, or could crash without
                this port noticing.
        """
        ...

    def crashed_since(self, domain_name: str, mark: str) -> CrashAnswer:
        """Say whether the guest crashed after ``mark`` was taken, for whatever reason.

        Answer ``CRASHED`` only on evidence that nothing else can cause, and ``UNKNOWN`` when the
        guest cannot be compared with the mark, for example because it is another one.

        Raises:
            CategorizedError: The guest cannot be read.
        """
        ...
