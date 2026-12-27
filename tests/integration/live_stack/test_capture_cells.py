"""Unit tests of the local capture cell oracles, options and rejections (no stack needed)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import struct
import subprocess
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest

from kdive.domain.errors import ErrorCategory
from kdive.mcp.responses import ToolResponse
from kdive.profiles.provisioning import FADUMP_MIN_MEMORY_MB, ProvisioningProfile
from scripts.coverage_campaign.contract import HANDLER_REFUSAL, Cell, build_contract
from scripts.coverage_campaign.evidence import Outcome
from tests.integration.live_stack import capture_cells
from tests.integration.live_stack.capture_cells import (
    PANIC,
    REFUSED_REASON,
    TOOLS,
    CaptureTarget,
    Session,
    crash_evidence,
    crash_profile,
    current_boot_baseline,
    fadump_armed,
    kdump_armed,
    lane_keys,
    options,
    panic_seen,
    refusal_of,
    rejection,
    require_core,
    require_tool,
    script_facts,
    snapshot_of,
    transcript_names,
    variant_of,
    vmcore_body,
    vmcoreinfo,
)
from tests.integration.live_stack.image_smoke import Endpoint
from tests.integration.live_stack.scenario import CellRun, ScenarioStop, catalog_profile
from tests.integration.live_stack.spine import (
    ConsoleObservation,
    SpinePhaseError,
    poll_for_new_console_part,
)
from tests.integration.live_stack.tool_cells import Grants, Guest, HttpCaller, boundary_of

_MANIFEST = {"build_id": "ab" * 20, "release": "6.18.54-kdive"}
_INFO = f"OSRELEASE={_MANIFEST['release']}\nPAGESIZE=4096\nBUILD-ID={'ab' * 20}\n".encode()
_TARGET = CaptureTarget("cov-t", "sys-1", "run-1", "ses-1", {}, ())


def _note(name: bytes, desc: bytes) -> bytes:
    padded = name + b"\0" * (-len(name) % 4)
    return struct.pack("<III", len(name), len(desc), 0) + padded + desc + b"\0" * (-len(desc) % 4)


def _elf(notes: bytes, *, load: bytes = b"", xnum: bool = False) -> bytes:
    """A 64-bit LE ELF core: one PT_NOTE and one PT_LOAD segment, after the headers."""
    phoff, phentsize, phnum = 64, 56, 2
    shoff = phoff + phnum * phentsize
    data_at = shoff + 64
    header = bytearray(64)
    header[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<QQ", header, 0x20, phoff, shoff if xnum else 0)
    struct.pack_into("<HH", header, 0x36, phentsize, 0xFFFF if xnum else phnum)
    note = struct.pack("<IIQQQQQQ", 4, 0, data_at, 0, 0, len(notes), len(notes), 4)
    pload = struct.pack("<IIQQQQQQ", 1, 0, data_at + len(notes), 0, 0, len(load), len(load), 0)
    section = bytearray(64)
    struct.pack_into("<I", section, 44, phnum)
    return bytes(header) + note + pload + bytes(section) + notes + load


def _kdump(info: bytes, *, block: int = 4096) -> bytes:
    header = bytearray(block)
    header[:8] = b"KDUMP   "
    struct.pack_into("<i", header, 428, block)
    sub = bytearray(block)
    offset = 2 * block
    struct.pack_into("<qQ", sub, 32, offset, len(info))
    return bytes(header) + bytes(sub) + info


def test_vmcoreinfo_reads_the_elf_note_and_ignores_strings_elsewhere() -> None:
    notes = _note(b"CORE", b"\0" * 16) + _note(b"VMCOREINFO", _INFO)
    core = _elf(notes, load=b"OSRELEASE=%s\nBUILD-ID=%20phN\n")
    info = vmcoreinfo(io.BytesIO(core))
    assert info == _INFO
    require_core(info, _MANIFEST)


def test_vmcoreinfo_reads_the_extended_program_header_count() -> None:
    core = _elf(_note(b"VMCOREINFO", _INFO), xnum=True)
    assert vmcoreinfo(io.BytesIO(core)) == _INFO


def test_vmcoreinfo_reads_the_kdump_compressed_block() -> None:
    info = vmcoreinfo(io.BytesIO(_kdump(_INFO)))
    assert info == _INFO
    require_core(info, _MANIFEST)


@pytest.mark.parametrize(
    "core",
    [b"\0" * 64, _elf(_note(b"CORE", b"x" * 8)), _kdump(b"")],
    ids=["unknown-format", "no-elf-note", "no-kdump-block"],
)
def test_vmcoreinfo_fails_without_a_block(core: bytes) -> None:
    with pytest.raises(AssertionError):
        vmcoreinfo(io.BytesIO(core))


@pytest.mark.parametrize(
    "info",
    [
        _INFO.replace(b"ab" * 20, b"cd" * 20),
        _INFO.replace(b"6.18.54-kdive", b"6.17.0"),
        _INFO + b"BUILD-ID=" + b"ab" * 20 + b"\n",
        _INFO.replace(b"OSRELEASE", b"XSRELEASE"),
    ],
    ids=["build-id", "release", "duplicate", "missing"],
)
def test_require_core_rejects_another_identity(info: bytes) -> None:
    with pytest.raises(AssertionError):
        require_core(info, _MANIFEST)


def _profile() -> dict[str, object]:
    return {
        "arch": "x86_64",
        "provider": {"local-libvirt": {"rootfs": {"kind": "catalog", "name": "img"}}},
    }


@pytest.mark.parametrize(
    ("crash", "expected"),
    [
        ("kdump", {"destructive_ops": ["force_crash"], "crashkernel": "256M"}),
        ("host_dump", {"destructive_ops": ["force_crash"], "debug": {"preserve_on_crash": True}}),
        ("target", {"destructive_ops": ["force_crash"]}),
        ("live", {}),
    ],
)
def test_crash_profile_adds_only_its_options(crash: str, expected: dict[str, object]) -> None:
    profile = _profile()
    edited = crash_profile(profile, crash)
    local = cast(dict[str, object], edited["provider"])["local-libvirt"]
    assert local == {"rootfs": {"kind": "catalog", "name": "img"}, **expected}
    assert profile == _profile(), "the lane profile was changed in place"


def test_crash_profile_refuses_unknown_options() -> None:
    with pytest.raises(AssertionError):
        crash_profile(_profile(), "netdump")


def _fadump_profile() -> dict[str, object]:
    entry = cast(Any, SimpleNamespace(arch="ppc64le"))
    lane = catalog_profile(entry, "img", "ref", capture_cells.FADUMP_SIZING)
    return crash_profile(lane, "fadump")


def test_fadump_profile_is_valid_at_the_frame_size() -> None:
    profile = _fadump_profile()
    local = cast(dict[str, Any], profile["provider"])["local-libvirt"]
    assert local["destructive_ops"] == ["force_crash"]
    assert (local["crashkernel"], local["debug"]) == ("512M", {"fadump": True})
    parsed = ProvisioningProfile.parse(profile)
    assert parsed.memory_mb == FADUMP_MIN_MEMORY_MB
    assert capture_cells.FADUMP_SIZING.request()["memory_gb"] == FADUMP_MIN_MEMORY_MB // 1024


def test_fadump_profile_has_no_remote_form() -> None:
    remote = {"arch": "ppc64le", "provider": {"remote-libvirt": {"base_image_volume": "b"}}}
    with pytest.raises(AssertionError, match="remote"):
        crash_profile(remote, "fadump")


@pytest.mark.parametrize(("crash", "stop"), [("fadump", ScenarioStop), ("kdump", SpinePhaseError)])
def test_provision_blocks_only_a_fadump_cell_without_host_fadump(
    monkeypatch: pytest.MonkeyPatch, crash: str, stop: type[Exception]
) -> None:
    # Admission refuses debug.fadump on a host whose QEMU lacks pseries fadump (ADR-0349). The
    # same refusal of a profile without fadump is an admission defect, not a prerequisite.
    async def refused(*_a: object) -> str:
        raise SpinePhaseError(
            "provision",
            "error envelope",
            error_category="configuration_error",
            data={"reason": "pseries_fadump_unsupported", "qemu_floor": "10.2"},
        )

    monkeypatch.setattr(capture_cells, "provision_catalog", refused)
    profile: dict[str, object] = {"arch": "ppc64le", "provider": {"local-libvirt": {}}}
    provision = capture_cells.provision_with(crash)
    with pytest.raises(stop) as raised:
        asyncio.run(provision(cast(Any, None), "alloc", profile))
    if isinstance(raised.value, ScenarioStop):
        assert raised.value.outcome is Outcome.BLOCKED


def test_provision_keeps_another_refusal_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(*_a: object) -> str:
        raise SpinePhaseError("provision", "error envelope", data={"reason": "other"})

    monkeypatch.setattr(capture_cells, "provision_catalog", refused)
    profile: dict[str, object] = {"arch": "ppc64le", "provider": {"local-libvirt": {}}}
    with pytest.raises(SpinePhaseError):
        asyncio.run(capture_cells.provision_with("fadump")(cast(Any, None), "alloc", profile))


def _cells(arch: str = "x86_64") -> list[Cell]:
    return [
        c
        for c in build_contract().cells
        if c.operation in TOOLS and c.provider == "local-libvirt" and c.guest_arch == arch
    ]


def test_options_follow_each_functional_and_unsupported_cell() -> None:
    expected = {
        "control.force_crash": "kdump",
        "introspect.from_vmcore": "kdump",
        "introspect.run": "live",
        "introspect.script": "live",
        "postmortem.crash": "kdump",
        "vmcore.fetch/kdump": "kdump",
        "vmcore.fetch/host_dump": "host_dump",
        "vmcore.fetch/fadump": "live",
    }
    seen = {}
    for cell in _cells():
        if cell.kind == "rejection":
            continue
        variant = cell.scenario_id.split("/")[2]
        key = f"{cell.operation}/{variant}" if cell.operation == "vmcore.fetch" else cell.operation
        seen[key] = options(cell)
    assert seen == expected


def _remote_cells(arch: str = "x86_64") -> list[Cell]:
    return [
        c
        for c in build_contract().cells
        if c.operation in TOOLS and c.provider == "remote-libvirt" and c.guest_arch == arch
    ]


def test_variant_of_reads_either_provider() -> None:
    local = next(c for c in _cells() if c.operation == "vmcore.fetch" and c.kind == "functional")
    remote = next(c for c in _remote_cells() if c.operation == "vmcore.fetch")
    assert variant_of(local) == local.scenario_id.split("/")[2]
    assert variant_of(remote) == remote.scenario_id.split("/")[3]


def test_options_follow_each_remote_functional_and_unsupported_cell() -> None:
    expected = {
        "introspect.run": "live",
        "introspect.script": "live",
        "control.force_crash": "kdump",
        "introspect.from_vmcore": "kdump",
        "postmortem.crash": "kdump",
        "vmcore.fetch/kdump": "kdump",
        "vmcore.fetch/host_dump": "host_dump",
        "vmcore.fetch/console": "host_dump",
        "vmcore.fetch/gdbstub": "host_dump",
    }
    seen = {}
    for cell in _remote_cells():
        if cell.kind == "rejection":
            continue
        op = cell.operation
        seen[f"{op}/{variant_of(cell)}" if op == "vmcore.fetch" else op] = options(cell)
    assert seen == expected


def test_remote_live_introspection_uses_the_live_install() -> None:
    cells = [
        c
        for c in _remote_cells()
        if c.kind == "functional" and c.operation in ("introspect.run", "introspect.script")
    ]
    assert len(cells) == 8
    assert {options(cell) for cell in cells} == {"live"}
    local = [c for c in _cells() if c.operation == "introspect.run" and c.kind == "functional"]
    assert {options(c) for c in local} == {"live"}


def _remote_profile() -> dict[str, object]:
    return {"arch": "x86_64", "provider": {"remote-libvirt": {"base_image_volume": "b"}}}


@pytest.mark.parametrize(
    ("crash", "expected"),
    [
        ("kdump", {"destructive_ops": ["force_crash"], "crashkernel": "256M"}),
        ("host_dump", {"destructive_ops": ["force_crash"], "host_dump": True}),
        ("target", {"destructive_ops": ["force_crash"]}),
        ("live", {}),
    ],
)
def test_remote_crash_profile_edits_only_the_remote_section(
    crash: str, expected: dict[str, object]
) -> None:
    profile = _remote_profile()
    edited = crash_profile(profile, crash)
    assert edited["provider"] == {"remote-libvirt": {"base_image_volume": "b", **expected}}
    assert profile == _remote_profile(), "the lane profile was changed in place"


def test_refusal_of_accepts_only_the_handler_refusal() -> None:
    data = {"method": "console", "reason": REFUSED_REASON}
    refusal = ToolResponse.failure("run-1", ErrorCategory.CONFIGURATION_ERROR, data=data)
    assert refusal_of(refusal, "console") == {
        "error_category": "configuration_error",
        "reason": REFUSED_REASON,
        "method": "console",
    }
    wrong = [
        ToolResponse.failure(
            "run-1", ErrorCategory.CONFIGURATION_ERROR, data={**data, "reason": "x"}
        ),
        ToolResponse.failure("run-1", ErrorCategory.NOT_FOUND, data=data),
        ToolResponse.failure(
            "run-1", ErrorCategory.CONFIGURATION_ERROR, refs={"job_id": "j"}, data=data
        ),
    ]
    for env in wrong:
        with pytest.raises(AssertionError):
            refusal_of(env, "console")
    with pytest.raises(AssertionError):
        refusal_of(refusal, "gdbstub")
    assert HANDLER_REFUSAL.endswith(REFUSED_REASON)


def test_lane_keys_keep_host_keys_remotely() -> None:
    observed = {"host_os": "rocky:10.2", "host_arch": "x86_64", "guest_os": "fedora:43"}
    assert lane_keys(observed) == {"guest_os": "fedora:43"}
    assert lane_keys(observed, remote=True) == observed


def test_options_follow_each_ppc64le_cell() -> None:
    local = {
        "control.force_crash": "kdump",
        "introspect.from_vmcore": "kdump",
        "introspect.run": "live",
        "introspect.script": "live",
        "postmortem.crash": "kdump",
        "vmcore.fetch/kdump": "kdump",
        "vmcore.fetch/host_dump": "host_dump",
        "vmcore.fetch/fadump": "fadump",
    }
    remote = {key: value for key, value in local.items() if key != "vmcore.fetch/fadump"} | {
        "vmcore.fetch/console": "host_dump",
        "vmcore.fetch/gdbstub": "host_dump",
    }
    for cells, expected in ((_cells("ppc64le"), local), (_remote_cells("ppc64le"), remote)):
        seen = {}
        for cell in cells:
            if cell.kind == "rejection":
                continue
            op = cell.operation
            seen[f"{op}/{variant_of(cell)}" if op == "vmcore.fetch" else op] = options(cell)
        assert seen == expected


@pytest.mark.parametrize(
    ("provider", "arch", "operation", "kind", "exposure", "override"),
    [
        ("local-libvirt", "ppc64le", "control.force_crash", "functional", "direct", True),
        ("local-libvirt", "ppc64le", "control.force_crash", "functional", "gateway", True),
        ("remote-libvirt", "ppc64le", "control.force_crash", "functional", "direct", False),
        ("local-libvirt", "x86_64", "control.force_crash", "functional", "direct", False),
        ("local-libvirt", "ppc64le", "control.force_crash", "rejection", "direct", False),
        ("local-libvirt", "ppc64le", "vmcore.fetch", "functional", "direct", False),
    ],
)
def test_force_crash_silences_systemd_status_only_on_local_power_install(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    provider: str,
    arch: str,
    operation: str,
    kind: str,
    exposure: str,
    override: bool,
) -> None:
    from unittest.mock import AsyncMock, MagicMock, call

    cell = SimpleNamespace(
        provider=provider, guest_arch=arch, operation=operation, kind=kind, exposure=exposure
    )
    run = CellRun(cast(Cell, cell), MagicMock())
    guest = MagicMock(scratch=tmp_path)
    guest.op.call_tool = AsyncMock(return_value=ToolResponse.success("job", "running"))
    deep = AsyncMock(return_value="run-1")
    monkeypatch.setattr(capture_cells, "deep_body", deep)
    monkeypatch.setattr(capture_cells, "ssh_endpoint", AsyncMock())
    asyncio.run(capture_cells.boot(run, guest, tmp_path, _MANIFEST))
    assert deep.await_args is not None
    step = deep.await_args.kwargs.get("step")
    if not override:
        assert step is None
        return
    assert step is not None
    asyncio.run(step("install", "run-1"))
    asyncio.run(step("boot", "run-1"))
    assert guest.op.call_tool.await_args_list == [
        call("runs.install", run_id="run-1", cmdline="systemd.show_status=false"),
        call("runs.boot", run_id="run-1"),
    ]


def _vmcore_cell(arch: str, variant: str, provider: str = "local-libvirt") -> Cell:
    cells = _cells(arch) if provider == "local-libvirt" else _remote_cells(arch)
    return next(
        c
        for c in cells
        if c.operation == "vmcore.fetch" and variant_of(c) == variant and c.kind != "rejection"
    )


@pytest.mark.parametrize(
    ("arch", "variant", "frame"),
    [
        ("ppc64le", "fadump", "catalog"),
        ("ppc64le", "kdump", "lane"),
        ("x86_64", "fadump", "lane"),
        ("x86_64", "host_dump", "lane"),
    ],
)
def test_frame_gives_only_the_fadump_cell_the_fadump_size(
    monkeypatch: pytest.MonkeyPatch, arch: str, variant: str, frame: str
) -> None:
    calls: list[tuple[str, object]] = []
    profiles: list[dict[str, object]] = []

    async def provisioned(_op: object, _allocation: str, profile: dict[str, object]) -> str:
        profiles.append(profile)
        return "sys-1"

    async def framed(name: str, kwargs: dict[str, Any]) -> None:
        calls.append((name, kwargs.get("sizing")))
        lane_profile: dict[str, object] = {"arch": arch, "provider": {"local-libvirt": {}}}
        await kwargs["provision"](None, "alloc", lane_profile)

    async def lane(*_a: object, **kwargs: Any) -> None:
        await framed("lane", kwargs)

    async def catalog(*_a: object, **kwargs: Any) -> None:
        await framed("catalog", kwargs)
        # The catalog frame hands its body the System; the cell's body sees it as a Guest.
        await kwargs["body"]("op", "sys-1", ["owned"])

    async def observed(*_a: object) -> tuple[Endpoint, Path, dict[str, str]]:
        return Endpoint("h", 22), Path("key"), {"uid": "0"}

    async def body(guest: Guest) -> dict[str, object]:
        return {"system": guest.system_id, "owned": guest.owned, "project": guest.project}

    monkeypatch.setattr(capture_cells, "provision_catalog", provisioned)
    monkeypatch.setattr(capture_cells, "on_lane_system", lane)
    monkeypatch.setattr(capture_cells, "on_catalog_system", catalog)
    monkeypatch.setattr(capture_cells, "observe_guest", observed)
    monkeypatch.setattr(capture_cells, "lane_image", lambda: ("img", SimpleNamespace()))
    monkeypatch.setattr(capture_cells, "lane_for", lambda _cell: SimpleNamespace(entry=None))
    proved: dict[str, object] = {}
    cell = _vmcore_cell(arch, variant)
    run = SimpleNamespace(cell=cell, observed={}, prove=proved.__setitem__)
    asyncio.run(
        capture_cells.on_cell_system(
            cast(CellRun, run), "http://s", cast(Any, None), "db", project="p", body=body
        )
    )
    sizing = capture_cells.FADUMP_SIZING if frame == "catalog" else None
    assert calls == [(frame, sizing)]
    section = cast(dict[str, Any], profiles[0]["provider"])["local-libvirt"]
    assert (section.get("debug") == {"fadump": True}) is (frame == "catalog")
    if frame == "catalog":
        effect = {"exposure": cell.exposure, "system": "sys-1", "owned": ["owned"], "project": "p"}
        assert proved == {"effect": effect}


def test_rejection_covers_every_boundary_of_every_tool() -> None:
    cells = [c for c in _cells() if c.kind == "rejection" and not c.id.endswith("/capability")]
    pairs = {(c.operation, boundary_of(c)) for c in cells}
    assert {tool for tool, _ in pairs} == set(TOOLS)
    for tool, boundary in pairs:
        call = rejection(tool, boundary, _TARGET)
        key = "system_id" if tool == "control.force_crash" else "run_id"
        key = "session_id" if tool.startswith("introspect.r") or tool.endswith("script") else key
        if boundary == "validation":
            assert call.args[key] == 7
        else:
            assert call.args[key] == {"system_id": "sys-1", "run_id": "run-1"}.get(key, "ses-1")
        role = call.grants.roles.get("cov-t")
        if boundary == "authentication":
            assert role == "viewer"
        if boundary == "authorization":
            # One rank below each tool's gate: admin for force_crash, viewer for from_vmcore.
            below = {"control.force_crash": "operator", "introspect.from_vmcore": None}
            assert role == below.get(tool, "viewer")
            assert call.categories == {"authorization_denied"}
        if boundary == "project-isolation":
            assert "cov-t" not in call.grants.projects
            assert set(call.grants.roles.values()) == {"admin"}
            assert call.absent_twin is not None and call.absent_twin[key] != call.args[key]
            expected = (
                "configuration_error"
                if tool in ("control.force_crash", "introspect.run", "introspect.script")
                else "not_found"
            )
            assert call.categories == {expected}


def test_vmcore_fetch_rejection_names_the_cell_method() -> None:
    assert rejection("vmcore.fetch", "authorization", _TARGET).args["method"] == "kdump"
    call = rejection("vmcore.fetch", "validation", _TARGET, method="fadump")
    assert call.args["method"] == "fadump"
    assert "method" not in rejection("postmortem.crash", "authorization", _TARGET).args


def _sealed_boot(item: ToolResponse, release: str) -> ToolResponse:
    """The read of a baseline part that carries the running boot's banner (a sealed boot)."""
    text = f"[    0.000000] Linux version {release} (builder)\n"
    return ToolResponse.success(
        item.object_id,
        "ready",
        data={"content": text, "content_truncated": False, "size_bytes": len(text.encode())},
        refs={"object": item.refs["object"]},
    )


