"""Foreign-architecture TCG upload and boot (#3845, ADR-0715).

``live_stack``-marked. One parameter: the ``tcg-upload-boot`` cell whose host architecture is
this host's (``tcg-upload-boot/ppc64le/x86_64`` on POWER, ``tcg-upload-boot/x86_64/ppc64le`` on
x86_64). It provisions the guest architecture's Fedora catalog image under TCG, uploads, installs
and boots the guest architecture's pinned ``longterm`` fixture kernel, checks the running release
and GNU build ID, and proves the TCG accelerator and owned cleanup. It writes one version-1
``Evidence`` record under ``KDIVE_ARTIFACT_DIR``; ``docs/operating/runbooks/live-testing.md``
covers the fixture copy, bindings and qualification.
"""

from __future__ import annotations

import platform
from functools import partial
from pathlib import Path

import pytest

from scripts.coverage_campaign.contract import Cell
from tests.integration.live_stack.scenario import run_cell
from tests.integration.live_stack.tcg_upload_boot import cells, scenario

pytestmark = pytest.mark.live_stack


@pytest.mark.parametrize(
    "cell", cells(platform.machine()), ids=lambda c: f"{c.host_arch}-{c.guest_arch}"
)
def test_tcg_upload_boot(cell: Cell, tmp_path: Path) -> None:
    """Upload → install → boot under TCG → kernel identity → owned cleanup."""
    run_cell(cell, partial(scenario, tmp=tmp_path))
