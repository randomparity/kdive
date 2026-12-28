"""A guest that does not run cannot be asked to crash (#3989)."""

from __future__ import annotations

from kdive.domain.errors import ErrorCategory
from kdive.providers.ports.guest_crash import guest_not_running


def test_the_refusal_is_final_and_names_its_reason() -> None:
    refusal = guest_not_running("kdive-x")
    assert (refusal.category, refusal.terminal) == (ErrorCategory.CONFIGURATION_ERROR, True)
    assert refusal.details == {"reason": "guest_not_running", "domain": "kdive-x"}
