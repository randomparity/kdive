"""Prove the System lifecycle tool cells over HTTP on both providers (#3062, #3080, #3846).

``live_stack``-marked (ADR-0722). One parameter per local-libvirt contract cell of this host's
architecture and per x86_64 remote-libvirt contract cell of the six ``systems.*`` lifecycle
tools, per local cell of the three ``faultinject.*`` tools, and per remote ``faultinject.*``
cell of every native architecture, framed by
:func:`~tests.integration.live_stack.tool_cells.run_tool_cell`. A functional cell provisions its
provider's lane image in a fresh ``cov-<hex>`` project through
:func:`~tests.integration.live_stack.tool_cells.on_lane_system`, calls the tool in the cell's
exposure, proves its effect against the provider's libvirt domain, the guest over SSH and its
disks, and proves owned cleanup. A remote ``faultinject.*`` functional cell is the contract's
provider refusal: the tool refuses the ready lane System with ``capability_unsupported`` and
leaves its project unchanged. A rejection cell aims at the stack's
:func:`~tests.integration.live_stack.tool_cells.lane_target` for its provider, a torn-down System
and its released Allocation. A remote cell whose architecture is not the provider host's is
skipped. ``docs/operating/runbooks/live-testing.md`` covers the local run,
``docs/operating/runbooks/remote-live-stack.md`` the remote one.
"""

from __future__ import annotations

import asyncio
import json
import platform
import re
import secrets
import socket
import subprocess  # noqa: S404 - fixed argv, no shell  # nosec B404
import tempfile
import xml.etree.ElementTree as ET  # noqa: S405 - the worker's own domain XML  # nosec B405
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from functools import cache, partial
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import libvirt
import pytest

from kdive.domain.errors import ErrorCategory
from kdive.mcp.dev_harness import LiveStackClient, OidcIssuer
from kdive.mcp.responses import ToolResponse
from scripts.coverage_campaign.contract import Cell
from tests.integration.live_stack import faultinject_proof
from tests.integration.live_stack.cleanup import domain_disks
from tests.integration.live_stack.image_smoke import Endpoint, os_matches, ssh
from tests.integration.live_stack.remote_lifecycle import skip_foreign_provider
from tests.integration.live_stack.scenario import (
    CellRun,
    Provision,
    authorize_ssh,
    provision_catalog,
    ssh_probe,
)
from tests.integration.live_stack.spine import await_system_state, drain_job, ok, scalar
from tests.integration.live_stack.tool_cells import (
    IDENTITY_PROBE,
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
    run_tool_cell,
    tool_cells,
)
from tests.mcp.json_data import data_mapping, data_str

pytestmark = pytest.mark.live_stack

TOOLS = (
    "faultinject.inspect",
    "faultinject.reset",
    "faultinject.set",
    "systems.authorize_ssh_key",
    "systems.check_ssh_reachable",
    "systems.provision",
    "systems.reprovision",
    "systems.ssh_info",
    "systems.teardown",
)
# Each tool's project gate, and the role one rank below it (none below viewer).
_GATES = {
    "faultinject.inspect": "viewer",
    "faultinject.reset": "contributor",
    "faultinject.set": "contributor",
    "systems.authorize_ssh_key": "contributor",
    "systems.check_ssh_reachable": "viewer",
    "systems.provision": "contributor",
    "systems.reprovision": "contributor",
    "systems.ssh_info": "viewer",
    "systems.teardown": "admin",
}
_BELOW: dict[str, str | None] = {"viewer": None, "contributor": "viewer", "admin": "contributor"}
# Teardown answers an id outside the caller's projects with configuration_error, the others with
# not_found; each answer is byte-identical to the one for an absent id.
_CONFIG_ERROR_TOOLS = frozenset({"systems.teardown"})
# The SSH forward's listen address: loopback for local-libvirt, ``ssh_addr`` for remote-libvirt.
_HOSTFWD = re.compile(r"hostfwd=tcp:([^:,\s]+):(\d+)-:22")
_MARKER = "/root/kdive-cov-marker"
_LANE_VCPUS, _LANE_MEMORY_KIB = 2, 2 * 1024 * 1024
_KEYS = "cat /root/.ssh/authorized_keys"
Body = Callable[[HttpCaller, str, Guest], Awaitable[dict[str, object]]]


def _grants(project: str, role: str | None) -> Grants:
    """A token for ``project`` holding ``role``, or membership with no role."""
    return Grants(f"{project}-{role or 'member'}", (project,), {project: role} if role else {})


