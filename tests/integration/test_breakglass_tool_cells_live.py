"""Prove the break-glass provider tool cells over HTTP on both providers (#3112, #3846).

``live_stack``-marked (ADR-0722). One parameter per local-libvirt contract cell of this host's
architecture and per x86_64 remote-libvirt contract cell of ``ops.force_release``,
``ops.force_teardown``, ``ops.resolve_recovery_orphan`` and
``systems.resolve_external_boot_conflict``, and per local cell of this host's architecture and
remote cell of every native architecture of ``ops.recover_stranded_activation``, framed by
:func:`~tests.integration.live_stack.tool_cells.run_tool_cell`. A functional ``force_teardown``
cell provisions its provider's lane image in a fresh ``cov-<hex>`` project through
:func:`~tests.integration.live_stack.tool_cells.on_lane_system`, tears it down as a platform admin
outside that project, and proves the owned domain and disks gone while the provider's other
domains and the lane's staged base stay. A functional ``force_release`` cell uses the same frame:
it releases the Allocation during an unfinished provision and proves that the slot stays held
until the guest is gone (:mod:`~tests.integration.live_stack.held_change`, #4080). The other
functional cells run on the installed authority lanes through
:func:`~tests.integration.live_stack.authority_cells.run_authority_cell` (#3186):
``resolve_recovery_orphan`` runs its #3185 fault arm, called by an outside platform admin through
the cell's exposure; ``resolve_external_boot_conflict`` runs its conflict arm on the frame's own
client. ``recover_stranded_activation`` runs
:func:`~tests.integration.live_stack.stranded_activation.recovered` on an authority frame that
leaves its System on the worker (ADR-0816); the contract has no remote functional cell for it, as
the recovery is local-libvirt only (#3859). A remote cell whose architecture is not the provider
host's is skipped. A rejection cell aims at the stack's
:func:`~tests.integration.live_stack.tool_cells.lane_target` for its provider.
``docs/operating/runbooks/live-testing.md`` covers both lanes.
"""

from __future__ import annotations

import asyncio
import platform
import secrets
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Protocol, cast
from uuid import UUID, uuid4

import libvirt
import psycopg
import pytest

from kdive.domain.errors import ErrorCategory
from kdive.mcp.dev_harness import OidcIssuer
from kdive.mcp.responses import ToolResponse
from kdive.providers.shared.runtime_paths import domain_name_for
from scripts.coverage_campaign.contract import Cell
from tests.integration.live_stack import authority_faults, stranded_activation
from tests.integration.live_stack.authority_cells import (
    exposed,
    platform_admin_grants,
    run_authority_cell,
)
from tests.integration.live_stack.authority_faults import ToolCall
from tests.integration.live_stack.authority_lane import AuthoritySystem
from tests.integration.live_stack.held_change import (
    held_provision_release,
    require_stoppable_workers,
)
from tests.integration.live_stack.image_smoke import staged_image
from tests.integration.live_stack.remote_lifecycle import (
    observer,
    remote_host,
    remote_kdive_domains,
    skip_foreign_provider,
    staged_base_volume,
)
from tests.integration.live_stack.scenario import CellRun
from tests.integration.live_stack.spine import await_system_state, drain_job, worker_libvirt_uri
from tests.integration.live_stack.tool_cells import (
    LANE_IMAGES,
    REMOTE_LANE_FAMILIES,
    Boundary,
    Exposure,
    Grants,
    Guest,
    HttpCaller,
    LaneTarget,
    Rejection,
    boundary_of,
    lane_target,
    on_lane_system,
    one,
    project_state,
    prove_rejection,
    remote_lane_image,
    run_tool_cell,
    tool_cells,
)

pytestmark = pytest.mark.live_stack

TOOLS = (
    "ops.force_release",
    "ops.force_teardown",
    "ops.resolve_recovery_orphan",
    "systems.resolve_external_boot_conflict",
    "ops.recover_stranded_activation",
)
_RELEASE = "ops.force_release"
_TEARDOWN = "ops.force_teardown"
_CONFLICT = "systems.resolve_external_boot_conflict"
_STRANDED = stranded_activation.TOOL
_REMOTE = "remote-libvirt"
_REASON = "coverage #3112"


class _Arm(Protocol):
    """A #3185 fault arm: it constructs one tool's state for the cell's guest architecture."""

    def __call__(
        self,
        system: AuthoritySystem,
        db_url: str,
        call: ToolCall,
        /,
        *,
        kernel_tree: Path,
        guest_arch: str,
    ) -> Awaitable[dict[str, object]]: ...


async def _conflict_arm(
    system: AuthoritySystem, db_url: str, _call: ToolCall, *, kernel_tree: Path, guest_arch: str
) -> dict[str, object]:
    return await authority_faults.recorded_conflict(
        system, db_url, kernel_tree=kernel_tree, guest_arch=guest_arch
    )