def test_force_crash_accepts_the_crash_kernel_part(tmp_path: Path) -> None:
    # The observer feeds the combined predicate, and the result names the form that matched.
    from unittest.mock import AsyncMock

    import tests.integration.live_stack.capture_cells as capture
    from tests.integration.live_stack.evidence import EvidenceWriter

    text = _console("kdump-crash-kernel-part.txt")
    old = ToolResponse.success(
        "old", "ready", refs={"object": "local/systems/system-1/console-part-1-000000"}
    )
    new = ToolResponse.success(
        "new", "ready", refs={"object": "local/systems/system-1/console-part-1-000001"}
    )
    read = ToolResponse.success(
        "new",
        "ready",
        data={"content": text, "content_truncated": False, "size_bytes": len(text.encode())},
        refs={"object": new.refs["object"]},
    )
    responses = [
        ToolResponse.collection("system-1", "ready", [old]),
        _sealed_boot(old, _FIXTURE_RELEASE),
        ToolResponse.collection("system-1", "ready", [old, new]),
        read,
    ]
    run = SimpleNamespace(
        writer=EvidenceWriter(tmp_path),
        artifacts=[],
        cell=SimpleNamespace(id="force-crash", guest_arch="x86_64", provider="local-libvirt"),
    )
    session = SimpleNamespace(
        armed=AsyncMock(),
        crash=AsyncMock(),
        guest=SimpleNamespace(
            op=SimpleNamespace(call_tool=AsyncMock(side_effect=responses)), system_id="system-1"
        ),
        run=run,
        manifest={**_MANIFEST, "release": _FIXTURE_RELEASE},
    )

    result = asyncio.run(capture.force_crash_body(cast(Session, session)))

    assert result["crash_evidence"] == "crash_kernel"
    assert result["console_part_sha256"] == hashlib.sha256(b"new").hexdigest()


