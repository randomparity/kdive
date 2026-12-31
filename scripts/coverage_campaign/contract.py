"""Independent, reviewed coverage obligations; inventory is never execution evidence."""

from __future__ import annotations

import ast
import hashlib
import json
import tomllib
from dataclasses import asdict, dataclass, fields, is_dataclass, replace
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from kdive.cli.commands._generated_verbs import GENERATED_VERBS
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.platform.arch_traits import SUPPORTED_ARCHES, arch_traits
from kdive.images.rootfs.catalog import RootfsCatalogEntry, load_rootfs_catalog
from kdive.mcp.tools.lifecycle.vmcore.handlers import VMCORE_METHODS
from kdive.providers.assembly.composition import ProviderComposition
from kdive.providers.core.runtime import ProviderSupport
from kdive.providers.shared.debug_common.gdbmi.policy.capabilities import (
    DebugCapability,
    supports,
)
from kdive.security.secrets.secret_registry import SecretRegistry
from scripts.coverage_campaign.evidence import NodeID
from scripts.coverage_campaign.gridgen import CensusRow, generate_rows

_ROOT = Path(__file__).resolve().parents[2]
_MAPPING = Path(__file__).with_name("obligations.toml")
_KERNEL_INPUTS = (
    "image_sha256",
    "kernel_sha256",
    "kernel_source_sha",
    "kernel_config_sha256",
    "compiler_id",
    "kernel_build_id",
)
# The local x86_64 control cells of #2815's group that #3115 proves; #2815 keeps power and the
# snapshot tools (campaign scope, 2026-10-07).
_LOCAL_CONTROL_TOOLS = frozenset(
    {"control.capture_traffic", "control.diagnostic_sysrq", "control.watch_for_crash"}
)
# List tools that answer a denied caller with an empty page instead of a failure (ADR-0756 and
# its 2026-10-14 amendment): their rejection cells prove denied visibility against a positive
# control.
FILTERED_LIST_BOUNDARIES = frozenset(
    {
        ("investigations.list", "authorization"),
        ("investigations.list", "project-isolation"),
        ("artifacts.list", "project-isolation"),
        *(
            (tool, boundary)
            for tool in (
                "runs.list",
                "systems.list",
                "jobs.list",
                "allocations.list",
                "debug.list_sessions",
            )
            for boundary in ("authorization", "project-isolation")
        ),
    }
)
# Reviewed admission refusals: the server answers these functional cells synchronously, so they
# observe the server host alone, with no guest, image or accelerator.
_ADMISSION_REFUSALS = {
    ("remote-libvirt", "images.publish"): (
        "ADR-0759: images.publish refuses remote-libvirt with not_implemented before enqueue"
    ),
}
# Reviewed provider refusals: the tool resolves a ready System and then refuses its binding, so
# these functional cells observe a guest of the provider lane (#3846).
_PROVIDER_REFUSALS = {
    ("remote-libvirt", "faultinject.inspect"): (
        "ADR-0825: faultinject.inspect refuses remote-libvirt with capability_unsupported"
    ),
    ("remote-libvirt", "faultinject.reset"): (
        "ADR-0826: faultinject.reset refuses remote-libvirt with capability_unsupported"
    ),
    ("remote-libvirt", "faultinject.set"): (
        "ADR-0826: faultinject.set refuses remote-libvirt with capability_unsupported"
    ),
}
# The gdbstub capability each tool's functional proof needs (ADR-0878). The list and clear proofs
# need an armed watchpoint, so they need it although only debug.set_watchpoint refuses. The module
# tools walk module memory, which lies outside the linear map.
DEBUG_NEEDS: dict[str, DebugCapability] = {
    "debug.advance": DebugCapability.SINGLE_STEP,
    "debug.clear_watchpoint": DebugCapability.HW_WATCHPOINT,
    "debug.list_watchpoints": DebugCapability.HW_WATCHPOINT,
    "debug.set_watchpoint": DebugCapability.HW_WATCHPOINT,
    "debug.list_modules": DebugCapability.NONLINEAR_MEMORY,
    "debug.load_module_symbols": DebugCapability.NONLINEAR_MEMORY,
}
# The product call that refuses a missing capability, and its not_implemented code (ADR-0712,
# ADR-0878). None: each tool that needs the capability refuses itself.
REFUSAL_CODES: dict[DebugCapability, tuple[str | None, str]] = {
    DebugCapability.NONLINEAR_MEMORY: (None, "module_memory_unsupported"),
    DebugCapability.SINGLE_STEP: ("debug.advance", "single_step_unsupported"),
    DebugCapability.HW_WATCHPOINT: ("debug.set_watchpoint", "watchpoint_unsupported"),
}
# Tools whose functional cell exists on local-libvirt alone: ADR-0816 gives no other provider the
# stranded observation, and a remote System never reaches the stranded shape (#3859).
_LOCAL_ONLY_FUNCTIONAL = frozenset({"ops.recover_stranded_activation"})
# vmcore.fetch admits only core-producing methods; it refuses any other advertised method itself,
# on every lane, with no capability_unsupported envelope (ADR-0722, 2026-10-20 amendment).
_CORE_METHODS = frozenset(method.value for method in VMCORE_METHODS)
HANDLER_REFUSAL = "vmcore.fetch handler: method does not produce a vmcore"
# #3099 owns the kdivectl translation cells of the core service tools (ADR-0795).
_CLI_OWNER = 3099
_REMOTE_OWNERS = {2813: 3113, 2814: 3114, 3062: 3080, 3119: 3120, 2815: 3116}


