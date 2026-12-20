"""Prove the GDB debug tool cells over HTTP on both providers (#2813, #3113, #3883).

``live_stack``-marked (ADR-0722). One parameter per native local-libvirt contract cell and per
remote-libvirt contract cell of the 23 ``debug.*`` tools, x86_64 and ppc64le, framed by
:func:`~tests.integration.live_stack.tool_cells.run_tool_cell`; the scenarios are in
:mod:`tests.integration.live_stack.debug_cells` and the architecture facts in
:mod:`tests.integration.live_stack.debug_arch`.
``docs/operating/runbooks/live-testing.md`` covers the local run,
``docs/operating/runbooks/remote-live-stack.md`` the remote one.
"""

from __future__ import annotations

import os
import platform
import secrets
from functools import partial
from pathlib import Path
from typing import Any, cast

import pytest

from kdive.mcp.dev_harness import OidcIssuer
from scripts.coverage_campaign.contract import Cell
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack.debug_arch import debug_arch
from tests.integration.live_stack.debug_cells import (
    TOOLS,
    debug_target,
    functional,
    provision_gdbstub,
    rejection,
    snapshot_of,
    variant_of,
)
from tests.integration.live_stack.deep_lifecycle import FIXTURE_ROOT_ENV, load_fixture
from tests.integration.live_stack.scenario import CellRun, ScenarioStop
from tests.integration.live_stack.tool_cells import (
    REMOTE_LANE_FAMILIES,
    Exposure,
    HttpCaller,
    boundary_of,
    lane_for,
    on_lane_system,
    prove_rejection,
    run_tool_cell,
    tool_cells,
)

pytestmark = pytest.mark.live_stack

# The kernel fixture every functional cell and the rejection target boot; write the bindings
# with ``--kernel-baseline longterm``.
BASELINE = "longterm"


def _fixture(arch: str) -> tuple[Path, dict[str, Any]]:
    """The verified ``longterm`` fixture; ``blocked`` before any stack mutation when absent."""
    root = os.environ.get(FIXTURE_ROOT_ENV)
    if not root:
        raise ScenarioStop(
            Outcome.BLOCKED, f"{FIXTURE_ROOT_ENV} unset; build the {BASELINE} fixture"
        )
    try:
        return load_fixture(Path(root), BASELINE, arch)
    except ValueError as exc:
        raise ScenarioStop(Outcome.BLOCKED, f"{BASELINE} fixture: {exc}") from None


async def _scenario(run: CellRun, base_url: str, issuer: OidcIssuer, db_url: str) -> None:
    cell = run.cell
    arch = debug_arch(cell)
    fixture = partial(_fixture, str(cell.guest_arch))
    caller = HttpCaller(cast(Exposure, cell.exposure), base_url, issuer)
    variant = variant_of(cell)
    if cell.kind == "rejection":
        boundary = boundary_of(cell)
        target = await debug_target(run, base_url, issuer, db_url, fixture)
        await prove_rejection(
            run,
            caller,
            boundary,
            rejection(cell.operation, boundary, target, variant, arch),
            snapshot_of(db_url, target, lane_for(cell).connect),
        )
        return
    tree, manifest = fixture()
    await on_lane_system(
        run,
        base_url,
        issuer,
        db_url,
        project=f"cov-{secrets.token_hex(4)}",
        body=partial(functional, run, caller, tree, manifest, db_url),
        provision=provision_gdbstub,
    )


def _cells() -> list[Cell]:
    host = platform.machine()
    return [
        c
        for c in tool_cells(TOOLS)
        if (c.provider == "local-libvirt" and c.guest_arch == host)
        or (c.provider == "remote-libvirt" and c.guest_arch in REMOTE_LANE_FAMILIES)
    ]


@pytest.mark.parametrize("cell", _cells(), ids=lambda cell: cell.id)
def test_debug_tool_cell(cell: Cell) -> None:
    """Prove one configuration × exposure × kind cell of a GDB debug tool."""
    run_tool_cell(cell, _scenario)
