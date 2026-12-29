"""The host checks of the operator mutation cells, without a stack (#4079)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest

from kdive.domain.errors import ErrorCategory
from kdive.mcp.responses import ToolResponse
from scripts.coverage_campaign.evidence import Outcome
from tests.integration import test_operator_mutation_tool_cells_live as cells
from tests.integration.live_stack.scenario import ScenarioStop


def _host(monkeypatch: pytest.MonkeyPatch, **row: object) -> cells._Hosts:
    async def one_row(*_: object) -> dict[str, Any]:
        return {"cordoned": False, "status": "available", "host_block": None, **row}

    monkeypatch.setattr(cells, "_one_row", one_row)
    monkeypatch.setattr(cells, "_OPEN_DEADLINE_S", 0.0)
    return cells._Hosts(cast(Any, None), "db")


@pytest.mark.parametrize(
    ("row", "failure"),
    [
        ({"host_block": "not_read"}, "host block not_read"),
        ({"host_block": "duplicate", "cordoned": True}, "host block duplicate"),
        ({}, "neither cordoned nor unavailable"),
    ],
)
def test_unplaceable_does_not_take_a_host_id_block_for_a_cordon(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, object], failure: str
) -> None:
    hosts = _host(monkeypatch, **row)

    with pytest.raises(AssertionError, match=failure):
        asyncio.run(hosts.unplaceable("project", "host"))


def test_a_host_that_is_never_read_blocks_the_cell_and_names_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hosts = _host(monkeypatch, host_block="not_read")

    with pytest.raises(ScenarioStop, match="host block not_read.*KDIVE_FAULT_INJECT=1") as stop:
        asyncio.run(hosts._until_open("host"))

    assert stop.value.outcome is Outcome.BLOCKED


def test_a_host_with_another_block_fails_the_cell(monkeypatch: pytest.MonkeyPatch) -> None:
    hosts = _host(monkeypatch, host_block="duplicate")

    with pytest.raises(AssertionError, match="host block duplicate"):
        asyncio.run(hosts._until_open("host"))


def test_a_server_without_the_provider_blocks_the_cell_and_names_the_setting() -> None:
    async def refuse(*_: object) -> ToolResponse:
        data: dict[str, Any] = {"kind": "fault-inject", "available": ["local-libvirt"]}
        return ToolResponse.failure("host", ErrorCategory.CONFIGURATION_ERROR, data=data)

    caller = SimpleNamespace(base_url="http://127.0.0.1:8000", token=str, call=refuse)
    hosts = cells._Hosts(cast(Any, caller), "db")

    with pytest.raises(ScenarioStop, match="KDIVE_FAULT_INJECT=1") as stop:
        asyncio.run(hosts.add_open("owner", cost_class="lane"))

    assert stop.value.outcome is Outcome.BLOCKED
    assert hosts.ids == []