class OperationGroup(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    owner: int = Field(gt=0)
    execution: Literal["service", "provider"]
    kernel: bool = False
    authority: bool = False
    cli: bool = False
    guest_observing: list[str] = Field(default_factory=list)
    tools: dict[str, str]
    capabilities: dict[str, str] = Field(default_factory=dict)
    role_overrides: dict[str, list[Literal["server", "worker", "reconciler", "authority"]]] = Field(
        default_factory=dict
    )


class ContractMapping(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1]
    groups: list[OperationGroup]
    implementations: dict[str, str]


@dataclass(frozen=True)
class Inventory:
    tools: tuple[CensusRow, ...]
    images: dict[str, RootfsCatalogEntry]
    arches: frozenset[str]
    capabilities: dict[str, ProviderSupport]


@dataclass(frozen=True)
class Cell:
    id: str
    scenario_id: str
    owner: int
    operation: str
    observation: str
    assertions: tuple[str, ...]
    node_id: str | None = None
    configuration: str = "default"
    exposure: str = "direct"
    provider: str = "service"
    host_arch: str | None = None
    guest_arch: str | None = None
    accelerator: str = "none"
    image: str | None = None
    family: str | None = None
    kind: Literal["functional", "rejection", "unsupported"] = "functional"
    roles: tuple[str, ...] = ("server",)
    inputs: tuple[str, ...] = ()
    unsupported_reason: str | None = None
    # False for a cell that qualification does not ask for; the harness can still run it.
    required: bool = True


@dataclass(frozen=True)
class Contract:
    version: int
    matrix_sha256: str
    cells: tuple[Cell, ...]
    inventory: Inventory


def _canonical(value: object) -> object:
    if is_dataclass(value) and not isinstance(value, type):
        return _canonical(asdict(value))
    if isinstance(value, BaseModel):
        return _canonical(value.model_dump(mode="json"))
    if isinstance(value, dict):
        return {str(k): _canonical(v) for k, v in sorted(value.items())}
    if isinstance(value, (set, frozenset)):
        return sorted((_canonical(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True))
    if isinstance(value, (tuple, list)):
        return [_canonical(v) for v in value]
    return value


def digest(value: object) -> str:
    encoded = json.dumps(_canonical(value), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def load_mapping(path: Path = _MAPPING) -> ContractMapping:
    return ContractMapping.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))


def read_inventory() -> Inventory:
    registry = SecretRegistry()
    resolver = ProviderComposition(secret_registry=registry).build_provider_resolver(
        enable_local_libvirt=True,
        enable_remote_libvirt=True,
        enable_fault_inject=False,
        enable_byo_host=False,
    )
    return Inventory(
        tuple(generate_rows()),
        load_rootfs_catalog(),
        SUPPORTED_ARCHES,
        {
            "local-libvirt": resolver.resolve(ResourceKind.LOCAL_LIBVIRT).support,
            "remote-libvirt": resolver.resolve(ResourceKind.REMOTE_LIBVIRT).support,
        },
    )


def _validate_mapping(mapping: ContractMapping, inventory: Inventory) -> None:
    names = [name for group in mapping.groups for name in group.tools]
    if len(names) != len(set(names)):
        raise ValueError("duplicate tool mapping; assign each registered tool once")
    registered = {row.tool for row in inventory.tools}
    if registered - set(names):
        raise ValueError("unmapped registered tool; add an explicit observation and owner")
    if set(names) - registered:
        raise ValueError("unknown tool mapping; remove obsolete names")
    if not registered or len(registered) != len(inventory.tools):
        raise ValueError("empty or duplicate registry census")
    support_fields = {f.name for f in fields(ProviderSupport)}
    for group in mapping.groups:
        if not group.tools or any(not text.strip() for text in group.tools.values()):
            raise ValueError("tool mapping needs a concrete observable assertion")
        if (set(group.capabilities) | set(group.role_overrides)) - set(group.tools):
            raise ValueError("capability mapping names an unknown tool")
        if group.guest_observing and group.execution != "service":
            raise ValueError("guest_observing marks service tools only; provider cells have guests")
        if set(group.guest_observing) - set(group.tools):
            raise ValueError("guest_observing names an unknown tool")
        if any(name.split(".")[0] not in support_fields for name in group.capabilities.values()):
            raise ValueError("unknown provider capability owner")
        if group.cli and group.execution != "service":
            raise ValueError("cli exposure covers service tools only; remove cli from the group")
        if group.cli and set(group.tools) - {verb.tool for verb in GENERATED_VERBS}:
            raise ValueError("cli tool has no generated kdivectl verb; run just cli-verbs")
    if not inventory.arches or any(
        image.arch not in inventory.arches for image in inventory.images.values()
    ):
        raise ValueError("catalog architecture has no supported architecture owner")


def _capability_variants(
    group: OperationGroup, tool: str, support: ProviderSupport
) -> list[tuple[str, bool, str | None]]:
    capability = group.capabilities.get(tool)
    if capability is None:
        return [("default", True, None)]
    field, _, selected = capability.partition(".")
    value = getattr(support, field)
    if isinstance(value, bool):
        return [(field, value, f"ProviderSupport.{field}")]
    if selected:
        return [(selected, selected in value, f"ProviderSupport.{field}")]
    return [(str(v), True, f"ProviderSupport.{field}") for v in sorted(value)] or [
        (field, False, f"ProviderSupport.{field}")
    ]


def _tool_cells(row: CensusRow, group: OperationGroup, inventory: Inventory) -> list[Cell]:
    cells: list[Cell] = []
    observes_guest = row.tool in group.guest_observing
    lanes = (
        [("service", None)]
        if group.execution == "service"
        else [
            (provider, arch)
            for provider in sorted(inventory.capabilities)
            for arch in sorted(inventory.arches)
        ]
    )
    if observes_guest:
        # The functional scenario boots a lane System, so its cell is the lane host's, per
        # architecture. The rejection cells observe no guest and stay on the host-only lane.
        lanes += [("service", arch) for arch in sorted(inventory.arches)]
    for provider, arch in lanes:
        variants = (
            [("default", True, None)]
            if provider == "service"
            else _capability_variants(group, row.tool, inventory.capabilities[provider])
        )
        for variant, supported, source in variants:
            accelerator = "none" if arch is None else ("kvm" if arch == "x86_64" else "kvm-hv")
            if variant == "fadump" and arch is not None and not arch_traits(arch).fadump_capture:
                supported, source = False, "ArchTraits.fadump_capture; native ppc64le/KVM-HV only"
            refused = row.tool == "vmcore.fetch" and supported and variant not in _CORE_METHODS
            if refused:
                supported, source = False, HANDLER_REFUSAL
            # POWER owns its architecture lane before provider-specific ownership applies.
            base_owner = group.owner
            if (
                group.owner in (2813, 2814, 2815, 3062, 3098, 3112, 3119, 3552, 3687)
                and arch == "ppc64le"
            ):
                base_owner = 2818
            elif provider == "remote-libvirt":
                base_owner = _REMOTE_OWNERS.get(group.owner, group.owner)
            elif group.owner == 2815 and row.tool in _LOCAL_CONTROL_TOOLS:
                base_owner = 3115
            for configuration in row.configurations:
                for exposure in (
                    ("direct", "gateway", "cli") if group.cli else ("direct", "gateway")
                ):
                    scenario = f"tool/{row.tool}/{variant}"
                    identity = (
                        f"{scenario}/{configuration}/{exposure}/{provider}/{arch or 'service'}"
                    )
                    # Provider-qualified so a local-only node never marks a remote cell (#2810).
                    scenario_id = (
                        f"tool/{provider}/{row.tool}/{variant}"
                        if provider == "remote-libvirt"
                        else scenario
                    )
                    roles = ("server",) if arch is None else ("server", "worker", "reconciler")
                    roles = tuple(group.role_overrides.get(row.tool, roles))
                    if group.authority:
                        roles = (*roles, "authority")
                    owner = (
                        (2818 if arch == "ppc64le" else _CLI_OWNER)
                        if exposure == "cli"
                        else base_owner
                    )
                    cell = Cell(
                        identity + "/functional",
                        scenario_id + "/functional",
                        owner,
                        row.tool,
                        group.tools[row.tool],
                        ("effect", "cleanup"),
                        configuration=configuration,
                        exposure=exposure,
                        provider=provider,
                        host_arch=arch,
                        guest_arch=arch,
                        accelerator=accelerator,
                        roles=roles,
                        inputs=_KERNEL_INPUTS if group.kernel else (),
                        kind="functional" if supported else "unsupported",
                        unsupported_reason=None if supported else source,
                    )
                    if _carries_functional(cell, observes_guest=observes_guest):
                        cells.append(_refused(cell))
                    if provider == "service" and arch is not None:
                        continue
                    boundaries = ["authentication"]
                    if row.scopes:
                        boundaries.append("authorization")
                    if any(scope.startswith("project_") for scope in row.scopes):
                        boundaries.append("project-isolation")
                    if row.parameters.get("properties"):
                        boundaries.append("validation")
                    # A supported capability's functional cell is its proof; only an
                    # unsupported verdict has a refusal to prove (ADR-0722, 2026-10-13).
                    if group.capabilities.get(row.tool) and not supported and not refused:
                        boundaries.append("capability")
                    cells.extend(
                        replace(
                            cell,
                            id=identity + "/" + boundary,
                            scenario_id=scenario_id + "/" + boundary,
                            kind="rejection",
                            observation=(
                                f"Verify {boundary} denies visibility for {row.tool}: a known "
                                "item listed to a viewer, an empty page to the denied caller, "
                                "and unchanged protected state."
                                if (row.tool, boundary) in FILTERED_LIST_BOUNDARIES
                                else f"Verify {boundary} rejection for {row.tool} "
                                "and unchanged protected state."
                            ),
                            assertions=(boundary, "unchanged-state", "cleanup"),
                            roles=("server",),
                            inputs=(),
                            unsupported_reason=None,
                        )
                        for boundary in boundaries
                    )
    return cells


def _refused(cell: Cell) -> Cell:
    """``cell`` as its reviewed refusal, or unchanged when it has none."""
    key = (cell.provider, cell.operation)
    if key in _ADMISSION_REFUSALS:
        return _admission_refusal(cell, _ADMISSION_REFUSALS[key])
    if key in _PROVIDER_REFUSALS:
        return _provider_refusal(cell, _PROVIDER_REFUSALS[key])
    need = DEBUG_NEEDS.get(cell.operation)
    if (
        need is not None
        and cell.guest_arch is not None
        and not supports(cell.guest_arch, system_accel(cell.accelerator), need)
    ):
        return _debug_refusal(cell, need)
    return cell


def system_accel(accelerator: str) -> str:
    """The System ``accel`` of a cell accelerator: a native ``kvm-hv`` lane is ``kvm``."""
    return "kvm" if accelerator == "kvm-hv" else accelerator


def _debug_refusal(cell: Cell, need: DebugCapability) -> Cell:
    """``cell`` as the ADR-0712 refusal of a capability its gdbstub lacks (ADR-0878)."""
    tool, code = REFUSAL_CODES[need]
    tool = tool or cell.operation
    adr = "ADR-0878" if need is DebugCapability.NONLINEAR_MEMORY else "ADR-0712"
    return replace(
        cell,
        observation=(
            f"Verify {tool} refuses a {cell.guest_arch} {cell.accelerator} System with "
            f"not_implemented code {code}, leaves the session's state unchanged, and the "
            "session still works."
        ),
        kind="unsupported",
        unsupported_reason=(
            f"{adr}: the {cell.guest_arch} {cell.accelerator} gdbstub has no {need}; "
            f"{tool} refuses with not_implemented code {code}"
        ),
    )


def _carries_functional(cell: Cell, *, observes_guest: bool) -> bool:
    """Whether the contract requires ``cell``, the functional cell of its lane."""
    if observes_guest and cell.guest_arch is None:
        return False
    return cell.operation not in _LOCAL_ONLY_FUNCTIONAL or cell.provider == "local-libvirt"


def _provider_refusal(cell: Cell, rule: str) -> Cell:
    return replace(
        cell,
        observation=(
            f"Verify {cell.operation} refuses a ready {cell.provider} System with "
            "configuration_error reason capability_unsupported and leaves its project unchanged."
        ),
        inputs=(),
        kind="unsupported",
        unsupported_reason=rule,
    )


def _admission_refusal(cell: Cell, rule: str) -> Cell:
    return replace(
        cell,
        observation=(
            f"Verify {cell.operation} refuses {cell.provider} with not_implemented before enqueue "
            "and leaves its catalog rows, build jobs and platform state unchanged."
        ),
        roles=("server",),
        guest_arch=None,
        accelerator="none",
        inputs=(),
        kind="unsupported",
        unsupported_reason=rule,
    )


# (family, host architecture) pairs that the product does not support as a KDIVE host. The
# contract binds no host-install cell for a pair in this set (ADR-0877). The `libvirt_stack`
# role refuses the same hosts (#2405).
UNSUPPORTED_HOSTS: frozenset[tuple[str, str]] = frozenset({("enterprise", "ppc64le")})


def image_family(image: RootfsCatalogEntry) -> str:
    return (
        "fedora"
        if image.distro == "fedora"
        else ("enterprise" if image.family == "rhel" else image.family)
    )


def _native_cell(
    operation: str,
    owner: int,
    arch: str,
    provider: str,
    observation: str,
    *,
    image: str | None = None,
    family: str | None = None,
) -> Cell:
    identity = f"{operation}/{provider}/{arch}"
    return Cell(
        id=identity,
        scenario_id=operation,
        owner=owner,
        operation=operation,
        observation=observation,
        assertions=("effect", "terminal", "cleanup"),
        provider=provider,
        host_arch=arch,
        guest_arch=arch,
        accelerator="kvm" if arch == "x86_64" else "kvm-hv",
        roles=("server", "worker", "reconciler"),
        inputs=_KERNEL_INPUTS,
        image=image,
        family=family,
    )


def _matrix_cells(inventory: Inventory) -> list[Cell]:
    cells = []
    for name, entry in sorted(inventory.images.items()):
        cell = _native_cell(
            "image-smoke",
            2808 if entry.arch == "x86_64" else 2818,
            entry.arch,
            "local-libvirt",
            "Acquire/customize image, authenticate, verify OS/architecture, reboot "
            "and reclaim domain/storage/capacity.",
            image=name,
            family=image_family(entry),
        )
        assertions = (
            "acquire",
            "first-boot",
            "authenticated-access",
            "os-architecture",
            "reboot",
            "cleanup",
        )
        if entry.kind == "build":
            assertions = (*assertions, "build-toolchain")
        cells.append(
            replace(
                cell,
                id=f"image-smoke/{name}/{entry.arch}",
                assertions=assertions,
                inputs=("image_sha256",),
            )
        )
    families = sorted({(image_family(image), image.arch) for image in inventory.images.values()})
    for family, arch in families:
        for provider in sorted(inventory.capabilities):
            cell = _native_cell(
                "deep-lifecycle",
                2818 if arch == "ppc64le" else (2810 if provider == "remote-libvirt" else 2809),
                arch,
                provider,
                "Upload each baseline, install, boot, verify actual build and modules, "
                "reconnect and reclaim owned resources.",
                family=family,
            )
            for baseline in ("longterm", "stable"):
                cells.append(
                    replace(
                        cell,
                        id=f"{cell.id}/{family}/{baseline}",
                        scenario_id=f"deep-lifecycle/{provider}/{baseline}",
                        assertions=(
                            "upload",
                            "install",
                            "boot-identity",
                            "modules",
                            "reconnect",
                            "cleanup",
                        ),
                    )
                )
    for guest in sorted(inventory.arches):
        for host in sorted(inventory.arches - {guest}):
            cell = _native_cell(
                "tcg-upload-boot",
                2818,
                guest,
                "local-libvirt",
                "Upload and boot the foreign guest; verify its kernel identity and owned cleanup.",
            )
            cells.append(
                replace(
                    cell, id=f"tcg-upload-boot/{host}/{guest}", host_arch=host, accelerator="tcg"
                )
            )
        for family in ("debian", "fedora", "enterprise"):
            if (family, guest) in UNSUPPORTED_HOSTS:
                continue
            cell = _native_cell(
                "host-install",
                2807 if guest == "x86_64" else 2818,
                guest,
                "local-libvirt",
                "Install on an exclusive clean host, provision/boot, repeat setup and prove "
                "another boot with confinement enabled.",
                family=family,
            )
            cells.append(
                replace(
                    cell,
                    id=f"{cell.id}/{family}",
                    assertions=(
                        "clean-install",
                        "first-boot",
                        "repeat-setup",
                        "second-boot",
                        "confinement",
                        "cleanup",
                    ),
                )
            )
        for provider in sorted(inventory.capabilities):
            for failure in (
                "worker-interruption",
                "lost-response",
                "backing-service",
                "minimum-cpu-ram",
                "insufficient-disk",
                "slow-boot",
            ):
                cell = _native_cell(
                    "failure-resource",
                    2818
                    if guest == "ppc64le"
                    else (
                        3117
                        if failure in {"worker-interruption", "lost-response", "backing-service"}
                        else 3118
                    ),
                    guest,
                    provider,
                    "Prove operation-specific recovery, no duplicate resources, "
                    "protected-state retention and cleanup.",
                )
                cells.append(
                    replace(
                        cell,
                        id=f"{cell.id}/{failure}",
                        scenario_id=f"failure-resource/{provider}/{guest}/{failure}",
                        assertions=(failure, "no-duplicates", "protected-state", "cleanup"),
                    )
                )
        quiescence = _native_cell(
            "remote-quiescence",
            2816 if guest == "x86_64" else 2818,
            guest,
            "remote-libvirt",
            "Prove an accepted remote monitor mutation orders a fresh TLS absence probe.",
        )
        cells.append(
            replace(
                quiescence,
                scenario_id=f"remote-quiescence/{guest}",
                inputs=("image_sha256",),
                assertions=(
                    "accepted-mutation",
                    "client-terminated",
                    "fresh-monitor-ordering",
                    "cleanup",
                ),
            )
        )
        for case in ("case-1", "case-2"):
            for revision in ("broken", "fixed"):
                cell = _native_cell(
                    "kernel-corpus",
                    2818 if guest == "ppc64le" else 2817,
                    guest,
                    "local-libvirt",
                    "Run the same qualified reproducer/config; verify the specific broken or fixed "
                    "outcome and useful debug/crash evidence.",
                )
                cells.append(
                    replace(
                        cell,
                        id=f"{cell.id}/{case}/{revision}",
                        scenario_id=f"kernel-corpus/{case}/{revision}",
                        assertions=(
                            revision,
                            "same-reproducer-config",
                            "debug-or-crash-evidence",
                            "cleanup",
                        ),
                    )
                )
    return cells


def _validate_node(node: str) -> None:
    TypeAdapter(NodeID).validate_python(node, strict=True)
    parts = node.split("[", 1)[0].split("::")
    relative = Path(parts[0])
    if (
        len(parts) < 2
        or relative.is_absolute()
        or ".." in relative.parts
        or relative.parts[:1] != ("tests",)
    ):
        raise ValueError("invalid pytest node; use a repository test function")
    path = _ROOT / relative
    if (
        path.suffix != ".py"
        or not path.is_file()
        or not path.resolve().is_relative_to(_ROOT / "tests")
    ):
        raise ValueError("pytest node file is absent or outside tests")
    body = ast.parse(path.read_text(encoding="utf-8")).body
    for name in parts[1:]:
        matches = [
            n
            for n in body
            if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and n.name == name
        ]
        if len(matches) != 1:
            raise ValueError("pytest node does not name an existing test function")
        body = matches[0].body
    if not isinstance(matches[0], (ast.FunctionDef, ast.AsyncFunctionDef)) or not name.startswith(
        "test_"
    ):
        raise ValueError("pytest node must identify a test function")


# 0.6.0 qualifies less than the product registers (ADR-0883 and its operator amendment): what is
# switched off, or stays available but is not verified, is not required. The cells and their
# obligations.toml mappings stay, so a feature returns by leaving these names.
_NOT_REQUIRED_OPERATIONS = frozenset(
    {
        # Switched off, or off on ppc64le and not verified on x86_64.
        "control.capture_traffic",
        "faultinject.inspect",
        "faultinject.reset",
        "faultinject.set",
        "introspect.run",
        "introspect.script",
        "ops.recover_stranded_activation",
        "ops.resolve_recovery_orphan",
        "remote-quiescence",
        "runs.release_external_boot",
        "systems.delete_snapshot",
        "systems.force_unplug_device",
        "systems.list_devices",
        "systems.list_snapshots",
        "systems.plug_device",
        "systems.resolve_external_boot_conflict",
        "systems.restore",
        "systems.snapshot",
        "systems.unplug_device",
        # Available on both architectures, not verified.
        "artifacts.create_investigation_upload",
        "images.delete",
        "images.extend",
        "images.prune_expired",
        "images.publish",
        "images.upload",
        "investigations.complete_rootfs_upload",
        "runs.bind",
        "tcg-upload-boot",
    }
)
_NOT_REQUIRED_VARIANTS = (
    ("vmcore.fetch", "host_dump"),
    ("vmcore.fetch", "fadump"),
    ("debug.start_session", "drgn-live"),
)


def _required(cell: Cell) -> bool:
    if cell.provider == "remote-libvirt" or cell.operation in _NOT_REQUIRED_OPERATIONS:
        return False
    if cell.family not in (None, "fedora") or "fedora-kdive-ready-43" in cell.id:
        return False
    return not any(
        cell.operation == operation and f"/{variant}/" in cell.id
        for operation, variant in _NOT_REQUIRED_VARIANTS
    )


def build_contract(
    *, mapping: ContractMapping | None = None, inventory: Inventory | None = None
) -> Contract:
    mapping = load_mapping() if mapping is None else mapping
    inventory = read_inventory() if inventory is None else inventory
    inventory = replace(inventory, tools=tuple(sorted(inventory.tools, key=lambda row: row.tool)))
    _validate_mapping(mapping, inventory)
    groups = {name: group for group in mapping.groups for name in group.tools}
    cells = [
        cell for row in inventory.tools for cell in _tool_cells(row, groups[row.tool], inventory)
    ]
    cells.extend(_matrix_cells(inventory))
    scenarios = {cell.scenario_id for cell in cells}
    if set(mapping.implementations) - scenarios:
        raise ValueError("implementation names an unknown scenario")
    for node in mapping.implementations.values():
        _validate_node(node)
    cells = [
        replace(
            cell, node_id=mapping.implementations.get(cell.scenario_id), required=_required(cell)
        )
        for cell in cells
    ]
    if len({cell.id for cell in cells}) != len(cells):
        raise ValueError("duplicate required cell identity")
    ordered = tuple(sorted(cells, key=lambda cell: cell.id))
    identity = digest(
        {
            "version": 1,
            "inventory": inventory,
            "architecture_traits": {arch: arch_traits(arch) for arch in sorted(inventory.arches)},
            "mapping": mapping,
            "cells": ordered,
        }
    )
    return Contract(1, identity, ordered, inventory)
