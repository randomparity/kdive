"""Remove the dump files that lost captures left on a provider's host (#4074)."""

from __future__ import annotations

from collections.abc import Collection
from typing import Protocol
from uuid import UUID


class CaptureSpoolPort(Protocol):
    """The dump files on the host, each named by the execution ID of its capture.

    The provider does not know whether a capture still runs. The caller must.
    """

    def executions(self) -> Collection[UUID]:
        """Return the captures whose dump exists and may be removed by this process."""
        ...

    def remove(self, execution_id: UUID) -> None:
        """Remove the dump of a capture whose provider call has ended.

        A dump that is already gone is a success. Anything that a capture did not create is left
        alone, and raises if it is in the way.
        """
        ...