@pytest.mark.parametrize(
    ("provider", "prefix", "position"),
    [("local-libvirt", "local", "1-000000"), ("remote-libvirt", "remote-libvirt", "0-000002")],
)
def test_force_crash_accepts_the_first_part_of_an_unsealed_boot(
    tmp_path: Path, provider: str, prefix: str, position: str
) -> None:
    # Native run 1 (#3882): the Run's fixture boot sealed no part before the crash, so the
    # local baseline moves to generation 1. The remote collector keeps appending to generation 0.
    from unittest.mock import AsyncMock

    from tests.integration.live_stack.evidence import EvidenceWriter

    text = _POWER_BANNER + _POWER_BOOT + "[   24.106381][ T3396] loop: module loaded\r\n"
    text += _RESERVATION + "[    0.000000][    T0] radix-mmu: Mapped\r\n" * 13
    text += _VERSION + " (build"
    old = ToolResponse.success(
        "old", "ready", refs={"object": f"{prefix}/systems/system-1/console-part-0-000001"}
    )
    new = ToolResponse.success(
        "new", "ready", refs={"object": f"{prefix}/systems/system-1/console-part-{position}"}
    )
    read = ToolResponse.success(
        "new",
        "ready",
        data={"content": text, "content_truncated": False, "size_bytes": len(text.encode())},
        refs={"object": new.refs["object"]},
    )
    responses = [ToolResponse.collection("system-1", "ready", [old])]
    if provider == "local-libvirt":
        responses.append(_sealed_boot(old, "6.17.1-300.fc44.ppc64le"))
    responses += [
        ToolResponse.collection("system-1", "ready", [old, new]),
        read,
    ]
    session = SimpleNamespace(
        armed=AsyncMock(),
        crash=AsyncMock(),
        guest=SimpleNamespace(
            op=SimpleNamespace(call_tool=AsyncMock(side_effect=responses)), system_id="system-1"
        ),
        run=SimpleNamespace(
            writer=EvidenceWriter(tmp_path),
            artifacts=[],
            cell=SimpleNamespace(id="force-crash", guest_arch="ppc64le", provider=provider),
        ),
        manifest={**_MANIFEST, "release": _FIXTURE_RELEASE},
    )

    result = asyncio.run(capture_cells.force_crash_body(cast(Session, session)))

    assert result["crash_evidence"] == "crash_kernel"


