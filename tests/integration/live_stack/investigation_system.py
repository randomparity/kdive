"""The investigation tool cells' session System: one ``ready`` System with settled console parts.

``artifacts.list`` and ``artifacts.get`` read the console parts of one System per pytest session,
provisioned in ``KDIVE_PROJECT`` on first use. It boots the lane image of the host architecture
(:func:`~tests.integration.live_stack.tool_cells.lane_image`), so a ppc64le host boots a ppc64le
image and an architecture with no lane image stops the cell ``blocked`` (#3860).
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from typing import LiteralString
from uuid import UUID

from kdive.mcp.dev_harness import LiveStackClient, OidcIssuer
from kdive.providers.shared.runtime_paths import domain_name_for
from tests.integration.live_stack.cleanup import capacity_in_use, domain_disks, release_and_verify
from tests.integration.live_stack.scenario import acquire_image, catalog_profile, domain_xml
from tests.integration.live_stack.service_cells import _rows
from tests.integration.live_stack.spine import LOCAL_ALLOCATION_DISK_GB, provision_to_ready
from tests.integration.live_stack.tool_cells import Grants, HttpCaller, lane_image, one

PART_SETTLE_S = 60.0
PART_DEADLINE_S = 600.0
SYSTEM_PARTS: LiteralString = (
    "SELECT id, object_key FROM artifacts WHERE owner_kind = 'systems' AND owner_id = %s "
    "AND sensitivity = 'redacted' ORDER BY created_at DESC, id DESC"
)


def funded_project() -> str:
    """The project the bring-up onboarded with budget and quota (``KDIVE_PROJECT``)."""
    project = os.environ.get("KDIVE_PROJECT")
    assert project, "KDIVE_PROJECT is unset; source examples/local-libvirt/env.sh"
    return project


@dataclass
class System:
    """The session's System in ``KDIVE_PROJECT``; ``id`` is empty until it is ``ready``."""

    base_url: str
    issuer: OidcIssuer
    project: str
    allocation: str
    in_use_before: int
    id: str = ""
    disks: list[str] = field(default_factory=list)
    settled: bool = False


SYSTEMS: dict[str, System] = {}


def operator_token(caller: HttpCaller, project: str) -> str:
    return caller.token(Grants(f"{project}-cov", (project,), {project: "operator"}))


async def session_system(base_url: str, issuer: OidcIssuer, db_url: str) -> System:
    """The session's ``ready`` System with settled console parts, provisioned on first use."""
    if base_url in SYSTEMS:
        system = SYSTEMS[base_url]
        assert system.settled, "the session System failed to provision in an earlier cell"
        return system
    image, entry = lane_image()
    project = funded_project()
    operator = HttpCaller("direct", base_url, issuer)
    async with LiveStackClient.over_http(base_url, operator_token(operator, project)) as op:
        await acquire_image(op, image, entry.arch)
        in_use = await capacity_in_use(op)
        sizing = {"vcpus": 1, "memory_gb": 1, "disk_gb": LOCAL_ALLOCATION_DISK_GB}
        allocation = one(await op.call_tool("allocations.request", project=project, **sizing))
        system = System(base_url, issuer, project, allocation.object_id, in_use)
        SYSTEMS[base_url] = system
        profile = {**catalog_profile(entry, image, f"{project}-unread"), "vcpu": 1}
        profile["memory_mb"] = 1024
        system_id = await provision_to_ready(
            op, allocation_id=system.allocation, profile=profile, phase_name="session-system"
        )
    system.id = system_id
    system.disks = domain_disks(await asyncio.to_thread(domain_xml, system_id))
    await settled_parts(db_url, system_id)
    system.settled = True
    return system


async def settled_parts(db_url: str, system_id: str) -> None:
    """Wait until the System holds a redacted console part and the set stopped changing."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + PART_DEADLINE_S
    seen: list[str] = []
    stable_since = loop.time()
    while loop.time() < deadline:
        ids = [str(row["id"]) for row in await _rows(db_url, SYSTEM_PARTS, (system_id,))]
        if ids != seen:
            seen, stable_since = ids, loop.time()
        elif seen and loop.time() - stable_since >= PART_SETTLE_S:
            return
        await asyncio.sleep(10.0)
    raise AssertionError(f"System {system_id} console parts did not settle: {len(seen)} part(s)")


async def release_system(system: System) -> None:
    """Release the session System and prove its domain, disks and capacity were reclaimed."""
    operator = HttpCaller("direct", system.base_url, system.issuer)
    token = operator_token(operator, system.project)
    async with LiveStackClient.over_http(system.base_url, token) as op:
        if not system.id:
            one(await op.call_tool("allocations.release", allocation_id=system.allocation))
            return
        await release_and_verify(
            op,
            allocation_id=system.allocation,
            system_id=system.id,
            domain=domain_name_for(UUID(system.id)),
            disks=system.disks,
            in_use_before=system.in_use_before,
        )