def _stranger() -> Grants:
    other = f"cov-{secrets.token_hex(4)}"
    return Grants(f"{other}-operator", (other,), {other: "operator"})


def _keypair(directory: Path) -> tuple[Path, str]:
    """A fresh ed25519 key under ``directory``: its private path and public line."""
    directory.mkdir(parents=True, exist_ok=True)
    key = directory / "id_ed25519"
    subprocess.run(  # noqa: S603,S607 - fixed argv  # nosec B603 B607
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "tool-cell", "-f", str(key)],
        check=True,
        timeout=30.0,
    )
    return key, (directory / "id_ed25519.pub").read_text(encoding="utf-8").strip()


@cache
def _public_key() -> str:
    """One valid public key the rejected ``authorize_ssh_key`` calls carry."""
    with tempfile.TemporaryDirectory() as scratch:
        return _keypair(Path(scratch))[1]


def _key_id(line: str) -> str:
    """``<type> <base64>`` of an ``authorized_keys`` line, ignoring options and comment."""
    tokens = line.split()
    start = next(i for i, t in enumerate(tokens) if t.startswith(("ssh-", "ecdsa-", "sk-")))
    return " ".join(tokens[start : start + 2])


def _keys(result: subprocess.CompletedProcess[str]) -> set[str]:
    assert result.returncode == 0, f"reading authorized_keys exited {result.returncode}"
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    return {_key_id(line) for line in lines if not line.startswith("#")}


def _defined(xml: Callable[[str], str], system_id: str) -> bool:
    try:
        xml(system_id)
    except libvirt.libvirtError as exc:
        if exc.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
            return False
        raise
    return True


def _banner(endpoint: Endpoint) -> str:
    with socket.create_connection((endpoint.host, endpoint.port), timeout=10.0) as conn:
        return conn.recv(256).decode("ascii", "replace").strip()


async def _call(
    caller: HttpCaller, tool: str, args: Mapping[str, object], token: str
) -> ToolResponse:
    return one(await caller.call(tool, args, token, discover=True))


def _provisioner(caller: HttpCaller, token: str) -> Provision:
    """Provision through the cell's exposure: the tool under test is ``systems.provision``."""

    async def provision(op: LiveStackClient, allocation_id: str, profile: dict[str, object]) -> str:
        args = {"allocation_id": allocation_id, "profile": profile}
        system_id = data_str(await _call(caller, "systems.provision", args, token), "system_id")
        await await_system_state(op, "provision", system_id, "ready")
        return system_id

    return provision


async def _provision(_caller: HttpCaller, _token: str, guest: Guest) -> dict[str, object]:
    domain = ET.fromstring(guest.lane.xml(guest.system_id))  # noqa: S314  # nosec B314
    vcpus = int(domain.findtext("vcpu") or 0)
    memory = domain.find("memory")
    assert memory is not None and memory.get("unit", "KiB") == "KiB", "domain memory unit"
    kib = int(memory.text or 0)
    assert (vcpus, kib) == (_LANE_VCPUS, _LANE_MEMORY_KIB), f"domain sized {vcpus}/{kib} KiB"
    return {"system": "ready", "boot_id_seen": True, "vcpus": vcpus, "memory_kib": kib}


async def _ssh_info(caller: HttpCaller, token: str, guest: Guest) -> dict[str, object]:
    env = await _call(caller, "systems.ssh_info", {"system_id": guest.system_id}, token)
    coords = data_mapping(env, "ssh")
    xml = guest.lane.xml(guest.system_id)
    forwarded = _HOSTFWD.search(xml)
    assert forwarded, "the domain XML carries no SSH forward"
    recorded = (forwarded.group(1), int(forwarded.group(2)))
    assert (coords.get("host"), coords.get("port")) == recorded, f"ssh_info {coords}"
    endpoint = Endpoint(str(coords["host"]), int(cast(int, coords["port"])))
    probe = await asyncio.to_thread(ssh_probe, endpoint, guest.key, IDENTITY_PROBE)
    uuid = ET.fromstring(xml).findtext("uuid") or ""  # noqa: S314  # nosec B314
    assert probe.get("product_uuid", "").lower() == uuid.lower(), "guest is not this domain"
    return {"user": coords.get("user"), "port_matches_domain": True, "guest_is_domain": True}


_FAULTS = faultinject_proof.TOOLS
_ARM = faultinject_proof.ARM