def test_panic_seen_needs_the_release_on_the_panic_record() -> None:
    line = f"{PANIC}: NMI: Not continuing\nCPU: 0 UID: 0 PID: 0 Comm: swapper Not tainted "
    assert panic_seen(line + "6.18.54-kdive #1", "6.18.54-kdive")
    assert not panic_seen(line + "6.17.0 #1", "6.18.54-kdive")
    assert not panic_seen("6.18.54-kdive booted", "6.18.54-kdive")
    # The release elsewhere in the part is not the panic's.
    banner = "Fedora Linux 44 (Kernel 6.18.54-kdive on x86_64)\n"
    assert not panic_seen(banner + line + "6.17.0 #1", "6.18.54-kdive")
    assert not panic_seen(line + "6.17.0 #1\n" + banner, "6.18.54-kdive")
    assert not panic_seen(line + "6.18.54-kdive.1 #1", "6.18.54-kdive")


_CONSOLE_FIXTURES = Path(__file__).parent / "fixtures" / "console"
# The fixture kernel the live runs booted; it also loads itself as its kdump crash kernel.
_FIXTURE_RELEASE = "6.18.54-g1b357ecb3213"


def _console(name: str) -> str:
    """A sanitized excerpt of real console bytes; the serial stream ends lines in CRLF."""
    return (_CONSOLE_FIXTURES / name).read_text().replace("\n", "\r\n")


def test_crash_evidence_accepts_the_kdump_crash_kernel_boot() -> None:
    # #3254: on a kdump-armed guest the crashing kernel's panic never reaches the serial
    # console; the sealed post-crash part holds the crash kernel's banner and elfcorehdr= line.
    part = _console("kdump-crash-kernel-part.txt")

    assert not panic_seen(part, _FIXTURE_RELEASE)
    assert crash_evidence(part, _FIXTURE_RELEASE) == "crash_kernel"


def test_crash_evidence_rejects_a_normal_fixture_boot() -> None:
    # The same fixture banner on a normal boot carries no elfcorehdr= on its command line.
    assert crash_evidence(_console("fixture-boot-snapshot.txt"), _FIXTURE_RELEASE) is None


def test_crash_evidence_prefers_the_console_panic() -> None:
    panic = f"{PANIC}: sysrq triggered crash\r\nCPU: 0 PID: 1 Comm: sh {_FIXTURE_RELEASE} #1\r\n"
    part = _console("kdump-crash-kernel-part.txt")

    assert crash_evidence(panic + part, _FIXTURE_RELEASE) == "console_panic"


def test_crash_evidence_fails_closed_on_incomplete_or_foreign_records() -> None:
    part = _console("kdump-crash-kernel-part.txt")
    banner_end = part.index("\r\n", part.index("Linux version")) + 2
    record_end = part.index("\r\n", banner_end) + 2
    banner, record = part[:banner_end], part[banner_end:record_end]

    # A part sealed inside the crash kernel's command line record is not yet evidence.
    assert crash_evidence(part[: part.index("elfcorehdr=") + 20], _FIXTURE_RELEASE) is None
    # Another release, or the fixture release as a prefix of a longer one.
    assert crash_evidence(part, "6.17.0") is None
    assert (
        crash_evidence(part.replace(_FIXTURE_RELEASE, f"{_FIXTURE_RELEASE}.1"), _FIXTURE_RELEASE)
        is None
    )
    # A crash-kernel command line with no banner before it belongs to no bound boot.
    assert crash_evidence(record + banner, _FIXTURE_RELEASE) is None
    # The banner's next boot record must be the crash kernel's: a later boot does not count.
    other = banner.replace(_FIXTURE_RELEASE, "6.17.0")
    assert crash_evidence(banner + other + record, _FIXTURE_RELEASE) is None
    # kdump service text alone is not a crash-kernel boot.
    saved = "[    3.211476] kdump[408]: saving vmcore-dmesg.txt complete\r\n"
    assert crash_evidence(saved, _FIXTURE_RELEASE) is None


_POWER_BANNER = f"[    0.000000] Linux version {_FIXTURE_RELEASE} (gcc 15.2.1) #1 SMP\r\n"
_POWER_BOOT = "[    0.000000] Kernel command line: root=/dev/vda2 ro console=hvc0\r\n"
_POWER_CRASH = "[    0.000000] Kernel command line: elfcorehdr=0x9f00000 root=/dev/vda2 ro\r\n"
_TAGGED_BANNER = _POWER_BANNER.replace("] Linux", "][    T0] Linux")
_VERSION = _TAGGED_BANNER.partition(" (")[0]
_RESERVATION = (
    "[    0.000000][    T0] OF: fdt: Reserving 512 KiB of memory at 0x9f00000 for elfcorehdr\r\n"
)


def test_crash_evidence_binds_the_power_reservation_to_the_next_early_boot_banner() -> None:
    part = _RESERVATION + _TAGGED_BANNER
    assert crash_evidence(part, _FIXTURE_RELEASE, arch="ppc64le") == "crash_kernel"
    assert crash_evidence(part, _FIXTURE_RELEASE) is None


@pytest.mark.parametrize("suffix", [" (", " (builder", " (builder) #1 SMP\r"])
def test_crash_evidence_accepts_a_complete_power_release_in_a_cut_banner(suffix: str) -> None:
    part = _RESERVATION + _VERSION + suffix
    assert crash_evidence(part, _FIXTURE_RELEASE, arch="ppc64le") == "crash_kernel"
    assert crash_evidence(part, _FIXTURE_RELEASE) is None


@pytest.mark.parametrize(
    "part",
    [
        _POWER_BANNER + _RESERVATION,
        _RESERVATION + _VERSION,
        _RESERVATION + _VERSION + " ",
        _RESERVATION + _VERSION + ".1 (",
        _RESERVATION + _VERSION + " unexpected",
        _RESERVATION.rstrip() + _VERSION + " (",
        _RESERVATION + _POWER_BOOT + _VERSION + " (",
        _POWER_BANNER + _POWER_CRASH.rstrip(),
        f"{PANIC}\nCPU: 0 PID: 1 {_FIXTURE_RELEASE} #1",
        _RESERVATION + _TAGGED_BANNER.replace(_FIXTURE_RELEASE, _FIXTURE_RELEASE + ".1"),
        _RESERVATION + _POWER_BANNER.replace(_FIXTURE_RELEASE, "other") + _TAGGED_BANNER,
        _RESERVATION + _POWER_BOOT + _TAGGED_BANNER,
        _RESERVATION + "[    0.000000] Command line: ro\r\n" + _TAGGED_BANNER,
        _RESERVATION + "[    1.000000] unrelated boot\r\n" + _TAGGED_BANNER,
        "echo " + _RESERVATION + _TAGGED_BANNER,
        _RESERVATION.replace("0x9f00000", "0x") + _TAGGED_BANNER,
        _POWER_BANNER + _RESERVATION + _POWER_CRASH,
    ],
)
def test_crash_evidence_rejects_unbound_power_reservations(part: str) -> None:
    assert crash_evidence(part, _FIXTURE_RELEASE, arch="ppc64le") is None