_ARMS: dict[str, _Arm] = {
    "ops.resolve_recovery_orphan": authority_faults.quarantined_orphan,
    _CONFLICT: _conflict_arm,
    _STRANDED: stranded_activation.recovered,
}


def _platform(role: str) -> Grants:
    """A ``role`` platform principal with a fresh project of its own and no role in any other."""
    project = f"cov-{secrets.token_hex(4)}"
    return Grants(f"{project}-{role}", (project,), {}, (role,))


def _grants(project: str, role: str) -> Grants:
    return Grants(f"{project}-{role}", (project,), {project: role})


def _stranger() -> Grants:
    other = f"cov-{secrets.token_hex(4)}"
    return _grants(other, "operator")


async def _call(
    caller: HttpCaller, tool: str, args: Mapping[str, object], token: str
) -> ToolResponse:
    return one(await caller.call(tool, args, token, discover=True))


async def _audit_rows(db_url: str, principal: str, tool: str, scope: str) -> int:
    """``platform_audit_log`` rows ``principal`` wrote for ``tool`` on ``scope``."""
    async with await psycopg.AsyncConnection.connect(db_url) as conn:
        await conn.set_read_only(True)
        cursor = await conn.execute(
            "SELECT count(*) FROM platform_audit_log "
            "WHERE principal = %s AND tool = %s AND scope = %s",
            (principal, tool, scope),
        )
        row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


def _volume_present(conn: libvirt.virConnect, pool: str, volume: str) -> bool:
    found = conn.storagePoolLookupByName(pool)
    found.refresh(0)
    try:
        found.storageVolLookupByName(volume)
    except libvirt.libvirtError as exc:
        if exc.get_error_code() == libvirt.VIR_ERR_NO_STORAGE_VOL:
            return False
        raise
    return True


def _inventory(cell: Cell) -> tuple[set[str], bool]:
    """The provider's ``kdive-`` domains, and whether the lane's staged base still exists."""
    if cell.provider == _REMOTE:
        host = remote_host()
        image = remote_lane_image(str(cell.guest_arch))
        conn = observer(host.dest)
        try:
            present = _volume_present(conn, host.pool, staged_base_volume(image))
            return remote_kdive_domains(conn), present
        finally:
            conn.close()
    conn = libvirt.open(worker_libvirt_uri())
    try:
        domains = remote_kdive_domains(conn)
    finally:
        conn.close()
    return domains, staged_image(LANE_IMAGES[platform.machine()]) is not None


def _defined(xml: Callable[[str], str], system_id: str) -> bool:
    try:
        xml(system_id)
    except libvirt.libvirtError as exc:
        if exc.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
            return False
        raise
    return True


async def _force_teardown(
    run: CellRun, caller: HttpCaller, db_url: str, guest: Guest
) -> dict[str, object]:
    """Tear the frame's System down as an outside platform admin; unrelated resources stay."""
    admin = _platform("platform_admin")
    domain = domain_name_for(UUID(guest.system_id))
    domains, base = await asyncio.to_thread(_inventory, run.cell)
    assert domain in domains, "the provider does not list the frame's domain"
    assert base, "the lane's staged base is missing before the teardown"
    args = {"system_id": guest.system_id, "reason": _REASON}
    env = await _call(caller, _TEARDOWN, args, caller.token(admin))
    if env.status != "torn_down":
        await drain_job(guest.op, "force-teardown", env.object_id)
    await await_system_state(guest.op, "force-teardown", guest.system_id, "torn_down")
    assert not await asyncio.to_thread(_defined, guest.lane.xml, guest.system_id), (
        "the domain is still defined"
    )
    surviving = [path for path in guest.owned if not guest.lane.absent(path)]
    assert not surviving, f"owned disk(s) survived the forced teardown: {surviving}"
    after, kept = await asyncio.to_thread(_inventory, run.cell)
    assert after == domains - {domain}, (
        f"provider domains changed beyond the torn-down one: {sorted(after ^ domains)}"
    )
    assert kept, "the lane's staged base did not survive the forced teardown"
    scope = f"{guest.project}:{guest.system_id}"
    rows = await _audit_rows(db_url, admin.subject, _TEARDOWN, scope)
    assert rows == 1, f"{rows} platform_audit_log rows for the forced teardown"
    return {
        "system": "torn_down",
        "domain": "absent",
        "disks_absent": len(guest.owned),
        "other_domains_kept": len(after),
        "staged_base": "present",
        "platform_audit_rows": rows,
    }


