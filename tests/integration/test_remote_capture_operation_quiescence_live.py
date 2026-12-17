"""Remote real-provider capture-operation ordering carrier (ADR-0558).

One parameter per native ``remote-quiescence`` cell; the cell whose architecture is not the
provider host's is skipped without a record.
"""

from __future__ import annotations

import pytest

from scripts.coverage_campaign.contract import Cell
from tests.integration.live_stack.remote_lifecycle import skip_foreign_provider
from tests.integration.live_stack.remote_quiescence import cells, require_remote_lane, scenario
from tests.integration.live_stack.scenario import run_cell


@pytest.mark.live_vm
@pytest.mark.live_vm_remote
@pytest.mark.parametrize("cell", cells(), ids=lambda cell: str(cell.guest_arch))
def test_remote_capture_operation_waits_for_fresh_monitor_ordering(cell: Cell) -> None:
    """Run the Resource-bound TLS proof against an accepted, held native NBD operation."""
    require_remote_lane()
    skip_foreign_provider(cell)
    run_cell(cell, scenario)