def test_crash_evidence_reads_the_ppc64le_command_line_record() -> None:
    part = _POWER_BANNER + "[    0.000000] Found initrd\r\n" + _POWER_CRASH
    assert crash_evidence(part, _FIXTURE_RELEASE, arch="ppc64le") == "crash_kernel"
    assert crash_evidence(_POWER_BANNER + _POWER_BOOT, _FIXTURE_RELEASE, arch="ppc64le") is None
    # x86_64 reads only setup_arch's `Command line:` record, which ppc64le never prints.
    assert crash_evidence(part, _FIXTURE_RELEASE) is None
    assert crash_evidence(part, _FIXTURE_RELEASE, arch="x86_64") is None


def test_crash_evidence_on_ppc64le_ignores_the_x86_64_record() -> None:
    x86_only = _POWER_BANNER + "[    0.000000] Command line: elfcorehdr=0x9f00000 ro\r\n"
    assert crash_evidence(x86_only, _FIXTURE_RELEASE, arch="ppc64le") is None
    assert crash_evidence(x86_only, _FIXTURE_RELEASE, arch="x86_64") == "crash_kernel"


def test_crash_evidence_refuses_an_unknown_architecture() -> None:
    with pytest.raises(KeyError):
        crash_evidence(_POWER_BANNER + _POWER_CRASH, _FIXTURE_RELEASE, arch="s390x")