async def _force_release(caller: HttpCaller, db_url: str, guest: Guest) -> dict[str, object]:
    """Release the frame's Allocation as an outside platform admin, during a provider change."""
    admin = _platform("platform_admin")
    call = exposed(caller, caller.token(admin))
    observed = await held_provision_release(guest, db_url, call, reason=_REASON)
    scope = f"{guest.project}:{observed['allocation']}"
    rows = await _audit_rows(db_url, admin.subject, _RELEASE, scope)
    assert rows == 1, f"{rows} platform_audit_log rows for the forced release"
    return {**observed, "platform_audit_rows": rows}


async def _authority(
    run: CellRun, caller: HttpCaller, base_url: str, issuer: OidcIssuer, db_url: str
) -> None:
    """Run the tool's fault arm on an authority-owned System; an outside platform admin calls."""
    call = exposed(caller, caller.token(platform_admin_grants()))
    tool = run.cell.operation

    async def body(system: AuthoritySystem, tree: Path, _manifest: object) -> dict[str, object]:
        arm = _ARMS.get(tool)
        assert arm is not None, f"no fault arm constructs {tool}'s state"
        return await arm(
            system, db_url, call, kernel_tree=tree, guest_arch=str(run.cell.guest_arch)
        )

    project = f"cov-{secrets.token_hex(4)}"
    # The stranded shape is a System the fixed worker keeps (ADR-0816).
    relocate = tool != _STRANDED
    await run_authority_cell(
        run, base_url, issuer, db_url, body, project=project, relocate=relocate
    )


def _args(tool: str, system_id: str, allocation_id: str) -> dict[str, object]:
    if tool == _RELEASE:
        return {"allocation_id": allocation_id, "reason": _REASON}
    if tool == _TEARDOWN:
        return {"system_id": system_id, "reason": _REASON}
    if tool == _STRANDED:
        return stranded_activation.rejection_args(system_id)
    if tool == "ops.resolve_recovery_orphan":
        return {
            "system_id": system_id,
            "object_identities": ["cov-orphan"],
            "disposition": "delete",
        }
    return {
        "system_id": system_id,
        "operation": "restore-recorded-source",
        "observed_identity": "sha256:" + "0" * 64,
    }


def _rejection(tool: str, boundary: Boundary, target: LaneTarget) -> Rejection:
    args = _args(tool, target.system_id, target.allocation_id)
    key = {_RELEASE: "allocation_id", _STRANDED: stranded_activation.ID_KEY}.get(tool, "system_id")
    if tool != _CONFLICT:
        # The ops tools gate on platform_admin before resolving the object; platform_operator is
        # the platform role below it, and its issued-token call writes only its denial audit row.
        if boundary == "validation":
            return Rejection({**args, key: 7}, _platform("platform_admin"))
        return Rejection(args, _platform("platform_operator"))
    if boundary == "validation":
        return Rejection({**args, key: 7}, _grants(target.project, "admin"))
    if boundary == "authentication":
        return Rejection(args, _grants(target.project, "viewer"))
    if boundary == "authorization":
        return Rejection(args, _grants(target.project, "contributor"))
    # A System outside the caller's projects answers exactly like an absent one: not_found.
    twin = _args(tool, str(uuid4()), str(uuid4()))
    return Rejection(
        args, _stranger(), frozenset({ErrorCategory.NOT_FOUND.value}), absent_twin=twin
    )


async def _scenario(run: CellRun, base_url: str, issuer: OidcIssuer, db_url: str) -> None:
    caller = HttpCaller(cast(Exposure, run.cell.exposure), base_url, issuer)
    tool = run.cell.operation
    if run.cell.kind == "functional":
        if tool == _TEARDOWN:
            body = partial(_force_teardown, run, caller, db_url)
        elif tool == _RELEASE:
            require_stoppable_workers()
            body = partial(_force_release, caller, db_url)
        else:
            await _authority(run, caller, base_url, issuer, db_url)
            return
        project = f"cov-{secrets.token_hex(4)}"
        await on_lane_system(run, base_url, issuer, db_url, project=project, body=body)
        return
    target = await lane_target(run, base_url, issuer, db_url)
    boundary = boundary_of(run.cell)
    snapshot = partial(project_state, db_url, target.project)
    await prove_rejection(run, caller, boundary, _rejection(tool, boundary, target), snapshot)


def _cells() -> list[Cell]:
    host = platform.machine()
    return [
        c
        for c in tool_cells(TOOLS)
        if (c.provider == "local-libvirt" and c.guest_arch == host)
        or (
            c.provider == _REMOTE
            and (c.operation == _STRANDED or c.guest_arch in REMOTE_LANE_FAMILIES)
        )
    ]


@pytest.mark.parametrize("cell", _cells(), ids=lambda cell: cell.id)
def test_breakglass_tool_cell(cell: Cell) -> None:
    """Prove one configuration × exposure × kind cell of a break-glass provider tool."""
    if cell.provider == _REMOTE:
        skip_foreign_provider(cell)
    run_tool_cell(cell, _scenario)
