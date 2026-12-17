"""Foreign-architecture TCG upload-and-boot cells (#3845).

A ``tcg-upload-boot/<host>/<guest>`` cell runs on a host of the ``host`` architecture. It
provisions the guest architecture's Fedora catalog image, which libvirt runs under TCG, uploads
the guest architecture's pinned ``longterm`` fixture kernel, installs and boots it through the
deep-lifecycle checks, then proves the TCG accelerator, the running kernel identity and owned
cleanup. The fixture builder refuses a foreign build, so the fixture is built on a native host of
the guest architecture as ``$KDIVE_FIXTURE_ROOT/longterm-<guest>`` and copied, with its source
tree, to the same absolute paths on the test host.
``python -m tests.integration.live_stack.tcg_upload_boot bindings --candidate SHA --out FILE``
writes the expected ``Context`` of this host's cell. The live node is
``tests/integration/test_tcg_upload_boot_live.py``; ``docs/operating/runbooks/live-testing.md``
covers the run.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import platform
import subprocess  # noqa: S404 - fixed strip argv  # nosec B404
import xml.etree.ElementTree as ET  # noqa: S405 - the worker's own domain XML  # nosec B405
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from kdive.images.rootfs.catalog import RootfsCatalogEntry, load_rootfs_catalog
from kdive.mcp.dev_harness import LiveStackClient, OidcIssuer
from scripts.coverage_campaign.contract import Cell, build_contract
from scripts.coverage_campaign.evidence import Context, InputBindings, Outcome
from scripts.kernel_fixtures import verify
from tests.integration.live_stack.conftest import require_guest_arch
from tests.integration.live_stack.deep_lifecycle import (
    FIXTURE_ROOT_ENV,
    REPRESENTATIVES,
    Fixture,
    bound_kernel,
    deep_body,
    file_sha256,
)
from tests.integration.live_stack.evidence import os_identity
from tests.integration.live_stack.image_smoke import staged_image
from tests.integration.live_stack.resource_limits import domain_kernel
from tests.integration.live_stack.scenario import (
    CellRun,
    ScenarioStop,
    accelerator,
    domain_xml,
    on_catalog_system,
)
from tests.integration.live_stack.spine import await_system_state, ok, scalar
from tests.mcp.json_data import data_str

OPERATION = "tcg-upload-boot"
BASELINE = "longterm"
PROJECT = "tcg-upload-boot"
# One window for provision and the install and boot drains of an emulated guest; the KVM default
# (spine.DRAIN_DEADLINE_S, 600 s) is too short (an emulated provision measured 2157 s, #2383).
TCG_PHASE_DEADLINE_S = 3600.0
# A loadable module of every fixture build (deep_lifecycle.MODULE); the strip probe reads it.
_PROBE_MODULE = "drivers/block/loop.ko"
_BUNDLE_ENV = "KDIVE_PPC64LE_BUNDLE"


def cells(host_arch: str) -> list[Cell]:
    """The ``tcg-upload-boot`` cells that run on a ``host_arch`` host: one, or none."""
    return [
        cell
        for cell in build_contract().cells
        if cell.operation == OPERATION and cell.host_arch == host_arch
    ]


def guest_image(cell: Cell) -> str:
    """The guest's Fedora image: TCG renders no ``<cpu>``, and Rocky 10 x86_64 needs x86-64-v3."""
    return REPRESENTATIVES[("fedora", str(cell.guest_arch))]


def foreign_fixture(root: Path, name: str, arch: str) -> tuple[Path, dict[str, Any]]:
    """The verified ``arch`` fixture tree ``root/<name>-<arch>``; ``ValueError`` when invalid.

    ``verify`` also runs ``git`` and ``readelf``; a copied tree they reject is invalid too.
    """
    tree = root / f"{name}-{arch}"
    try:
        return tree, verify(tree, baseline=name, arch=arch)
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"{exc.cmd[0]} exited {exc.returncode} checking {tree.name}") from None


def host_prerequisites(arch: str, tree: Path) -> None:
    """Stop ``blocked`` unless this host can upload and boot the ``arch`` fixture at ``tree``."""
    if arch == "ppc64le" and os.environ.get(_BUNDLE_ENV):
        raise ScenarioStop(
            Outcome.BLOCKED,
            f"{_BUNDLE_ENV} replaces the fixture upload with a prebuilt bundle; unset it",
        )
    try:
        require_guest_arch(arch)
    except pytest.skip.Exception as exc:
        raise ScenarioStop(Outcome.BLOCKED, str(exc)) from None
    module = tree / _PROBE_MODULE
    try:
        probe = subprocess.run(  # noqa: S603,S607 - fixed argv  # nosec B603 B607
            ["strip", "--strip-debug", "-o", os.devnull, str(module)],
            capture_output=True,
            timeout=60.0,
            check=False,
        )
        status = f"exit {probe.returncode}" if probe.returncode else ""
    except (OSError, subprocess.TimeoutExpired) as exc:
        status = type(exc).__name__
    if status:
        raise ScenarioStop(
            Outcome.BLOCKED,
            f"host strip cannot read the {arch} module {_PROBE_MODULE} ({status}); "
            "install a multi-target binutils such as binutils-multiarch",
        )