def test_force_crash_body_reads_the_record_of_the_cell_architecture(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    from tests.integration.live_stack.evidence import EvidenceWriter

    text = _POWER_BANNER + _POWER_CRASH
    old = ToolResponse.success(
        "old", "ready", refs={"object": "local/systems/system-1/console-part-1-000000"}
    )
    new = ToolResponse.success(
        "new", "ready", refs={"object": "local/systems/system-1/console-part-1-000001"}
    )
    read = ToolResponse.success(
        "new",
        "ready",
        data={"content": text, "content_truncated": False, "size_bytes": len(text.encode())},
        refs={"object": new.refs["object"]},
    )
    responses = [
        ToolResponse.collection("system-1", "ready", [old]),
        _sealed_boot(old, _FIXTURE_RELEASE),
        ToolResponse.collection("system-1", "ready", [old, new]),
        read,
    ]
    session = SimpleNamespace(
        armed=AsyncMock(),
        crash=AsyncMock(),
        guest=SimpleNamespace(
            op=SimpleNamespace(call_tool=AsyncMock(side_effect=responses)), system_id="system-1"
        ),
        run=SimpleNamespace(
            writer=EvidenceWriter(tmp_path),
            artifacts=[],
            cell=SimpleNamespace(id="force-crash", guest_arch="ppc64le", provider="local-libvirt"),
        ),
        manifest={**_MANIFEST, "release": _FIXTURE_RELEASE},
    )

    result = asyncio.run(capture_cells.force_crash_body(cast(Session, session)))

    assert result["crash_evidence"] == "crash_kernel"


def test_transcript_names_whole_words_only() -> None:
    transcript = "RELEASE: 6.18.54-kdive\n  4242  1  0  kcov0a1b  IN\nffff loop 40960\n"
    assert transcript_names(transcript, "6.18.54-kdive", "kcov0a1b", "loop") == []
    assert transcript_names("RELEASE: 6.18.54-kdive.1\nloop0", "6.18.54-kdive", "loop") == [
        "6.18.54-kdive",
        "loop",
    ]


def test_script_facts_parse_the_release_and_sentinels() -> None:
    assert script_facts("release=6.18\ntask=41:kcov1\n") == ("6.18", ["41:kcov1"])
    with pytest.raises(AssertionError):
        script_facts("task=41:kcov1\n")


def test_lane_keys_drop_kernel_fields() -> None:
    observed = {
        "accelerator": "kvm",
        "guest_os": "fedora:44",
        "guest_arch": "x86_64",
        "image_sha256": "0" * 64,
        "kernel_sha256": "1" * 64,
        "kernel_build_id": "ab" * 20,
        "kernel_source_sha": "2" * 40,
        "kernel_config_sha256": "3" * 64,
        "compiler_id": "gcc",
    }
    assert lane_keys(observed) == {
        "accelerator": "kvm",
        "guest_os": "fedora:44",
        "guest_arch": "x86_64",
        "image_sha256": "0" * 64,
    }


def test_missing_dependency_blocks() -> None:
    missing = ToolResponse.failure(
        "r", ErrorCategory.MISSING_DEPENDENCY, detail="crash(8) is not installed"
    )
    with pytest.raises(ScenarioStop) as stop:
        require_tool(missing, "crash")
    assert stop.value.outcome is Outcome.BLOCKED
    with pytest.raises(AssertionError):
        require_tool(ToolResponse.failure("r", ErrorCategory.NOT_FOUND, detail="x"), "crash")
    done = ToolResponse.success("r", "ok")
    assert require_tool(done, "crash") is done


class _Caller:
    def __init__(self, answer: ToolResponse) -> None:
        self.answer = answer

    def token(self, grants: Grants) -> str:
        return "t"

    async def call(
        self, tool: str, args: Mapping[str, object], token: str, *, discover: bool = False
    ) -> ToolResponse:
        return self.answer


def _session(answer: ToolResponse) -> Session:
    run = cast(CellRun, SimpleNamespace(cell=SimpleNamespace(operation="postmortem.crash")))
    caller = cast(HttpCaller, _Caller(answer))
    role = Grants("s", ("p",))
    return Session(run, cast(Guest, None), caller, role, _MANIFEST, "run-1", Endpoint("h", 22))


def test_exposed_call_missing_a_dependency_is_blocked() -> None:
    missing = ToolResponse.failure("r", ErrorCategory.MISSING_DEPENDENCY, detail="no crash(8)")
    with pytest.raises(ScenarioStop) as stop:
        asyncio.run(_session(missing).exposed(run_id="run-1"))
    assert stop.value.outcome is Outcome.BLOCKED
    other = ToolResponse.failure("r", ErrorCategory.NOT_FOUND, detail="x")
    with pytest.raises(AssertionError):
        asyncio.run(_session(other).exposed(run_id="run-1"))


def test_kdump_armed_reads_the_crash_kernel_and_the_service() -> None:
    assert kdump_armed({"loaded": "1", "kdump": "active"})
    assert not kdump_armed({"loaded": "0", "kdump": "activating"})


# --- the crash baseline of a boot with no sealed console part ---------------------------------

_FIXTURE_BOOT = f"[    0.000000] Linux version {_MANIFEST['release']} (builder)\n"
_DISTRO_BOOT = "[    0.000000] Linux version 6.17.1-300.fc44.ppc64le (builder)\n"


def _part(position: tuple[int, int]) -> ToolResponse:
    return ToolResponse.success(f"part-{position[0]}-{position[1]}", "ok")


def _observed(texts: dict[tuple[int, int], str]) -> tuple[ConsoleObservation, list[str]]:
    """An observation whose baseline holds ``texts``' parts; returns it and the parts it reads."""
    observation = ConsoleObservation(baseline={p: _part(p) for p in texts})
    by_id = {_part(p).object_id: text for p, text in texts.items()}
    reads: list[str] = []

    async def text(client: object, item: ToolResponse) -> str:
        del client
        reads.append(item.object_id)
        return by_id[item.object_id]

    observation.text = text
    return observation, reads


def _baseline(texts: dict[tuple[int, int], str]) -> tuple[tuple[int, int], list[str]]:
    observation, reads = _observed(texts)
    asyncio.run(current_boot_baseline(observation, cast(Any, None), _MANIFEST["release"]))
    position = max(observation.baseline)
    moved = [r["baseline"] for r in observation.records if "baseline" in r]
    assert moved == ([[position[0], -1]] if position[1] < 0 else []), "the record names a move"
    return position, reads


def test_crash_baseline_stays_on_a_sealed_fixture_boot() -> None:
    position, reads = _baseline({(0, 0): _DISTRO_BOOT, (1, 0): "x\n" + _FIXTURE_BOOT, (1, 1): ""})
    assert position == (1, 1)
    assert reads == ["part-1-0"], "only the newest generation is read, up to the banner"


def test_crash_baseline_recognizes_a_tagged_boot() -> None:
    tagged = _TAGGED_BANNER.replace(_FIXTURE_RELEASE, _MANIFEST["release"])
    position, _ = _baseline({(1, 0): tagged})
    assert position == (1, 0)


def test_crash_baseline_moves_past_a_previous_boot() -> None:
    # The fixture boot of the cell's Run printed less than one part: gen 1 is not sealed yet.
    position, _ = _baseline({(0, 0): _DISTRO_BOOT, (0, 1): "boot\n"})
    assert position == (1, -1)


def test_crash_baseline_reads_a_bounded_number_of_parts() -> None:
    texts = {(0, i): "noise\n" for i in range(9)}
    position, reads = _baseline(texts)
    assert position == (1, -1) and len(reads) == capture_cells._BANNER_PARTS


def test_crash_baseline_names_a_failed_read() -> None:
    observation, _ = _observed({(0, 0): _DISTRO_BOOT})

    async def failed(client: object, item: ToolResponse) -> str:
        del client, item
        observation.fail("unavailable_content")

    observation.text = failed
    with pytest.raises(SpinePhaseError, match="unavailable_content") as raised:
        asyncio.run(current_boot_baseline(observation, cast(Any, None), _MANIFEST["release"]))
    assert "for the crash baseline failed" in "\n".join(raised.value.__notes__)
    assert max(observation.baseline) == (0, 0), "a failed read must not move the baseline"


def _poll_after_crash(
    sealed: dict[tuple[int, int], str], new: dict[tuple[int, int], str]
) -> tuple[str, str]:
    """Set the crash baseline over ``sealed``, then poll a listing that adds ``new``."""
    observation, _ = _observed({**sealed, **new})
    listing = {p: _part(p) for p in (*sealed, *new)}
    observation.baseline = {p: _part(p) for p in sealed}

    async def parts(client: object, system_id: str) -> dict[tuple[int, int], ToolResponse]:
        del client, system_id
        return listing

    observation.parts = parts
    initial = {item.object_id for item in observation.baseline.values()}

    async def poll() -> tuple[str, str]:
        await current_boot_baseline(observation, cast(Any, None), _MANIFEST["release"])
        return await poll_for_new_console_part(
            cast(Any, None),
            _SYS,
            initial,
            PANIC,
            deadline_s=60,
            interval_s=0,
            predicate=lambda text: "elfcorehdr" in text,
            observation=observation,
        )

    return asyncio.run(poll())


_PREVIOUS_BOOT = {(0, 0): _DISTRO_BOOT, (0, 1): "login\n"}
_CRASH = _FIXTURE_BOOT + "panic\nKernel command line: elfcorehdr=0x1\n"


def test_crash_poll_accepts_part_zero_of_the_running_boot() -> None:
    part, stream = _poll_after_crash(_PREVIOUS_BOOT, {(1, 0): _CRASH})
    assert part == "part-1-0" and stream == _CRASH


@pytest.mark.parametrize(
    ("new", "reason"),
    [
        ({(2, 0): _CRASH}, "generation_change"),
        ({(1, 0): "boot\n", (2, 0): _CRASH}, "generation_change"),
        ({(1, 1): _CRASH}, "part_gap"),
    ],
)
def test_crash_poll_still_refuses_a_later_boot_and_a_gap(
    new: dict[tuple[int, int], str], reason: str
) -> None:
    with pytest.raises(SpinePhaseError, match=reason):
        _poll_after_crash(_PREVIOUS_BOOT, new)


def test_crash_poll_refuses_a_new_generation_after_a_sealed_fixture_boot() -> None:
    sealed = {(0, 0): _DISTRO_BOOT, (1, 0): _FIXTURE_BOOT}
    with pytest.raises(SpinePhaseError, match="generation_change"):
        _poll_after_crash(sealed, {(2, 0): _CRASH})


@pytest.mark.parametrize(
    ("registration", "loaded", "expected"),
    [
        ("error", "0", None),
        ("1", "error", None),
        (None, "0", "registered=absent\nloaded=0\n"),
        ("1", "1", "registered=1\nloaded=1\n"),
    ],
)
def test_fadump_probe_distinguishes_absence_from_failed_reads(
    tmp_path: Path, registration: str | None, loaded: str, expected: str | None
) -> None:
    # Use directories where cat must fail, including under root.
    (tmp_path / "fadump").mkdir()
    for name, value in [("fadump/registered", registration), ("kexec_crash_loaded", loaded)]:
        if value == "error":
            (tmp_path / name).mkdir()
        elif value is not None:
            (tmp_path / name).write_text(value + "\n")
    command = capture_cells.FADUMP_PROBE.replace("/sys/kernel/", "./")
    result = subprocess.run(["sh", "-c", command], cwd=tmp_path, capture_output=True, text=True)
    if expected is None:
        assert result.returncode != 0
    else:
        assert result.returncode == 0 and result.stdout == expected


def test_fadump_armed_reads_the_registration() -> None:
    assert fadump_armed({"registered": "1"})
    assert not fadump_armed({"registered": "0"})


def test_fadump_armed_blocks_a_kernel_without_fadump() -> None:
    # No /sys/kernel/fadump/registered: CONFIG_FA_DUMP is unset or the firmware has no fadump.
    with pytest.raises(ScenarioStop) as stop:
        fadump_armed({"registered": "absent"})
    assert stop.value.outcome is Outcome.BLOCKED


def _arming_session(monkeypatch: pytest.MonkeyPatch, answers: list[dict[str, str]]) -> list[str]:
    """Stub the guest shell with ``answers`` in order; returns the probes it receives."""
    probes: list[str] = []

    async def shell(_self: Session, command: str) -> dict[str, str]:
        probes.append(command)
        return answers[len(probes) - 1]

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(Session, "shell", shell)
    monkeypatch.setattr(capture_cells.asyncio, "sleep", no_sleep)
    return probes


def _bare_session() -> Session:
    return Session(
        cast(CellRun, None),
        cast(Guest, None),
        cast(HttpCaller, None),
        Grants("s", ("p",)),
        _MANIFEST,
        "run-1",
        Endpoint("h", 22),
    )


def test_fadump_arming_waits_for_the_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    # A loaded kexec crash kernel is the kdump signal: it must not arm the fadump cell.
    waiting = {"registered": "0", "loaded": "1"}
    probes = _arming_session(monkeypatch, [waiting, {"registered": "1", "loaded": "0"}])
    answer = asyncio.run(_bare_session().armed(capture_cells.FADUMP_PROBE, fadump_armed))
    assert probes == [capture_cells.FADUMP_PROBE] * 2
    assert answer == {"registered": "1", "loaded": "0"}


def test_fadump_arming_blocks_a_kernel_without_fadump(monkeypatch: pytest.MonkeyPatch) -> None:
    probes = _arming_session(monkeypatch, [{"registered": "absent", "loaded": "1"}])
    with pytest.raises(ScenarioStop) as stop:
        asyncio.run(_bare_session().armed(capture_cells.FADUMP_PROBE, fadump_armed))
    assert stop.value.outcome is Outcome.BLOCKED and len(probes) == 1


def test_kdump_arming_keeps_its_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    probes = _arming_session(monkeypatch, [{"loaded": "1", "kdump": "active"}])
    asyncio.run(_bare_session().armed())
    assert len(probes) == 1 and "kexec_crash_loaded" in probes[0] and "fadump" not in probes[0]


def test_kdump_service_failure_blocks_instead_of_waiting() -> None:
    # A guest kernel missing a kdump prerequisite fails kdump.service; waiting cannot help.
    with pytest.raises(ScenarioStop) as stop:
        kdump_armed({"loaded": "0", "kdump": "failed"})
    assert stop.value.outcome is Outcome.BLOCKED


@pytest.mark.parametrize("failure_stage", [None, "crash", "read"])
@pytest.mark.parametrize("writer_fails", [False, True])
def test_force_crash_preserves_evidence_and_original_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str | None,
    writer_fails: bool,
) -> None:
    from unittest.mock import AsyncMock

    import tests.integration.live_stack.capture_cells as capture
    from tests.integration.live_stack.evidence import EvidenceWriter
    from tests.integration.live_stack.spine import SpinePhaseError

    events: list[str] = []
    original = SpinePhaseError("crash-proof", "original failure")
    part = ToolResponse.success(
        "old", "ready", refs={"object": "local/systems/system-1/console-part-1-000008"}
    )
    new = ToolResponse.success(
        "new",
        "ready",
        refs={"object": f"local/systems/system-1/console-part-1-000009-{UUID(int=1)}"},
    )
    text = PANIC + "\nCPU: 0 PID: 1 6.18.54-kdive #1\n"
    responses: list[object] = [
        ToolResponse.collection("system-1", "ready", [part]),
        _sealed_boot(part, _MANIFEST["release"]),
    ]
    if failure_stage != "crash":
        responses += [ToolResponse.collection("system-1", "ready", [new])]
        responses += [
            original
            if failure_stage == "read"
            else ToolResponse.success(
                "new",
                "ready",
                data={
                    "content": text,
                    "content_truncated": False,
                    "size_bytes": len(text.encode()),
                },
                refs={
                    "object": new.refs["object"],
                    "download_uri": "https://example.invalid/private",
                },
            )
        ]
    writer = EvidenceWriter(tmp_path)
    real_artifact = writer.artifact

    def artifact(payload: object) -> str:
        events.append("persist")
        if writer_fails:
            raise OSError("private path omitted from note")
        return real_artifact(payload)

    monkeypatch.setattr(writer, "artifact", artifact)
    run = SimpleNamespace(
        writer=writer,
        artifacts=[],
        cell=SimpleNamespace(id="force-crash", guest_arch="x86_64", provider="local-libvirt"),
    )
    session = SimpleNamespace(
        armed=AsyncMock(),
        crash=AsyncMock(side_effect=original if failure_stage == "crash" else None),
        guest=SimpleNamespace(
            op=SimpleNamespace(call_tool=AsyncMock(side_effect=responses)),
            system_id="system-1",
            key="do-not-copy-private-key",
        ),
        run=run,
        manifest=_MANIFEST,
    )

    async def invoke() -> dict[str, object]:
        try:
            return await capture.force_crash_body(cast(Session, session))
        finally:
            events.append("cleanup")

    if failure_stage is not None:
        with pytest.raises(SpinePhaseError) as failure:
            asyncio.run(invoke())
        assert failure.value is original
        if writer_fails:
            assert original.__notes__ == ["console diagnostic persistence failed: OSError"]
    elif writer_fails:
        with pytest.raises(OSError):
            asyncio.run(invoke())
    else:
        assert asyncio.run(invoke())["crash_evidence"] == "console_panic"
    assert events == ["persist", "cleanup"]
    if not writer_fails:
        payload = json.loads((tmp_path / "artifacts" / run.artifacts[0]).read_text())
        assert payload["complete"] is (failure_stage is None)
        assert payload["console_observation"][0]["tool"] == "artifacts.list"
        if failure_stage is None:
            content = payload["console_observation"][-1]
            assert content["data"]["content"] == text
            assert content["content_sha256"] == hashlib.sha256(text.encode()).hexdigest()
        assert "do-not-copy-private-key" not in json.dumps(payload)
        assert "download_uri" not in json.dumps(payload)


