"""Ask a provider which kernel a guest runs (#3942)."""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol
from uuid import UUID


class RunningKernel(StrEnum):
    EXPECTED = "expected"
    OTHER = "other"
    UNKNOWN = "unknown"


class RunningKernelPort(Protocol):
    def running_kernel(self, system_id: UUID, run_id: UUID) -> RunningKernel:
        """Compare the running kernel with the one that the last install of ``run_id`` delivered.

        The call changes nothing. Answer ``OTHER`` only when the guest is known to run something
        else, and ``UNKNOWN`` when it cannot be asked or the evidence is ambiguous.
        """
        ...
