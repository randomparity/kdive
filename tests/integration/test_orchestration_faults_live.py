"""Orchestration-fault cells: worker interruption, lost response, backing service (#3117).

``live_stack``-marked. The local node has one parameter per ``failure-resource/local-libvirt``
orchestration cell of this host's architecture. The remote node has one per remote orchestration
cell of every native architecture and skips the cells whose architecture is not the provider
host's. Each run writes one version-1 ``Evidence`` record under ``KDIVE_ARTIFACT_DIR``.
``docs/operating/runbooks/live-testing.md`` covers the preconditions, bindings and run.
"""

from __future__ import annotations

import platform
from functools import partial
from pathlib import Path

import pytest

from scripts.coverage_campaign.contract import Cell
from tests.integration.live_stack.orchestration_faults import (
    FAILURES,
    backing_service,
    lost_response,
)
from tests.integration.live_stack.remote_lifecycle import skip_foreign_provider
from tests.integration.live_stack.resource_limits import arch_failure, cells, failure
from tests.integration.live_stack.scenario import run_cell
from tests.integration.live_stack.worker_interruption import worker_interruption

pytestmark = pytest.mark.live_stack

_SCENARIOS = {
    "worker-interruption": worker_interruption,
    "lost-response": lost_response,
    "backing-service": backing_service,
}


@pytest.mark.parametrize("cell", cells("local-libvirt", FAILURES, platform.machine()), ids=failure)
def test_local_orchestration_fault(cell: Cell, tmp_path: Path) -> None:
    """Prove the cell's recovery outcome, no duplicates, protected state and cleanup."""
    run_cell(cell, partial(_SCENARIOS[failure(cell)], tmp=tmp_path, remote=False))


@pytest.mark.parametrize("cell", cells("remote-libvirt", FAILURES, None), ids=arch_failure)
def test_remote_orchestration_fault(cell: Cell, tmp_path: Path) -> None:
    """The same proofs on a separate remote-libvirt provider host (``REMOTE_PROVIDER_SSH``)."""
    skip_foreign_provider(cell)
    run_cell(cell, partial(_SCENARIOS[failure(cell)], tmp=tmp_path, remote=True))