_SYS = str(UUID(int=7))


def _dump_session(
    monkeypatch: pytest.MonkeyPatch, *, remote: bool, present: bool, fails: bool = False
) -> Session:
    async def nothing(*_a: object, **_k: object) -> None:
        return None

    async def capture(*_a: object, **_k: object) -> list[str]:
        if fails:
            raise AssertionError("capture job failed")
        return ["artifact-1"]

    async def core(*_a: object) -> tuple[str, bytes]:
        return "0" * 64, b""

    monkeypatch.setattr(Session, "crash", nothing)
    monkeypatch.setattr(Session, "armed", nothing)
    monkeypatch.setattr(Session, "capture", capture)
    monkeypatch.setattr(capture_cells, "raw_core", core)
    monkeypatch.setattr(capture_cells, "require_core", lambda *_a: None)
    lane = SimpleNamespace(
        pool_volume=(lambda name: f"/srv/pool/{name}") if remote else None,
        absent=lambda _path: not present,
    )
    guest = SimpleNamespace(system_id=_SYS, lane=lane, owned=[], op=None)
    cell = SimpleNamespace(scenario_id="tool/remote-libvirt/vmcore.fetch/host_dump/functional")
    run = cast(CellRun, SimpleNamespace(cell=cell))
    caller = cast(HttpCaller, None)
    return Session(
        run, cast(Guest, guest), caller, Grants("s", ("p",)), _MANIFEST, "run-1", Endpoint("h", 22)
    )


def test_remote_host_dump_capture_owns_and_checks_its_dump_volume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = _dump_session(monkeypatch, remote=True, present=False)
    observed = asyncio.run(vmcore_body(s))
    path = f"/srv/pool/kdive-host-dump-{_SYS}.kdump"
    assert s.guest.owned == [path] and observed["dump_volume"] == "absent"
    leaked = _dump_session(monkeypatch, remote=True, present=True)
    with pytest.raises(AssertionError, match="outlived"):
        asyncio.run(vmcore_body(leaked))
    assert leaked.guest.owned == [path], "a leaked volume must stay owned for the cleanup"
    failed = _dump_session(monkeypatch, remote=True, present=True, fails=True)
    with pytest.raises(AssertionError, match="capture job failed"):
        asyncio.run(vmcore_body(failed))
    assert failed.guest.owned == [path], "a failed capture's volume must stay owned"


def test_local_host_dump_capture_owns_no_dump_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _dump_session(monkeypatch, remote=False, present=True)
    observed = asyncio.run(vmcore_body(s))
    assert s.guest.owned == [] and "dump_volume" not in observed


def _target_run(provider: str) -> CellRun:
    cell = SimpleNamespace(provider=provider)
    return cast(CellRun, SimpleNamespace(cell=cell, writer=None, observed={}, artifacts=[]))


def test_capture_target_is_prepared_per_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    prepared: list[str] = []

    async def prepare(run: CellRun, *_a: object) -> CaptureTarget:
        prepared.append(run.cell.provider)
        return CaptureTarget("p", "s", "r", "x", {"host_os": run.cell.provider}, ())

    monkeypatch.setattr(capture_cells, "_TARGETS", {})
    monkeypatch.setattr(capture_cells, "_prepare_target", prepare)
    for provider in ("local-libvirt", "remote-libvirt", "remote-libvirt"):
        run = _target_run(provider)
        asyncio.run(
            capture_cells.capture_target(
                run, "http://s", cast(Any, None), "db", lambda: (Path(), {})
            )
        )
        assert run.observed == {"host_os": provider}
    assert prepared == ["local-libvirt", "remote-libvirt"]


def test_failed_remote_target_replays_its_host_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    async def prepare(
        _run: CellRun, _url: str, _issuer: object, _db: str, _fx: object, scratch: CellRun
    ) -> CaptureTarget:
        scratch.observed |= {"host_os": "rocky:10.2", "host_arch": "x86_64"}
        raise AssertionError("boot failed")

    monkeypatch.setattr(capture_cells, "_TARGETS", {})
    monkeypatch.setattr(capture_cells, "_prepare_target", prepare)
    for _ in range(2):
        run = _target_run("remote-libvirt")
        with pytest.raises(AssertionError, match="could not be prepared"):
            asyncio.run(
                capture_cells.capture_target(
                    run, "http://s", cast(Any, None), "db", lambda: (Path(), {})
                )
            )
        assert (run.observed["host_os"], run.observed["host_arch"]) == ("rocky:10.2", "x86_64")


def test_snapshot_of_reads_the_targets_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []

    async def rows(*_a: object) -> list[object]:
        return []

    def defined(_system_id: str, connect: object) -> bool:
        opened.append(cast(Any, connect)())
        return True

    monkeypatch.setattr(capture_cells, "project_state", rows)
    monkeypatch.setattr(capture_cells, "named_jobs", rows)
    monkeypatch.setattr(capture_cells, "domain_defined", defined)
    target = CaptureTarget("p", "s", "r", "x", {}, (), connect=cast(Any, lambda: "provider"))
    state = cast(dict[str, object], asyncio.run(snapshot_of("db", target)()))
    assert opened == ["provider"] and state["domain_defined"] is True


