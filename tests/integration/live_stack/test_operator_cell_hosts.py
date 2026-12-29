"""The host checks of the operator mutation cells, without a stack (#4079)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from kdive.domain.errors import ErrorCategory
from kdive.mcp.responses import ToolResponse
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack.operator_cell_hosts import (
    require_composed,
    require_only_cordon_or_health,
    until_open,
)
from tests.integration.live_stack.scenario import ScenarioStop


def _row(**values: object) -> dict[str, Any]:
    return {"cordoned": False, "status": "available", "host_block": None, **values}


def _until_open(**values: object) -> None:
    async def read() -> dict[str, Any]:
        return _row(**values)

    asyncio.run(until_open(read, 0.0, 0.0))


@pytest.mark.parametrize(
    ("values", "failure"),
    [
        ({"host_block": "not_read"}, "host block not_read"),
        ({"host_block": "duplicate", "cordoned": True}, "host block duplicate"),
        ({}, "neither cordoned nor unavailable"),
    ],
)
def test_a_host_id_block_is_not_taken_for_a_cordon(values: dict[str, object], failure: str) -> None:
    with pytest.raises(AssertionError, match=failure):
        require_only_cordon_or_health(_row(**values))


def test_a_host_that_is_never_read_blocks_the_cell_and_names_the_setting() -> None:
    with pytest.raises(ScenarioStop, match="host block not_read.*KDIVE_FAULT_INJECT=1") as stop:
        _until_open(host_block="not_read")

    assert stop.value.outcome is Outcome.BLOCKED


def test_a_host_with_another_block_fails_the_cell() -> None:
    with pytest.raises(AssertionError, match="host block duplicate"):
        _until_open(host_block="duplicate")


def test_a_server_without_the_provider_blocks_the_cell_and_names_the_setting() -> None:
    data: dict[str, Any] = {"kind": "fault-inject", "available": ["local-libvirt"]}
    refusal = ToolResponse.failure("host", ErrorCategory.CONFIGURATION_ERROR, data=data)

    with pytest.raises(ScenarioStop, match="KDIVE_FAULT_INJECT=1") as stop:
        require_composed(refusal)

    assert stop.value.outcome is Outcome.BLOCKED