async def _inspect(caller: HttpCaller, token: str, guest: Guest) -> dict[str, object]:
    key, endpoint = guest.key, guest.endpoint
    # The tool under test is viewer-gated: the operator client arms and clears the knob.
    inert = {"system_id": guest.system_id, **faultinject_proof.INERT}
    ok(await scalar(guest.op, "faultinject.set", **inert), "arm")
    try:
        views = await asyncio.to_thread(faultinject_proof.guest_views, endpoint, key)
        env = await caller.call("faultinject.inspect", {"system_id": guest.system_id}, token)
        assert isinstance(env, ToolResponse), "expected one envelope"
        assert env.error_category is None, f"{env.error_category}: {env.detail}"
        knobs = data_mapping(env, "knobs")
        assert set(knobs) == set(faultinject_proof.KNOBS), f"knobs {sorted(knobs)}"
        for knob, view in views.items():
            assert view["present"] is True, f"the fixture kernel has no {knob}: {view}"
            faultinject_proof.assert_matches_guest(knobs[knob], view, knob)
        failslab = cast(dict[str, object], knobs["failslab"])
        assert failslab["armed"] is True, failslab
        assert cast(dict[str, object], knobs["fail_page_alloc"])["armed"] is False, knobs
    finally:
        await scalar(guest.op, "faultinject.reset", system_id=guest.system_id)
    return {"knobs": len(knobs), "matches_guest_debugfs": True, "armed_knob_reported": True}


async def _set(caller: HttpCaller, token: str, guest: Guest) -> dict[str, object]:
    key, endpoint = guest.key, guest.endpoint
    before = await asyncio.to_thread(faultinject_proof.guest_knob, endpoint, key, "failslab")
    assert (before["probability"], before["times"]) == (0, 1), f"failslab is not at rest: {before}"
    try:
        env = await faultinject_proof.arm(caller, token, guest, _ARM)
        reported = faultinject_proof.failslab_of(env)
        # The next atomic allocation can spend the one failure before the helper's readback.
        assert (reported["probability"], reported["verbose"]) == (100, 1), reported
        assert reported["times"] in (0, 1), reported
        assert reported["armed"] is (reported["times"] == 1), reported
        spent = await faultinject_proof.await_fired(endpoint, key)
        seen = await caller.call("faultinject.inspect", {"system_id": guest.system_id}, token)
        assert isinstance(seen, ToolResponse) and seen.error_category is None, seen
        inspected = faultinject_proof.failslab_of(seen)
        faultinject_proof.assert_matches_guest(inspected, spent, "failslab")
        assert inspected["armed"] is False, inspected
    finally:
        await faultinject_proof.reset(caller, token, guest)
    return {
        "failure_injected": True,
        "times_before": before["times"],
        "times_spent": spent["times"],
        "inspect_armed": False,
    }


async def _reset(caller: HttpCaller, token: str, guest: Guest) -> dict[str, object]:
    key, endpoint = guest.key, guest.endpoint
    await faultinject_proof.arm(caller, token, guest, faultinject_proof.INERT)
    armed = await asyncio.to_thread(faultinject_proof.guest_knob, endpoint, key, "failslab")
    assert armed["probability"] == 100, f"the guest did not arm failslab: {armed}"
    env = await faultinject_proof.reset(caller, token, guest)
    knobs = data_mapping(env, "knobs")
    assert all(cast(dict[str, object], knobs[k])["armed"] is False for k in knobs), knobs
    after = await asyncio.to_thread(faultinject_proof.guest_views, endpoint, key)
    for knob, view in after.items():
        faultinject_proof.assert_matches_guest(knobs[knob], view, knob)
    assert (after["failslab"]["probability"], after["failslab"]["interval"]) == (0, 1), after
    assert after["failslab"]["times"] == 1, after
    seen = await caller.call("faultinject.inspect", {"system_id": guest.system_id}, token)
    assert isinstance(seen, ToolResponse) and seen.error_category is None, seen
    inspected = faultinject_proof.failslab_of(seen)
    assert inspected["armed"] is False, inspected
    return {"disarmed_matches_guest_debugfs": True, "inspect_armed": False}