def test_target_session_tolerates_missing_debuginfo(monkeypatch: pytest.MonkeyPatch) -> None:
    # The rejection target needs only a session id, even when the image lacks symbols.
    async def attach(*_a: object, **_k: object) -> ToolResponse:
        return ToolResponse.success("ses-1", "live", data={"missing_debuginfo": True})

    monkeypatch.setattr(capture_cells, "scalar", attach)
    guest = cast(Guest, SimpleNamespace(op=None))
    s = Session(
        cast(CellRun, None),
        guest,
        cast(HttpCaller, None),
        Grants("s", ("p",)),
        _MANIFEST,
        "r",
        Endpoint("h", 22),
    )
    with pytest.raises(AssertionError, match="without debuginfo"):
        asyncio.run(s.drgn_session())
    assert asyncio.run(s.drgn_session(require_debuginfo=False)) == "ses-1"


def test_refused_method_records_the_handler_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    async def booted(*_a: object) -> tuple[str, Endpoint]:
        return "run-1", Endpoint("h", 22)

    async def nothing(*_a: object, **_k: object) -> None:
        return None

    async def jobs(*_a: object) -> list[object]:
        return [1, "digest"]

    monkeypatch.setattr(capture_cells, "boot", booted)
    monkeypatch.setattr(Session, "crash", nothing)
    monkeypatch.setattr(capture_cells, "named_jobs", jobs)
    monkeypatch.setattr(capture_cells, "await_system_state", nothing)
    refusal = ToolResponse.failure(
        "run-1",
        ErrorCategory.CONFIGURATION_ERROR,
        data={"method": "console", "reason": REFUSED_REASON},
    )
    cell = next(
        c
        for c in _remote_cells()
        if c.operation == "vmcore.fetch" and variant_of(c) == "console" and c.kind != "rejection"
    )
    run = cast(CellRun, SimpleNamespace(cell=cell))
    guest = cast(Guest, SimpleNamespace(project="p", system_id=_SYS, op=None))
    observed = asyncio.run(
        capture_cells.refused_method(
            run, cast(HttpCaller, _Caller(refusal)), Path(), _MANIFEST, "db", guest
        )
    )
    assert observed["reason"] == REFUSED_REASON and observed["jobs_unchanged"] is True


# --- architecture facts of the fadump capture, the machine and the advertisement ------------


_FADUMP_KEY = f"local/runs/run-1/vmcore-fadump-{UUID(int=8)}-redacted"
_FADUMP_URL = f"https://store.invalid/bucket/{_FADUMP_KEY}?expires=1"


def _fadump_session(
    monkeypatch: pytest.MonkeyPatch,
    methods: list[str],
    *,
    artifacts: tuple[str, ...] = (_FADUMP_KEY, _FADUMP_URL),
) -> tuple[Session, list]:
    events: list[object] = []

    async def crash(_self: Session, **_k: object) -> None:
        events.append("crash")

    async def armed(_self: Session, *probe: object) -> dict[str, str]:
        events.append(("armed", *probe))
        return {"registered": "1", "loaded": "1"}

    async def capture(_self: Session, method: str, **_k: object) -> list[str]:
        events.append(("capture", method))
        return ["artifact-1", *artifacts]

    async def core(*_a: object) -> tuple[str, bytes]:
        events.append("core")
        return "0" * 64, _INFO

    monkeypatch.setattr(Session, "crash", crash)
    monkeypatch.setattr(Session, "armed", armed)
    monkeypatch.setattr(Session, "capture", capture)
    monkeypatch.setattr(capture_cells, "raw_core", core)
    data = cast(dict[str, Any], {"supported_capture_methods": methods})
    answer = ToolResponse.success("sys", "ready", data=data)
    lane = SimpleNamespace(pool_volume=None)
    guest = SimpleNamespace(system_id=_SYS, lane=lane, owned=[], op=None, project="p")
    run = cast(CellRun, SimpleNamespace(cell=_vmcore_cell("ppc64le", "fadump")))
    session = Session(
        run,
        cast(Guest, guest),
        cast(HttpCaller, _Caller(answer)),
        Grants("s", ("p",)),
        _MANIFEST,
        "run-1",
        Endpoint("h", 22),
    )
    return session, events


def test_fadump_body_proves_a_registered_fadump_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    s, events = _fadump_session(monkeypatch, ["kdump", "host_dump", "fadump"])
    observed = asyncio.run(vmcore_body(s))
    assert events == [
        ("armed", capture_cells.FADUMP_PROBE, fadump_armed),
        "crash",
        ("capture", "fadump"),
        "core",
    ]
    assert observed["method"] == "fadump" and observed["armed"] == "fadump_registered"
    assert observed["advertised"] == ["fadump", "host_dump", "kdump"]
    assert observed["kexec_crash_loaded"] == "1", "the guest's value is recorded as read"


@pytest.mark.parametrize(
    "artifacts",
    [
        (),
        (_FADUMP_URL,),
        (_FADUMP_KEY.replace("fadump", "kdump"),),
        (_FADUMP_KEY.replace("run-1", "run-2"),),
        (_FADUMP_KEY, _FADUMP_URL.replace("fadump", "kdump")),
    ],
)
def test_fadump_body_requires_matching_core_refs(
    monkeypatch: pytest.MonkeyPatch, artifacts: tuple[str, ...]
) -> None:
    methods = ["kdump", "host_dump", "fadump"]
    s, events = _fadump_session(monkeypatch, methods, artifacts=artifacts)
    with pytest.raises(AssertionError, match="fadump"):
        asyncio.run(vmcore_body(s))
    assert "core" not in events


@pytest.mark.parametrize("methods", [["kdump", "host_dump"], ["fadump"]])
def test_fadump_body_needs_the_system_to_advertise_each_ppc64le_method(
    monkeypatch: pytest.MonkeyPatch, methods: list[str]
) -> None:
    s, events = _fadump_session(monkeypatch, methods)
    with pytest.raises(AssertionError, match="advertises only"):
        asyncio.run(vmcore_body(s))
    assert events == [], "the System was crashed without an advertised fadump"


@pytest.mark.parametrize("arch", ["x86_64", "ppc64le"])
def test_from_vmcore_body_names_the_cell_machine(
    monkeypatch: pytest.MonkeyPatch, arch: str
) -> None:
    async def captured(_s: Session) -> tuple[dict[str, str], str]:
        return {"nodename": "guest"}, "kcov0"

    monkeypatch.setattr(capture_cells, "_captured", captured)
    report: dict[str, Any] = {
        "sysinfo": {"release": _MANIFEST["release"], "machine": "ppc64le", "nodename": "guest"},
        "modules": {"modules": [{"name": "loop"}]},
    }
    cell = SimpleNamespace(operation="introspect.from_vmcore", guest_arch=arch)
    session = Session(
        cast(CellRun, SimpleNamespace(cell=cell)),
        cast(Guest, None),
        cast(HttpCaller, _Caller(ToolResponse.success("r", "ok", data={"report": report}))),
        Grants("s", ("p",)),
        _MANIFEST,
        "run-1",
        Endpoint("h", 22),
    )
    if arch == "ppc64le":
        assert asyncio.run(capture_cells.from_vmcore_body(session))["module"] == "loop"
    else:
        with pytest.raises(AssertionError, match="offline machine"):
            asyncio.run(capture_cells.from_vmcore_body(session))


def test_unsupported_refuses_ppc64le() -> None:
    # The contract binds the advertisement and capability cells to x86_64 only.
    cell = _vmcore_cell("ppc64le", "fadump")
    run = cast(CellRun, SimpleNamespace(cell=cell))
    with pytest.raises(AssertionError, match="x86_64"):
        asyncio.run(
            capture_cells.unsupported(
                run, cast(HttpCaller, None), Path(), _MANIFEST, cast(Guest, None)
            )
        )
    with pytest.raises(AssertionError, match="x86_64"):
        asyncio.run(
            capture_cells.capability(run, cast(HttpCaller, None), "http://s", cast(Any, None), "db")
        )
    power = _cells("ppc64le") + _remote_cells("ppc64le")
    assert not [c for c in power if c.id.endswith("/capability")]
    assert not [
        c for c in power if c.kind == "unsupported" and c.unsupported_reason != HANDLER_REFUSAL
    ]
