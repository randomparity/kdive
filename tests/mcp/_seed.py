"""Shared DB seeding helpers for the retrieve-plane MCP tool tests (#24).

`seed_crashed_system` inserts a granted Allocation + a `crashed` System; `seed_run_on_system`
inserts an Investigation + a `succeeded` Run carrying a `debuginfo_ref`, plus a `run_steps`
`build` row whose `result` jsonb records the build-id. Both `test_artifacts_tools.py` and
`test_vmcore_tools.py` import from here, so neither test module imports the other.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.db.repositories import ALLOCATIONS, INVESTIGATIONS, RUNS, SYSTEMS
from kdive.domain.capacity.state import (
    AllocationState,
    InvestigationState,
    RunState,
    SystemState,
)
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.lifecycle.records import Allocation, Investigation, Run, System
from kdive.providers.core.resource_registration import register_discovered_resource
from kdive.providers.local_libvirt.discovery import LocalLibvirtDiscovery
from tests.providers.local_libvirt.fakes import FakeLibvirtConn
from tests.support.open_hosts import open_hosts

_DT = datetime(2026, 1, 1, tzinfo=UTC)

_PROFILE: dict[str, Any] = {
    "schema_version": 1,
    "arch": "x86_64",
    "vcpu": 4,
    "memory_mb": 4096,
    "disk_gb": 20,
    "boot_method": "direct-kernel",
    "kernel_source_ref": "git+https://git.kernel.org/pub/scm/linux.git#v6.9",
    "provider": {
        "local-libvirt": {
            "domain_xml_params": {"machine": "q35"},
            "rootfs": {
                "kind": "local",
                "path": "/var/lib/kdive/rootfs/fedora-40.qcow2",
            },
            "crashkernel": "256M",
        }
    },
}


async def seed_crashed_system(
    pool: AsyncConnectionPool,
    *,
    project: str = "proj",
    profile: dict[str, Any] | None = None,
) -> str:
    """Insert a granted Allocation and a `crashed` System; return the System id.

    ``profile`` overrides the default ``local``-rootfs provisioning profile (e.g. to seed a
    ``catalog``-rootfs System for the kdump-capability admission gate, ADR-0361).
    """
    disc = LocalLibvirtDiscovery(
        host_uri="qemu:///system",
        connect=lambda: FakeLibvirtConn(),
        concurrent_allocation_cap=2,
    )
    async with pool.connection() as conn:
        res = await register_discovered_resource(
            conn, disc.list_resources()[0], pool="local-libvirt", cost_class="local"
        )
        await open_hosts(conn)
        alloc = await ALLOCATIONS.insert(
            conn,
            Allocation(
                id=uuid4(),
                created_at=_DT,
                updated_at=_DT,
                principal="u",
                project=project,
                resource_id=res.id,
                state=AllocationState.GRANTED,
            ),
        )
        system = await SYSTEMS.insert(
            conn,
            System(
                id=uuid4(),
                created_at=_DT,
                updated_at=_DT,
                principal="u",
                project=project,
                allocation_id=alloc.id,
                state=SystemState.CRASHED,
                provisioning_profile=profile if profile is not None else _PROFILE,
                domain_name="kdive-x",
            ),
        )
    return str(system.id)


async def seed_run_on_system(
    pool: AsyncConnectionPool,
    sys_id: str,
    *,
    debuginfo_ref: str | None,
    build_id: str | None,
    project: str = "proj",
    expected_boot_failure: dict[str, Any] | None = None,
) -> str:
    """Insert an Investigation + a `succeeded` Run on the System, plus a `build` step row.

    The Run carries ``debuginfo_ref``; the ``run_steps`` build row records ``build_id`` in its
    ``result`` jsonb (the postmortem reads it for provenance). A ``None`` ``build_id`` omits
    the build step row (the "Run not built" case).

    ``expected_boot_failure`` (default ``None``) seeds the Run's declared boot-failure
    metadata. It is validated by the domain ``ExpectedBootFailure`` model at construction, so a
    supplied dict must be schema-valid (``kind == "console_crash"`` and a non-empty ``pattern``).
    """
    async with pool.connection() as conn:
        inv = await INVESTIGATIONS.insert(
            conn,
            Investigation(
                id=uuid4(),
                created_at=_DT,
                updated_at=_DT,
                principal="u",
                project=project,
                title="t",
                state=InvestigationState.ACTIVE,
            ),
        )
        run = await RUNS.insert(
            conn,
            Run(
                id=uuid4(),
                created_at=_DT,
                updated_at=_DT,
                principal="u",
                project=project,
                investigation_id=inv.id,
                system_id=UUID(sys_id),
                target_kind=ResourceKind.LOCAL_LIBVIRT,
                state=RunState.SUCCEEDED,
                build_profile={},
                debuginfo_ref=debuginfo_ref,
                expected_boot_failure=expected_boot_failure,
            ),
        )
        if build_id is not None:
            result = {"build_id": build_id, "kernel_ref": "k", "debuginfo_ref": debuginfo_ref}
            await conn.execute(
                "INSERT INTO run_steps (run_id, step, state, result) "
                "VALUES (%s, 'build', 'succeeded', %s)",
                (run.id, Jsonb(result)),
            )
    return str(run.id)
