"""Explicit provider-call identity, independent of mutable runtime state (ADR-0900)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid4


@dataclass(frozen=True, slots=True)
class ProviderInvocation:
    """One synchronous invocation or the exact durable attempt of a queued Job."""

    identity: UUID
    attempt: int
    # The job's claim number, which never repeats; a recycled job can repeat an attempt number.
    claim_number: int
    origin: Literal["queued", "synchronous"]

    @classmethod
    def synchronous(cls) -> ProviderInvocation:
        """Identify a direct call independently of a queued claim or another direct call."""
        return cls(identity=uuid4(), attempt=1, claim_number=1, origin="synchronous")