async def provision_tcg(op: LiveStackClient, allocation_id: str, profile: dict[str, object]) -> str:
    """Provision ``profile`` and wait for ``ready`` within the emulated phase window."""
    env = ok(
        await scalar(op, "systems.provision", allocation_id=allocation_id, profile=profile),
        "provision",
    )
    system_id = data_str(env, "system_id")
    await await_system_state(op, "provision", system_id, "ready", deadline_s=TCG_PHASE_DEADLINE_S)
    return system_id


async def tcg_body(
    run: CellRun,
    op: LiveStackClient,
    system_id: str,
    owned: list[str],
    *,
    entry: RootfsCatalogEntry,
    tree: Path,
    manifest: dict[str, Any],
    tmp: Path,
) -> None:
    """Run the deep-lifecycle checks, then prove ``effect`` and ``terminal``.

    The deep checks write their own artifacts (``upload``, ``install``, ``reconnect``,
    ``boot-identity``, ``modules``); they back this cell's assertions as supporting artifacts.
    """
    deep = CellRun(run.cell, run.writer, observed=run.observed)
    await deep_body(
        deep,
        op,
        system_id,
        owned,
        project=PROJECT,
        entry=entry,
        tree=tree,
        manifest=manifest,
        tmp=tmp,
        installed_kernel=domain_kernel,
        drain_deadline_s=TCG_PHASE_DEADLINE_S,
    )
    run.artifacts.extend(deep.assertions.values())
    run.prove(
        "effect",
        {
            "upload": deep.assertions["upload"],
            "install": deep.assertions["install"],
            "kernel_sha256": run.observed["kernel_sha256"],
        },
    )
    xml = await asyncio.to_thread(domain_xml, system_id)
    domain_type = ET.fromstring(xml).get("type", "")  # noqa: S314  # nosec B314
    accel = accelerator(domain_type, entry.arch)
    assert accel == "tcg", f"the booted domain type {domain_type!r} is not TCG"
    run.observed["accelerator"] = accel
    run.prove(
        "terminal",
        {
            "accelerator": accel,
            "domain_type": domain_type,
            "release": manifest["release"],
            "build_id": run.observed["kernel_build_id"],
            **{name: deep.assertions[name] for name in ("reconnect", "boot-identity", "modules")},
        },
    )


async def scenario(
    run: CellRun, base_url: str, issuer: OidcIssuer, db_url: str, *, tmp: Path
) -> None:
    """Check the host prerequisites, then run :func:`tcg_body` on the guest's catalog System."""
    arch = str(run.cell.guest_arch)
    root = os.environ.get(FIXTURE_ROOT_ENV)
    if not root:
        raise ScenarioStop(
            Outcome.BLOCKED,
            f"{FIXTURE_ROOT_ENV} unset; copy the {arch} {BASELINE} fixture to "
            f"${FIXTURE_ROOT_ENV}/{BASELINE}-{arch}",
        )
    try:
        tree, manifest = foreign_fixture(Path(root), BASELINE, arch)
    except ValueError as exc:
        raise ScenarioStop(Outcome.BLOCKED, f"{BASELINE}-{arch} fixture: {exc}") from None
    host_prerequisites(arch, tree)
    image = guest_image(run.cell)
    entry = load_rootfs_catalog()[image]

    async def body(op: LiveStackClient, system_id: str, owned: list[str]) -> None:
        await tcg_body(
            run, op, system_id, owned, entry=entry, tree=tree, manifest=manifest, tmp=tmp
        )

    await on_catalog_system(
        run,
        base_url,
        issuer,
        db_url,
        project=PROJECT,
        image=image,
        body=body,
        provision=provision_tcg,
    )


def bindings(
    candidate: str,
    *,
    root: Path | None,
    host_os: str,
    host_arch: str,
    matrix: str,
    staged: Callable[[str], Path | None] = staged_image,
    fixture: Fixture = foreign_fixture,
) -> InputBindings:
    """The expected ``Context`` of this host's cell; null where unstaged or unbuilt."""
    catalog = load_rootfs_catalog()
    bound = {}
    for cell in cells(host_arch):
        name = guest_image(cell)
        entry = catalog[name]
        image = staged(name)
        bound[cell.id] = Context.model_validate(
            {
                "host_os": host_os,
                "host_arch": host_arch,
                "guest_os": f"{entry.distro}:{entry.version}",
                "guest_arch": entry.arch,
                "accelerator": cell.accelerator,
                "image_sha256": file_sha256(image) if image is not None else None,
                **bound_kernel(root, BASELINE, entry.arch, fixture),
            }
        )
    return InputBindings(version=1, candidate_sha=candidate, matrix_sha256=matrix, cells=bound)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write tcg-upload-boot input bindings.")
    commands = parser.add_subparsers(dest="command", required=True)
    write = commands.add_parser("bindings")
    write.add_argument("--candidate", required=True)
    write.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    root = os.environ.get(FIXTURE_ROOT_ENV)
    inputs = bindings(
        args.candidate,
        root=Path(root) if root else None,
        host_os=os_identity(Path("/etc/os-release").read_text(encoding="utf-8")),
        host_arch=platform.machine(),
        matrix=build_contract().matrix_sha256,
    )
    args.out.write_text(inputs.model_dump_json(indent=1) + "\n", encoding="utf-8")
    bound = sum(c.kernel_build_id is not None for c in inputs.cells.values())
    print(f"wrote {len(inputs.cells)} binding(s); {bound} with a verified kernel fixture")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
