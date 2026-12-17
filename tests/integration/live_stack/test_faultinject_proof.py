"""The remote fault-injection refusal proof (#3846), with the HTTP caller faked."""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest

from kdive.domain.errors import ErrorCategory
from kdive.mcp.responses import ToolResponse
from kdive.serialization import JsonValue
from tests.integration.live_stack import faultinject_proof
from tests.integration.live_stack.tool_cells import Guest, HttpCaller, tool_cells

_SYSTEM = "11111111-2222-4333-8444-555555555555"


class _Caller:
    def __init__(self, answer: ToolResponse) -> None:
        self.answer = answer
        self.calls: list[tuple[str, dict[str, object], str]] = []

    async def call(self, tool: str, args: dict[str, object], token: str) -> ToolResponse:
        self.calls.append((tool, args, token))
        return self.answer


def _refusal(**data: JsonValue) -> ToolResponse:
    return ToolResponse.failure(_SYSTEM, ErrorCategory.CONFIGURATION_ERROR, data=data)


def _guest() -> Guest:
    return cast(Guest, cast(Any, type("G", (), {"system_id": _SYSTEM}))())


def _prove(caller: _Caller, tool: str, states: list[object]) -> dict[str, object]:
    snapshots = iter(states)

    async def snapshot() -> object:
        return next(snapshots)

    return asyncio.run(
        faultinject_proof.refused(cast(HttpCaller, caller), "tok", tool, snapshot, _guest())
    )


@pytest.mark.parametrize("tool", sorted(faultinject_proof.TOOLS))
def test_refused_accepts_the_capability_refusal(tool: str) -> None:
    caller = _Caller(_refusal(**faultinject_proof.REMOTE_REFUSAL))
    effect = _prove(caller, tool, ["s", "s"])
    assert effect == {"tool": tool, "refusal": "capability_unsupported", "project": "unchanged"}
    ((called, args, token),) = caller.calls
    assert (called, token, args["system_id"]) == (tool, "tok", _SYSTEM)
    # The set call carries a whole, inert arm so validation cannot answer first.
    assert (tool == "faultinject.set") == ("probability" in args)


@pytest.mark.parametrize(
    "answer",
    [
        _refusal(**{**faultinject_proof.REMOTE_REFUSAL, "reason": "ssh_not_provisioned"}),
        _refusal(**{**faultinject_proof.REMOTE_REFUSAL, "provider": "local-libvirt"}),
        ToolResponse.failure(
            _SYSTEM, ErrorCategory.READINESS_FAILURE, data=dict(faultinject_proof.REMOTE_REFUSAL)
        ),
        ToolResponse(object_id=_SYSTEM, status="ok", data={}),
    ],
    ids=["other-reason", "other-provider", "not-ready", "served"],
)
def test_refused_rejects_any_other_answer(answer: ToolResponse) -> None:
    with pytest.raises(AssertionError, match="on a remote System answered"):
        _prove(_Caller(answer), "faultinject.inspect", ["s", "s"])


def test_refused_requires_the_project_unchanged() -> None:
    caller = _Caller(_refusal(**faultinject_proof.REMOTE_REFUSAL))
    with pytest.raises(AssertionError, match="changed the System's project"):
        _prove(caller, "faultinject.reset", ["before", "after"])


def test_every_remote_faultinject_functional_cell_is_a_provider_refusal() -> None:
    cells = tool_cells(tuple(sorted(faultinject_proof.TOOLS)))
    assert {c.operation for c in cells} == faultinject_proof.TOOLS
    functional = [
        c for c in cells if c.provider == "remote-libvirt" and c.scenario_id.endswith("/functional")
    ]
    assert functional and {c.kind for c in functional} == {"unsupported"}
    assert all(c.guest_arch == c.host_arch for c in functional)
