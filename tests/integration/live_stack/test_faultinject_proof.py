"""Which fault-injection tool cells the System carrier binds (#3846)."""

from __future__ import annotations

from tests.integration.live_stack import faultinject_proof
from tests.integration.live_stack.tool_cells import tool_cells


def test_remote_bound_admits_exactly_the_remote_rejection_cells() -> None:
    cells = tool_cells(tuple(sorted(faultinject_proof.TOOLS)))
    bound = [c for c in cells if faultinject_proof.remote_bound(c)]
    assert bound == [c for c in cells if c.provider == "remote-libvirt" and c.kind == "rejection"]
    assert {c.operation for c in bound} == faultinject_proof.TOOLS
    assert {c.guest_arch for c in bound} == {"x86_64", "ppc64le"}
    # Three tools, two architectures, two configurations, two exposures, four boundaries.
    assert len(bound) == 3 * 2 * 2 * 2 * 4


def test_remote_bound_refuses_the_unsupported_and_local_cells() -> None:
    cells = tool_cells(tuple(sorted(faultinject_proof.TOOLS)))
    # The contract classes the remote functional cells as the server's unsupported refusal.
    unsupported = [c for c in cells if c.provider == "remote-libvirt" and c.kind == "unsupported"]
    local = [c for c in cells if c.provider == "local-libvirt"]
    assert unsupported and local
    assert not any(faultinject_proof.remote_bound(c) for c in unsupported + local)