async def _authorize(caller: HttpCaller, token: str, guest: Guest) -> dict[str, object]:
    before = _keys(await asyncio.to_thread(ssh, guest.endpoint, guest.key, _KEYS))
    key, public = await asyncio.to_thread(_keypair, guest.scratch / "second")
    args = {"system_id": guest.system_id, "public_key": public}
    env = await _call(caller, "systems.authorize_ssh_key", args, token)
    await drain_job(guest.op, "authorize", env.object_id)
    after = _keys(await asyncio.to_thread(ssh, guest.endpoint, key, _KEYS))
    kept = _keys(await asyncio.to_thread(ssh, guest.endpoint, guest.key, _KEYS))
    assert after == kept == before | {_key_id(public)}, "authorized_keys changed beyond the key"
    return {"keys_before": len(before), "keys_after": len(after), "frame_key_kept": True}


async def _check(caller: HttpCaller, token: str, guest: Guest) -> dict[str, object]:
    env = await _call(caller, "systems.check_ssh_reachable", {"system_id": guest.system_id}, token)
    job = await drain_job(guest.op, "check", env.object_id)
    verdict = json.loads(job.refs["result"])
    assert verdict.get("reachable") is True, f"verdict {verdict}"
    banner = await asyncio.to_thread(_banner, guest.endpoint)
    assert banner.startswith("SSH-"), "the endpoint sent no SSH banner"
    active = await asyncio.to_thread(ssh, guest.endpoint, guest.key, "systemctl is-active sshd")
    assert active.stdout.strip() == "active", f"sshd is {active.stdout.strip()!r}"
    return {"verdict": "reachable", "banner": banner.split("-", 2)[1], "sshd": "active"}


async def _reprovision(caller: HttpCaller, token: str, guest: Guest) -> dict[str, object]:
    marked = await asyncio.to_thread(ssh, guest.endpoint, guest.key, f"touch {_MARKER}")
    assert marked.returncode == 0, f"marker write exited {marked.returncode}"
    old = list(guest.owned)
    profile = guest.lane.profile(f"{guest.project}-unread")
    args = {"system_id": guest.system_id, "profile": profile}
    env = await _call(caller, "systems.reprovision", args, token)
    await drain_job(guest.op, "reprovision", env.object_id)
    await await_system_state(guest.op, "reprovision", guest.system_id, "ready")
    guest.owned.extend(p for p in domain_disks(guest.lane.xml(guest.system_id)) if p not in old)
    after = guest.scratch / "after"
    after.mkdir()
    endpoint, key = await authorize_ssh(guest.op, guest.system_id, after, "cov")
    probe = await asyncio.to_thread(ssh_probe, endpoint, key)
    assert probe.get("boot_id") != guest.probe.get("boot_id"), "the guest did not reboot"
    assert os_matches(guest.lane.entry, probe), "the replacement guest is not the catalog image"
    marker = await asyncio.to_thread(ssh, endpoint, key, f"test -e {_MARKER}")
    assert marker.returncode == 1, "the old install's marker survived the reprovision"
    return {"ready": True, "boot_id_changed": True, "marker": "absent", "disks": len(guest.owned)}


async def _teardown(caller: HttpCaller, token: str, guest: Guest) -> dict[str, object]:
    env = await _call(caller, "systems.teardown", {"system_id": guest.system_id}, token)
    if env.status != "torn_down":
        await drain_job(guest.op, "teardown", env.object_id)
    await await_system_state(guest.op, "teardown", guest.system_id, "torn_down")
    defined = await asyncio.to_thread(_defined, guest.lane.xml, guest.system_id)
    assert not defined, "the domain is still defined"
    surviving = [path for path in guest.owned if not guest.lane.absent(path)]
    assert not surviving, f"owned disk(s) survived teardown: {surviving}"
    return {"system": "torn_down", "domain": "absent", "disks_absent": len(guest.owned)}


_FUNCTIONAL: dict[str, Body] = {
    "faultinject.inspect": _inspect,
    "faultinject.reset": _reset,
    "faultinject.set": _set,
    "systems.authorize_ssh_key": _authorize,
    "systems.check_ssh_reachable": _check,
    "systems.provision": _provision,
    "systems.reprovision": _reprovision,
    "systems.ssh_info": _ssh_info,
    "systems.teardown": _teardown,
}


async def _functional(
    run: CellRun, caller: HttpCaller, base_url: str, issuer: OidcIssuer, db_url: str
) -> None:
    tool = run.cell.operation
    project = f"cov-{secrets.token_hex(4)}"
    token = caller.token(_grants(project, _GATES[tool]))
    provision = _provisioner(caller, token) if tool == "systems.provision" else provision_catalog
    body = partial(_FUNCTIONAL[tool], caller, token)
    if tool in _FAULTS:  # the lane's stock kernel has no fault injection: boot the fixture
        body = partial(_on_fixture_kernel, run, body, *faultinject_proof.fixture(_arch(run)))
    await on_lane_system(
        run, base_url, issuer, db_url, project=project, body=body, provision=provision
    )


