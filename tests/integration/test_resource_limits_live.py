"""Resource-boundary cells: minimum sizing, insufficient disk, slow boot (#3118).

``live_stack``-marked. The local node has one parameter per ``failure-resource/local-libvirt``
resource cell of this host's architecture. The remote node has one per remote resource cell of
every native architecture and skips the cells whose architecture is not the provider host's.
Each run writes one version-1 ``Evidence`` record under ``KDIVE_ARTIFACT_DIR``.
``docs/operating/runbooks/live-testing.md`` covers the fixtures, bindings and run.
"""

from __future__ import annotations

import platform
from functools import partial
from pathlib import Path

import pytest

from scripts.coverage_campaign.contract import Cell
from tests.integration.live_stack.remote_lifecycle import skip_foreign_provider
from tests.integration.live_stack.resource_limits import (
    RESOURCE_FAILURES,
    arch_failure,
    cells,
    failure,
    local_insufficient_disk,
    minimum,
    remote_insufficient_disk,
    slow_boot,
)
from tests.integration.live_stack.scenario import run_cell

pytestmark = pytest.mark.live_stack

_SCENARIOS = {
    "minimum-cpu-ram": partial(minimum, remote=False),
    "insufficient-disk": local_insufficient_disk,
    "slow-boot": partial(slow_boot, remote=False),
}


@pytest.mark.parametrize(
    "cell", cells("local-libvirt", RESOURCE_FAILURES, platform.machine()), ids=failure
)
def test_local_resource_boundary(cell: Cell, tmp_path: Path) -> None:
    """Prove the cell's resource outcome, no duplicates, protected state and cleanup."""
    run_cell(cell, partial(_SCENARIOS[failure(cell)], tmp=tmp_path))


_REMOTE = {
    "minimum-cpu-ram": partial(minimum, remote=True),
    "insufficient-disk": remote_insufficient_disk,
    "slow-boot": partial(slow_boot, remote=True),
}


@pytest.mark.parametrize("cell", cells("remote-libvirt", RESOURCE_FAILURES, None), ids=arch_failure)
def test_remote_resource_boundary(cell: Cell, tmp_path: Path) -> None:
    """The same proofs on a separate remote-libvirt provider host (``REMOTE_PROVIDER_SSH``)."""
    skip_foreign_provider(cell)
    run_cell(cell, partial(_REMOTE[failure(cell)], tmp=tmp_path))
