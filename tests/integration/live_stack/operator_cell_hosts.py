"""The host checks of the operator mutation cells (#4079), apart from their database reads."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

from kdive.domain.catalog.resources import HostBlock
from kdive.mcp.responses import ToolResponse
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack.scenario import ScenarioStop


def require_composed(result: ToolResponse) -> None:
    """Block the cell when the server refused to register a fault-inject host."""
    if result.data.get("kind") == "fault-inject" and "available" in result.data:
        raise ScenarioStop(
            Outcome.BLOCKED,
            "the stack does not compose the fault-inject provider; set KDIVE_FAULT_INJECT=1 "
            "on the server and the reconciler",
        )


async def until_open(
    read: Callable[[], Awaitable[dict[str, Any]]], deadline_s: float, poll_s: float
) -> dict[str, Any]:
    """Return the host row once it has no host block; wait at most ``deadline_s``."""
    deadline = time.monotonic() + deadline_s
    while (row := await read())["host_block"] is not None:
        if time.monotonic() >= deadline:
            closed = (
                f"the new host still has host block {row['host_block']} after {deadline_s:.0f} s"
            )
            if row["host_block"] == HostBlock.NOT_READ:
                hint = "; set KDIVE_FAULT_INJECT=1 on the reconciler and see that it runs"
                raise ScenarioStop(Outcome.BLOCKED, closed + hint)
            raise AssertionError(closed)
        await asyncio.sleep(poll_s)
    return row


def require_only_cordon_or_health(row: dict[str, Any]) -> None:
    """A host ID block refuses placement like a cordon (ADR-0903), so require that there is none."""
    assert row["host_block"] is None, f"host block {row['host_block']} refuses it, not a cordon"
    seen = f"neither cordoned nor unavailable: {row['cordoned']=} {row['status']=}"
    assert row["cordoned"] or row["status"] != "available", seen