def _arch(run: CellRun) -> str:
    return str(run.cell.guest_arch)


async def _on_fixture_kernel(
    run: CellRun,
    body: Callable[[Guest], Awaitable[dict[str, object]]],
    tree: Path,
    manifest: dict[str, Any],
    guest: Guest,
) -> dict[str, object]:
    endpoint = await faultinject_proof.boot_fixture_kernel(run, guest, tree, manifest)
    return await body(replace(guest, endpoint=endpoint))


def _target_args(
    tool: str, target: LaneTarget, system_id: str, allocation_id: str
) -> dict[str, object]:
    profile = dict(target.profile)
    if tool == "systems.provision":
        return {"allocation_id": allocation_id, "profile": profile}
    args: dict[str, object] = {"system_id": system_id}
    if tool == "faultinject.set":
        args.update(faultinject_proof.INERT)
    if tool == "systems.authorize_ssh_key":
        args["public_key"] = _public_key()
    if tool == "systems.reprovision":
        args["profile"] = profile
    return args


def _rejection(tool: str, boundary: Boundary, target: LaneTarget) -> Rejection:
    args = _target_args(tool, target, target.system_id, target.allocation_id)
    gate = _GATES[tool]
    if boundary == "validation":
        key = "allocation_id" if tool == "systems.provision" else "system_id"
        return Rejection({**args, key: 7}, _grants(target.project, gate))
    if boundary == "authentication":
        # A viewer's issued-token control call is refused by role or readiness, writing nothing.
        return Rejection(args, _grants(target.project, "viewer"))
    if boundary == "authorization":
        return Rejection(args, _grants(target.project, _BELOW[gate]))
    category = (
        ErrorCategory.CONFIGURATION_ERROR
        if tool in _CONFIG_ERROR_TOOLS
        else ErrorCategory.NOT_FOUND
    )
    twin = _target_args(tool, target, str(uuid4()), str(uuid4()))
    return Rejection(args, _stranger(), frozenset({category.value}), absent_twin=twin)


async def _refused(
    run: CellRun, caller: HttpCaller, base_url: str, issuer: OidcIssuer, db_url: str
) -> None:
    """A remote faultinject cell: the tool refuses a ready provider-lane System (#3846)."""
    tool = run.cell.operation
    project = f"cov-{secrets.token_hex(4)}"
    token = caller.token(_grants(project, _GATES[tool]))
    snapshot = partial(project_state, db_url, project)
    body = partial(faultinject_proof.refused, caller, token, tool, snapshot)
    await on_lane_system(
        run, base_url, issuer, db_url, project=project, body=body, provision=provision_catalog
    )


async def _scenario(run: CellRun, base_url: str, issuer: OidcIssuer, db_url: str) -> None:
    caller = HttpCaller(cast(Exposure, run.cell.exposure), base_url, issuer)
    if run.cell.kind == "unsupported":
        await _refused(run, caller, base_url, issuer, db_url)
        return
    if run.cell.kind == "functional":
        await _functional(run, caller, base_url, issuer, db_url)
        return
    target = await lane_target(run, base_url, issuer, db_url)
    boundary = boundary_of(run.cell)
    snapshot = partial(project_state, db_url, target.project)
    await prove_rejection(
        run, caller, boundary, _rejection(run.cell.operation, boundary, target), snapshot
    )


def _cells() -> list[Cell]:
    host = platform.machine()
    return [
        c
        for c in tool_cells(TOOLS)
        if (c.provider == "local-libvirt" and c.guest_arch == host)
        or (
            c.provider == "remote-libvirt"
            # Every remote faultinject cell of every architecture (#3846).
            and (c.operation in _FAULTS or c.guest_arch in REMOTE_LANE_FAMILIES)
        )
    ]


@pytest.mark.parametrize("cell", _cells(), ids=lambda cell: cell.id)
def test_system_tool_cell(cell: Cell) -> None:
    """Prove one configuration × exposure × kind cell of a System lifecycle tool."""
    if cell.provider == "remote-libvirt":
        skip_foreign_provider(cell)
    run_tool_cell(cell, _scenario)
