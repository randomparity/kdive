from __future__ import annotations

from collections import Counter
from dataclasses import replace

import pytest

from kdive.domain.platform.arch_traits import SUPPORTED_ARCHES
from kdive.mcp.tools.debug.operations.execution import _advance_requirement
from kdive.mcp.tools.debug.operations.modules import _MODULE_REQUIREMENT
from kdive.mcp.tools.debug.operations.watchpoints import _WATCHPOINT_REQUIREMENT
from kdive.mcp.tools.lifecycle.vmcore.handlers import VMCORE_METHODS
from kdive.providers.shared.debug_common.gdbmi.policy.capabilities import (
    DebugCapability,
    supports,
)
from scripts.coverage_campaign import contract
from scripts.coverage_campaign.contract import (
    DEBUG_NEEDS,
    FILTERED_LIST_BOUNDARIES,
    HANDLER_REFUSAL,
    REFUSAL_CODES,
    Cell,
    Contract,
    Inventory,
    build_contract,
    digest,
    load_mapping,
    read_inventory,
    system_accel,
)
from scripts.coverage_campaign.evidence import Context, Evidence, InputBindings, Outcome
from scripts.coverage_campaign.results import qualify


@pytest.fixture(scope="module")
def inventory() -> Inventory:
    return read_inventory()


def test_failure_ownership_and_remote_quiescence_binding(inventory: Inventory) -> None:
    cells = build_contract(inventory=inventory).cells
    failures = [cell for cell in cells if cell.operation == "failure-resource"]
    orchestration = {"worker-interruption", "lost-response", "backing-service"}
    limits = {"minimum-cpu-ram", "insufficient-disk", "slow-boot"}
    expected = {
        f"failure-resource/{provider}/{arch}/{failure}"
        for provider in inventory.capabilities
        for arch in inventory.arches
        for failure in orchestration | limits
    }
    assert {cell.id for cell in failures} == expected
    for cell in failures:
        failure = cell.id.rsplit("/", 1)[1]
        assert cell.owner == (
            2818 if cell.guest_arch == "ppc64le" else 3117 if failure in orchestration else 3118
        )
        assert cell.scenario_id == cell.id
        assert cell.assertions == (failure, "no-duplicates", "protected-state", "cleanup")
        nodes = _FAULT_NODES if failure in orchestration else _LIMIT_NODES
        assert cell.node_id == nodes[cell.provider]
    proofs = [cell for cell in cells if cell.operation == "remote-quiescence"]
    assert {cell.guest_arch for cell in proofs} == set(inventory.arches)
    for cell in proofs:
        assert cell.provider == "remote-libvirt"
        assert cell.inputs == ("image_sha256",)
        assert cell.assertions == (
            "accepted-mutation",
            "client-terminated",
            "fresh-monitor-ordering",
            "cleanup",
        )
        assert cell.owner == (2816 if cell.guest_arch == "x86_64" else 2818)
        assert cell.node_id == _QUIESCENCE_NODE


@pytest.mark.parametrize("provider", ["local-libvirt", "remote-libvirt"])
def test_failure_binding_is_provider_and_arch_specific(inventory: Inventory, provider: str) -> None:
    cells = build_contract(inventory=inventory).cells
    selected = next(
        cell
        for cell in cells
        if cell.operation == "failure-resource"
        and cell.provider == provider
        and cell.guest_arch == "x86_64"
        and cell.id.endswith("/worker-interruption")
    )
    mapping = load_mapping().model_copy(deep=True)
    mapping.implementations[selected.scenario_id] = _DEEP_NODE
    mapped = build_contract(mapping=mapping, inventory=inventory).cells
    failures = [cell for cell in mapped if cell.operation == "failure-resource"]
    assert {cell.id for cell in failures if cell.node_id == _DEEP_NODE} == {selected.id}
    unmapped = {cell.id: cell.node_id for cell in cells}
    assert all(cell.node_id == unmapped[cell.id] for cell in failures if cell.id != selected.id)


def test_kernel_corpus_ownership_preserves_required_cells(inventory: Inventory) -> None:
    cells = build_contract(inventory=inventory).cells
    corpus = [c for c in cells if c.operation == "kernel-corpus"]
    expected = {
        f"kernel-corpus/local-libvirt/{arch}/{case}/{revision}": (
            2818 if arch == "ppc64le" else 2817,
            f"kernel-corpus/{case}/{revision}",
        )
        for arch in ("x86_64", "ppc64le")
        for case in ("case-1", "case-2")
        for revision in ("broken", "fixed")
    }
    assert len(corpus) == len(expected)
    assert {c.id: (c.owner, c.scenario_id) for c in corpus} == expected


def test_registered_addition_requires_mapping(inventory: Inventory) -> None:
    added = replace(inventory.tools[0], tool="new.operation")
    with pytest.raises(ValueError, match="unmapped"):
        build_contract(inventory=replace(inventory, tools=(*inventory.tools, added)))


def test_removed_tool_does_not_leave_phantom_coverage(inventory: Inventory) -> None:
    with pytest.raises(ValueError, match="unknown tool"):
        build_contract(inventory=replace(inventory, tools=inventory.tools[1:]))


def test_catalog_native_smoke_and_build_purpose_are_required(inventory: Inventory) -> None:
    contract = build_contract(inventory=inventory)
    smoke = [c for c in contract.cells if c.operation == "image-smoke"]
    assert {c.image for c in smoke} == set(inventory.images)
    assert len(smoke) == len(inventory.images)
    for cell in smoke:
        assert cell.image is not None
        entry = inventory.images[cell.image]
        assert cell.host_arch == cell.guest_arch == entry.arch
        assert cell.accelerator == ("kvm" if entry.arch == "x86_64" else "kvm-hv")
        assert "cleanup" in cell.assertions
        if entry.kind == "build":
            assert "build-toolchain" in cell.assertions


def test_native_deep_families_and_foreign_tcg_stay_distinct(inventory: Inventory) -> None:
    cells = build_contract(inventory=inventory).cells
    deep = [c for c in cells if c.operation == "deep-lifecycle"]
    assert {c.family for c in deep} == {"debian", "fedora", "enterprise", "suse"}
    assert {c.provider for c in deep} == {"local-libvirt", "remote-libvirt"}
    assert {c.guest_arch for c in deep} == SUPPORTED_ARCHES
    tcg = [c for c in cells if c.operation == "tcg-upload-boot"]
    assert len(tcg) == 2
    assert all(c.accelerator == "tcg" and c.host_arch != c.guest_arch for c in tcg)


_IMAGE_SMOKE_NODE = "tests/integration/test_image_smoke_live.py::test_image_smoke"
_CORE_NODE = "tests/integration/test_core_tool_cells_live.py::test_core_tool_cell"
_CATALOG_NODE = "tests/integration/test_catalog_tool_cells_live.py::test_catalog_tool_cell"
_INVESTIGATION_NODE = (
    "tests/integration/test_investigation_tool_cells_live.py::test_investigation_tool_cell"
)
_OPERATOR_NODE = "tests/integration/test_operator_tool_cells_live.py::test_operator_tool_cell"
_MUTATION_NODE = (
    "tests/integration/test_operator_mutation_tool_cells_live.py::test_operator_mutation_tool_cell"
)
_SYSTEM_NODE = "tests/integration/test_system_tool_cells_live.py::test_system_tool_cell"
_RUN_NODE = "tests/integration/test_run_tool_cells_live.py::test_run_tool_cell"
_BREAKGLASS_NODE = "tests/integration/test_breakglass_tool_cells_live.py::test_breakglass_tool_cell"
_POWER_NODE = (
    "tests/integration/test_power_snapshot_tool_cells_live.py::test_power_snapshot_tool_cell"
)
_CAPTURE_NODE = "tests/integration/test_capture_tool_cells_live.py::test_capture_tool_cell"
_CONTROL_NODE = "tests/integration/test_control_tool_cells_live.py::test_control_tool_cell"
_DEEP_NODE = "tests/integration/test_deep_lifecycle_live.py::test_deep_lifecycle"
_TCG_NODE = "tests/integration/test_tcg_upload_boot_live.py::test_tcg_upload_boot"
_CORPUS_NODE = "tests/integration/test_kernel_corpus_live.py::test_kernel_corpus"
_LIMITS_NODE = "tests/integration/test_resource_limits_live.py::test_local_resource_boundary"
_LIMIT_NODES = {
    "local-libvirt": _LIMITS_NODE,
    "remote-libvirt": (
        "tests/integration/test_resource_limits_live.py::test_remote_resource_boundary"
    ),
}
_QUIESCENCE_NODE = (
    "tests/integration/test_remote_capture_operation_quiescence_live.py"
    "::test_remote_capture_operation_waits_for_fresh_monitor_ordering"
)
_FAULTS_LIVE = "tests/integration/test_orchestration_faults_live.py"
_FAULT_NODES = {
    "local-libvirt": f"{_FAULTS_LIVE}::test_local_orchestration_fault",
    "remote-libvirt": f"{_FAULTS_LIVE}::test_remote_orchestration_fault",
}
_REMOTE_DEEP_NODE = (
    "tests/integration/test_remote_deep_lifecycle_live.py::test_remote_deep_lifecycle"
)
_SYSTEM_TOOLS = {
    "systems.authorize_ssh_key",
    "systems.check_ssh_reachable",
    "systems.provision",
    "systems.reprovision",
    "systems.ssh_info",
    "systems.teardown",
}
_RUN_TOOLS = {
    "images.publish",
    "runs.boot",
    "runs.cancel",
    "runs.install",
    "runs.release_external_boot",
}
_LIFECYCLE_TOOLS = _SYSTEM_TOOLS | _RUN_TOOLS
_RUN_SYSTEM_JOB_TOOLS = {
    "jobs.cancel",
    "jobs.list",
    "jobs.wait",
    "runs.bind",
    "runs.complete_build",
    "runs.create",
    "runs.get",
    "runs.list",
    "runs.set",
    "systems.get",
    "systems.list",
}
_RUN_SYSTEM_JOB_NODE = (
    "tests/integration/test_run_system_job_tool_cells_live.py::test_run_system_job_tool_cell"
)
_ACCOUNTING_NODE = (
    "tests/integration/test_allocation_accounting_tool_cells_live.py"
    "::test_allocation_accounting_tool_cell"
)


def test_lifecycle_owners_follow_the_approved_split(inventory: Inventory) -> None:
    cells = build_contract(inventory=inventory).cells

    def owners(operations: set[str], provider: str, arch: str) -> set[int]:
        return {
            c.owner
            for c in cells
            if c.operation in operations and c.provider == provider and c.guest_arch == arch
        }

    deep = {"deep-lifecycle"}
    for operations, provider, owner in (
        (_SYSTEM_TOOLS, "local-libvirt", 3062),
        (_RUN_TOOLS, "local-libvirt", 3119),
        (_SYSTEM_TOOLS, "remote-libvirt", 3080),
        (_RUN_TOOLS, "remote-libvirt", 3120),
        (deep, "local-libvirt", 2809),
        (deep, "remote-libvirt", 2810),
    ):
        assert owners(operations, provider, "x86_64") == {owner}
    for provider in ("local-libvirt", "remote-libvirt"):
        assert owners(_LIFECYCLE_TOOLS | deep, provider, "ppc64le") == {2818}
    assert len([c for c in cells if c.owner == 3062]) == 180
    assert len([c for c in cells if c.owner == 3119]) == 96
    assert len([c for c in cells if c.owner == 2809]) == 8
    assert len([c for c in cells if c.owner == 2810]) == 8
    assert len([c for c in cells if c.owner == 3080]) == 180
    assert len([c for c in cells if c.owner == 3120]) == 96
    functional = [c for c in cells if c.kind == "functional" and c.operation in _LIFECYCLE_TOOLS]
    systems = {(c.roles, c.inputs) for c in functional if c.operation in _SYSTEM_TOOLS}
    assert systems == {(("server", "worker", "reconciler"), ())}
    base = ("server", "worker", "reconciler")
    runs = {(c.operation, c.roles, len(c.inputs)) for c in functional if c.operation in _RUN_TOOLS}
    # Operator option B (#3119, 2026-10-07): only the release needs the provider authority,
    # and images.publish uploads no kernel.
    assert runs == {
        ("images.publish", base, 0),
        ("runs.boot", base, 6),
        ("runs.cancel", base, 6),
        ("runs.install", base, 6),
        ("runs.release_external_boot", (*base, "authority"), 6),
    }
    local = {c.scenario_id for c in cells if c.operation in deep and c.provider == "local-libvirt"}
    assert local == {"deep-lifecycle/local-libvirt/longterm", "deep-lifecycle/local-libvirt/stable"}


def test_pending_cells_have_owned_assertions_but_no_invented_nodes(inventory: Inventory) -> None:
    contract = build_contract(inventory=inventory)
    assert contract.cells
    assert all(c.owner > 0 and c.observation and c.assertions for c in contract.cells)
    smoke = [c for c in contract.cells if c.operation == "image-smoke"]
    assert {c.node_id for c in smoke} == {_IMAGE_SMOKE_NODE}
    assert {c.owner for c in smoke if c.guest_arch == "ppc64le"} == {2818}
    deep = [c for c in contract.cells if c.operation == "deep-lifecycle"]
    assert {c.node_id for c in deep if c.provider == "local-libvirt"} == {_DEEP_NODE}
    assert {c.node_id for c in deep if c.provider == "remote-libvirt"} == {_REMOTE_DEEP_NODE}
    tcg = [c for c in contract.cells if c.operation == "tcg-upload-boot"]
    assert len(tcg) == 2 and {c.node_id for c in tcg} == {_TCG_NODE}
    host_install = [c for c in contract.cells if c.scenario_id == "host-install"]
    assert len(host_install) == 5
    assert {c.node_id for c in host_install} == {
        "tests/integration/test_host_install_live.py::test_installed_host_boots_pinned_kernel"
    }
    core = [c for c in contract.cells if c.operation in _CORE_TOOLS]
    assert len(core) == 84 and {c.node_id for c in core} == {_CORE_NODE}
    catalog = [c for c in contract.cells if c.operation in _SPLIT[3095]]
    assert len(catalog) == 228 and {c.node_id for c in catalog} == {_CATALOG_NODE}
    investigation = [c for c in contract.cells if c.operation in _SPLIT[3096]]
    assert len(investigation) == 390
    assert {c.node_id for c in investigation} == {_INVESTIGATION_NODE}
    operator = [c for c in contract.cells if c.operation in _OPERATOR_TOOLS]
    assert len(operator) == 124 and {c.node_id for c in operator} == {_OPERATOR_NODE}
    build_uses = [c for c in contract.cells if c.operation in _OPERATOR_SPLIT[3111]]
    assert len(build_uses) == 16 and {c.node_id for c in build_uses} == {_OPERATOR_NODE}
    mutation = [c for c in contract.cells if c.operation in _OPERATOR_SPLIT[3110]]
    assert len(mutation) == 216 and {c.node_id for c in mutation} == {_MUTATION_NODE}
    systems = [c for c in contract.cells if c.operation in _SYSTEM_TOOLS]
    local = [c for c in systems if c.provider == "local-libvirt"]
    assert len(local) == 240 and {c.node_id for c in local} == {_SYSTEM_NODE}
    remote = [c for c in systems if c.provider == "remote-libvirt"]
    assert len(remote) == 240 and {c.node_id for c in remote} == {_SYSTEM_NODE}
    runs = [c for c in contract.cells if c.operation in _RUN_TOOLS]
    local_runs = [c for c in runs if c.provider == "local-libvirt"]
    assert len(local_runs) == 192 and {c.node_id for c in local_runs} == {_RUN_NODE}
    remote_runs = [c for c in runs if c.provider == "remote-libvirt"]
    assert len(remote_runs) == 192 and {c.node_id for c in remote_runs} == {_RUN_NODE}
    glass = [c for c in contract.cells if c.operation in _OPERATOR_SPLIT[3112]]
    assert len(glass) == 272 and {c.node_id for c in glass} == {_BREAKGLASS_NODE}
    power = [c for c in contract.cells if c.operation in _POWER_SNAPSHOT_TOOLS]
    local_power = [c for c in power if c.provider == "local-libvirt"]
    # A local scenario id names no architecture, so the ppc64le cells (#2818's) share the node.
    assert len(local_power) == 200 and {c.node_id for c in local_power} == {_POWER_NODE}
    remote_power = [c for c in power if c.provider == "remote-libvirt"]
    # As for local: the remote ppc64le cells (#2818's) share the provider-qualified ids.
    assert len(remote_power) == 200 and {c.node_id for c in remote_power} == {_POWER_NODE}
    capture = [c for c in contract.cells if c.operation in _CAPTURE_TOOLS]
    local_capture = [c for c in capture if c.provider == "local-libvirt"]
    # As for power: the local ppc64le cells (#2818's) share the arch-free scenario ids.
    assert len(local_capture) == 324 and {c.node_id for c in local_capture} == {_CAPTURE_NODE}
    remote_capture = [c for c in capture if c.provider == "remote-libvirt"]
    # A remote scenario id names no architecture either: the ppc64le cells (#2818's) share it.
    assert len(remote_capture) == 360 and {c.node_id for c in remote_capture} == {_CAPTURE_NODE}
    corpus = [c for c in contract.cells if c.operation == "kernel-corpus"]
    # As for power: the ppc64le corpus cells share the arch-free scenario ids.
    assert len(corpus) == 8 and {c.node_id for c in corpus} == {_CORPUS_NODE}
    control = [c for c in contract.cells if c.operation in _LOCAL_CONTROL_TOOLS]
    local_control = [c for c in control if c.provider == "local-libvirt"]
    # As for power: the local ppc64le cells (#2818's) share the arch-free scenario ids.
    assert len(local_control) == 120 and {c.node_id for c in local_control} == {_CONTROL_NODE}
    remote_control = [c for c in control if c.provider == "remote-libvirt"]
    assert len(remote_control) == 120
    assert {c.node_id for c in remote_control} == {_CONTROL_NODE}
    assert {c.node_id for c in contract.cells if c.owner == 3116} == {_POWER_NODE, _CONTROL_NODE}
    service = [c for c in contract.cells if c.operation in _RUN_SYSTEM_JOB_TOOLS]
    assert len(service) == 330 and {c.node_id for c in service} == {_RUN_SYSTEM_JOB_NODE}
    accounting = [c for c in contract.cells if c.operation in _SPLIT[3098]]
    assert len(accounting) == 348 and {c.node_id for c in accounting} == {_ACCOUNTING_NODE}
    inspect = [c for c in contract.cells if c.operation.startswith("faultinject.")]
    # Local cells (ppc64le included, as for power) share the System node, and so do the remote
    # rejection and capability_unsupported refusal cells of both arches (#3846).
    assert {c.node_id for c in inspect if c.provider == "local-libvirt"} == {_SYSTEM_NODE}
    remote_inspect = [c for c in inspect if c.provider == "remote-libvirt"]
    assert len(remote_inspect) == 120
    assert {c.node_id for c in remote_inspect} == {_SYSTEM_NODE}
    stranded = [c for c in contract.cells if c.operation == "ops.recover_stranded_activation"]
    # Both providers and arches (#3846); remote-libvirt has rejection cells only (ADR-0816, #3859).
    assert len(stranded) == 56 and {c.node_id for c in stranded} == {_BREAKGLASS_NODE}
    hotplug = [c for c in contract.cells if c.operation in _HOTPLUG_TOOLS]
    # 3 tools x 2 kinds x 2 configurations x 2 exposures x 5 kinds x 2 providers x 2 arches; the
    # arch-free scenario ids bind the ppc64le cells to the same node (#2818 proves them).
    assert len(hotplug) == 480 and {c.node_id for c in hotplug} == {_HOTPLUG_NODE}
    force = [c for c in contract.cells if c.operation == _FORCE_UNPLUG_TOOL]
    # 2 configurations x 2 exposures x 5 kinds on the service lane: no host arch to skip on.
    assert len(force) == 20 and {c.node_id for c in force} == {_FORCE_UNPLUG_NODE}
    assert {(c.provider, c.host_arch, c.guest_arch) for c in force} == {("service", None, None)}
    unbound = [c.id for c in contract.cells if c.node_id is None]
    assert unbound == [], f"{len(unbound)} required cells name no test, e.g. {unbound[:3]}"
    assert len({c.id for c in contract.cells}) == len(contract.cells)
    recovery = [c for c in contract.cells if c.operation == "ops.recover_build_use"]
    assert recovery and {c.configuration for c in recovery} == {"recovery"}
    assert {c.exposure for c in recovery} == {"gateway", "direct"}


def test_unsupported_host_pair_removes_one_cell(
    inventory: Inventory, monkeypatch: pytest.MonkeyPatch
) -> None:
    excluded = "host-install/local-libvirt/ppc64le/enterprise"
    assert frozenset({("enterprise", "ppc64le")}) == contract.UNSUPPORTED_HOSTS
    ruled = {cell.id: cell for cell in build_contract(inventory=inventory).cells}
    assert {i for i, cell in ruled.items() if cell.operation == "host-install"} == {
        f"host-install/local-libvirt/{arch}/{family}"
        for arch in ("x86_64", "ppc64le")
        for family in ("debian", "fedora", "enterprise")
    } - {excluded}
    monkeypatch.setattr(contract, "UNSUPPORTED_HOSTS", frozenset())
    unruled = {cell.id: cell for cell in build_contract(inventory=inventory).cells}
    assert set(unruled) - set(ruled) == {excluded}
    assert ruled == {i: cell for i, cell in unruled.items() if i != excluded}


def test_matrix_digest_covers_mapping_catalog_capabilities_and_configurations(
    inventory: Inventory,
) -> None:
    baseline = build_contract(inventory=inventory).matrix_sha256
    reordered = replace(inventory, tools=tuple(reversed(inventory.tools)))
    assert build_contract(inventory=reordered).matrix_sha256 == baseline
    mapping = load_mapping().model_copy(deep=True)
    group = mapping.groups[0]
    tool = next(iter(group.tools))
    group.tools[tool] += " Compare a second observable field."
    assert build_contract(mapping=mapping, inventory=inventory).matrix_sha256 != baseline
    image = next(iter(inventory.images))
    images = dict(inventory.images)
    images[image] = replace(images[image], version="changed")
    assert build_contract(inventory=replace(inventory, images=images)).matrix_sha256 != baseline
    support = dict(inventory.capabilities)
    support["local-libvirt"] = replace(support["local-libvirt"], supports_snapshots=False)
    assert (
        build_contract(inventory=replace(inventory, capabilities=support)).matrix_sha256 != baseline
    )


def test_duplicate_mapping_and_unknown_implementation_are_rejected(inventory: Inventory) -> None:
    mapping = load_mapping().model_copy(deep=True)
    mapping.groups.append(mapping.groups[0])
    with pytest.raises(ValueError, match="duplicate tool"):
        build_contract(mapping=mapping, inventory=inventory)
    mapping = load_mapping().model_copy(deep=True)
    mapping.implementations["invented-scenario"] = "tests/scripts/test_gridgen.py::test_missing"
    with pytest.raises(ValueError, match="unknown scenario"):
        build_contract(mapping=mapping, inventory=inventory)


def test_scenarios_cannot_claim_nonexistent_pytest_nodes(inventory: Inventory) -> None:
    mapping = load_mapping().model_copy(deep=True)
    cell = build_contract(inventory=inventory).cells[0]
    mapping.implementations[cell.scenario_id] = "tests/scripts/test_gridgen.py::test_missing"
    with pytest.raises(ValueError, match="pytest node"):
        build_contract(mapping=mapping, inventory=inventory)


def test_capability_modes_and_deployed_roles_follow_operation_contract(
    inventory: Inventory,
) -> None:
    cells = build_contract(inventory=inventory).cells
    introspect = [c for c in cells if c.operation == "introspect.run" and c.kind == "functional"]
    assert introspect and all(
        c.scenario_id == f"{_tool_prefix(c.provider)}/introspect.run/live/functional"
        for c in introspect
    )
    queue = [c for c in cells if c.operation == "ops.set_queue_paused" and c.kind == "functional"]
    assert queue and all("worker" in c.roles for c in queue)


_NATIVE = {
    "image-smoke",
    "deep-lifecycle",
    "tcg-upload-boot",
    "host-install",
    "failure-resource",
    "kernel-corpus",
}


def test_authority_role_follows_the_scenario(inventory: Inventory) -> None:
    cells = build_contract(inventory=inventory).cells
    native = [c for c in cells if c.operation in _NATIVE]
    assert {c.operation for c in native} == _NATIVE
    assert all(c.roles == ("server", "worker", "reconciler") for c in native)
    routed = {name for g in load_mapping().groups if g.authority for name in g.tools}
    tool = [c for c in cells if c.operation in routed and c.kind == "functional"]
    assert tool and all("authority" in c.roles for c in tool)


def test_debug_session_covers_every_advertised_transport(inventory: Inventory) -> None:
    cells = build_contract(inventory=inventory).cells
    sessions = [c for c in cells if c.operation == "debug.start_session" and c.kind == "functional"]
    for provider, support in inventory.capabilities.items():
        scenarios = {c.scenario_id for c in sessions if c.provider == provider}
        assert scenarios == {
            f"{_tool_prefix(provider)}/debug.start_session/{mode}/functional"
            for mode in support.debug_transports
        }


_CORE_TOOLS = {
    "fixtures.validate",
    "projects.list",
    "session.whoami",
    "systems.profile_examples",
    "tools.invoke",
    "tools.search",
}
_SPLIT = {
    3095: {
        *(f"images.{n}" for n in ("delete", "describe", "kernel_config", "list", "upload")),
        *(f"shapes.{n}" for n in ("delete", "list", "set")),
        *(f"resources.{n}" for n in ("availability", "describe", "list")),
    },
    3096: {
        *(
            f"investigations.{n}"
            for n in (
                "close",
                "complete_rootfs_upload",
                "get",
                "link",
                "list",
                "open",
                "set",
                "unlink",
            )
        ),
        *(
            f"artifacts.{n}"
            for n in (
                "create_investigation_upload",
                "create_run_upload",
                "fetch_raw",
                "get",
                "list",
            )
        ),
    },
    3097: {
        *(f"runs.{n}" for n in ("bind", "complete_build", "create", "get", "list", "set")),
        "systems.get",
        "systems.list",
        *(f"jobs.{n}" for n in ("cancel", "list", "wait")),
    },
    3098: {
        *(f"allocations.{n}" for n in ("list", "release", "renew", "request", "wait")),
        *(f"accounting.{n}" for n in ("estimate", "report", "set_budget", "set_quota", "usage")),
        "reports.generate",
    },
}


def test_core_tools_follow_the_approved_split(inventory: Inventory) -> None:
    cells = build_contract(inventory=inventory).cells
    owned = {owner: {c.operation for c in cells if c.owner == owner} for owner in (2811, *_SPLIT)}
    assert owned == {2811: _CORE_TOOLS, **_SPLIT}
    assert len([c for c in cells if c.owner == 2811]) == 56
    overrides = {g.owner: set(g.role_overrides) for g in load_mapping().groups if g.owner in _SPLIT}
    assert overrides == {
        3095: set(),
        3096: set(),
        3097: {"jobs.cancel", "jobs.wait"},
        3098: {"allocations.release", "allocations.wait"},
    }


_OPERATOR_TOOLS = {
    "audit.query",
    "inventory.list",
    "ops.diagnostics",
    "ops.export_cost_classes",
    "ops.export_systems_toml",
    "ops.jobs_list",
    "ops.tool_trail",
    "secrets.list",
}
_OPERATOR_SPLIT = {
    3110: {
        "images.extend",
        "images.prune_expired",
        "inventory.clear_override",
        *(f"ops.{n}" for n in ("reconcile_now", "reconcile_systems", "set_cost_class_coeff")),
        *(f"ops.{n}" for n in ("set_host_capacity", "set_queue_paused")),
        *(f"resources.{n}" for n in ("deregister", "drain", "register", "renew")),
        *(f"resources.{n}" for n in ("set_scheduling", "set_status")),
    },
    3111: {"ops.build_uses_list", "ops.recover_build_use"},
    3112: {
        "ops.force_release",
        "ops.force_teardown",
        "ops.resolve_recovery_orphan",
        "systems.resolve_external_boot_conflict",
    },
}


def test_operator_tools_follow_the_approved_split(inventory: Inventory) -> None:
    cells = build_contract(inventory=inventory).cells
    split = {*_OPERATOR_SPLIT[3110], *_OPERATOR_SPLIT[3111], *_OPERATOR_SPLIT[3112]}
    ops = [c for c in cells if c.operation in _OPERATOR_TOOLS | split]
    owned = {o: {c.operation for c in ops if c.owner == o} for o in (2812, *_OPERATOR_SPLIT)}
    assert owned == {2812: _OPERATOR_TOOLS, **_OPERATOR_SPLIT}
    assert len([c for c in cells if c.owner == 2812]) == 124
    glass = [c for c in cells if c.operation in _OPERATOR_SPLIT[3112]]
    assert {c.owner for c in glass if c.guest_arch == "ppc64le"} == {2818}
    assert {c.owner for c in glass if c.guest_arch == "x86_64"} == {3112}
    overrides = {g.owner: set(g.role_overrides) for g in load_mapping().groups}
    assert overrides[3110] == {
        "inventory.clear_override",
        "ops.reconcile_now",
        "ops.set_queue_paused",
        "resources.drain",
    }
    assert overrides[3111] == {"ops.recover_build_use"}
    # Operator decision R5 (2026-10-13): recovery needs no provider authority.
    recovery = {
        (c.operation, c.roles)
        for c in cells
        if c.operation in _OPERATOR_SPLIT[3111] and c.kind == "functional"
    }
    assert recovery == {
        ("ops.build_uses_list", ("server",)),
        ("ops.recover_build_use", ("server", "worker")),
    }
    assert len([c for c in cells if c.owner == 3112]) == 136
    # ADR-0788 as amended (#4080): only the two resolve tools need the authority.
    base = ("server", "worker", "reconciler")
    roles = {(c.operation, c.roles) for c in glass if c.kind == "functional"}
    assert roles == {
        ("ops.force_release", base),
        ("ops.force_teardown", base),
        ("ops.resolve_recovery_orphan", (*base, "authority")),
        ("systems.resolve_external_boot_conflict", (*base, "authority")),
    }
    assert {c.roles for c in glass if c.kind == "rejection"} == {("server",)}


def _tool_prefix(provider: str) -> str:
    return "tool/remote-libvirt" if provider == "remote-libvirt" else "tool"


def test_remote_tool_scenarios_never_share_a_local_node(inventory: Inventory) -> None:
    cells = build_contract(inventory=inventory).cells
    tools = [c for c in cells if c.id.startswith("tool/")]
    remote = {c.scenario_id for c in tools if c.provider == "remote-libvirt"}
    assert remote and all(s.startswith("tool/remote-libvirt/") for s in remote)
    assert not remote & {c.scenario_id for c in tools if c.provider != "remote-libvirt"}
    local = next(c for c in tools if c.provider == "local-libvirt" and c.owner == 3062)
    mapping = load_mapping().model_copy(deep=True)
    mapping.implementations[local.scenario_id] = _DEEP_NODE
    mapped = build_contract(mapping=mapping, inventory=inventory).cells
    same = [c for c in mapped if c.operation == local.operation]
    assert _DEEP_NODE not in {c.node_id for c in same if c.provider == "remote-libvirt"}
    assert _DEEP_NODE in {c.node_id for c in same if c.provider == "local-libvirt"}


_ADR_0756_PAIRS = {
    ("investigations.list", "authorization"),
    ("investigations.list", "project-isolation"),
    ("artifacts.list", "project-isolation"),
}
# ADR-0756's 2026-10-14 amendment (operator decision R3, 2026-10-13).
_R3_LISTS = ("runs.list", "systems.list", "jobs.list", "allocations.list", "debug.list_sessions")


def test_filtered_list_boundaries_are_the_adr_named_pairs(inventory: Inventory) -> None:
    amended = {(t, b) for t in _R3_LISTS for b in ("authorization", "project-isolation")}
    assert _ADR_0756_PAIRS | amended == FILTERED_LIST_BOUNDARIES
    cells = build_contract(inventory=inventory).cells
    filtered = [
        c
        for c in cells
        if c.id.startswith("tool/")
        and c.kind == "rejection"
        and (c.operation, c.scenario_id.rsplit("/", 1)[1]) in FILTERED_LIST_BOUNDARIES
    ]
    named = [c for c in filtered if (c.operation, boundary_of(c)) in _ADR_0756_PAIRS]
    original = [c for c in named if c.exposure != "cli"]
    assert len(original) == 12
    assert {(c.configuration, c.exposure) for c in original} == {
        (configuration, exposure)
        for configuration in ("default", "recovery")
        for exposure in ("direct", "gateway")
    }
    assert all(c.owner == 3096 and c.node_id is not None for c in original)
    twins = [c for c in named if c.exposure == "cli"]
    assert len(twins) == 6 and all(c.owner == 3099 and c.node_id is not None for c in twins)
    for cell in filtered:
        assert cell.assertions == (boundary_of(cell), "unchanged-state", "cleanup")
        assert "empty page to the denied caller" in cell.observation
    assert {(c.operation, boundary_of(c)) for c in filtered} == FILTERED_LIST_BOUNDARIES
    others = [c for c in cells if c.kind == "rejection" and c not in filtered]
    assert not any("empty page" in c.observation for c in others)


def boundary_of(cell: Cell) -> str:
    return cell.scenario_id.rsplit("/", 1)[1]


def test_only_the_remote_stranded_functional_cells_leave_the_contract(
    inventory: Inventory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ADR-0816 gives remote-libvirt no stranded shape (#3859): the rule removes exactly the 8
    # remote functional cells, and every other cell is unchanged, rejection cells included.
    ruled = set(build_contract(inventory=inventory).cells)
    monkeypatch.setattr(contract, "_LOCAL_ONLY_FUNCTIONAL", frozenset())
    mapping = load_mapping().model_copy(deep=True)
    scenario = "tool/remote-libvirt/ops.recover_stranded_activation/default/functional"
    mapping.implementations[scenario] = _BREAKGLASS_NODE
    unruled = set(build_contract(mapping=mapping, inventory=inventory).cells)
    removed = unruled - ruled
    assert ruled < unruled
    assert len(removed) == 8
    assert {(c.operation, c.provider, c.kind) for c in removed} == {
        ("ops.recover_stranded_activation", "remote-libvirt", "functional")
    }


def test_remote_faultinject_functional_cells_are_provider_refusals(inventory: Inventory) -> None:
    # The tool resolves a ready System before it refuses the remote binding (#3846), so each
    # functional cell observes a guest of its provider lane, unlike ADR-0759's admission refusal.
    cells = build_contract(inventory=inventory).cells
    tools = ("faultinject.inspect", "faultinject.reset", "faultinject.set")
    remote = [c for c in cells if c.operation in tools and c.provider == "remote-libvirt"]
    refused = [c for c in remote if c.kind == "unsupported"]
    assert not [c for c in remote if c.kind == "functional"]
    assert len(refused) == 3 * 2 * 2 * len(SUPPORTED_ARCHES)
    for cell in refused:
        assert cell.scenario_id == f"tool/remote-libvirt/{cell.operation}/default/functional"
        assert cell.guest_arch == cell.host_arch and cell.accelerator != "none"
        assert cell.roles == ("server", "worker", "reconciler")
        assert cell.inputs == ()
        assert cell.unsupported_reason and "capability_unsupported" in cell.unsupported_reason
        assert "capability_unsupported" in cell.observation
        assert "not_implemented" not in cell.observation


def test_remote_publish_functional_cells_are_server_only_admission_refusals(
    inventory: Inventory,
) -> None:
    # ADR-0759: images.publish refuses remote-libvirt at admission, so the four functional cells
    # per architecture keep their identity and owner but observe the server alone.
    cells = build_contract(inventory=inventory).cells
    remote = [
        c for c in cells if c.operation == "images.publish" and c.provider == "remote-libvirt"
    ]
    refused = [c for c in remote if c.kind == "unsupported"]
    assert not [c for c in remote if c.kind == "functional"]
    assert sorted((c.configuration, c.exposure, c.host_arch) for c in refused) == sorted(
        (configuration, exposure, arch)
        for configuration in ("default", "recovery")
        for exposure in ("direct", "gateway")
        for arch in SUPPORTED_ARCHES
    )
    for cell in refused:
        assert cell.id == (
            f"tool/images.publish/default/{cell.configuration}/{cell.exposure}"
            f"/remote-libvirt/{cell.host_arch}/functional"
        )
        assert cell.scenario_id == "tool/remote-libvirt/images.publish/default/functional"
        assert cell.owner == (3120 if cell.host_arch == "x86_64" else 2818)
        assert cell.unsupported_reason and "ADR-0759" in cell.unsupported_reason
        assert (cell.roles, cell.guest_arch, cell.accelerator, cell.inputs, cell.image) == (
            ("server",),
            None,
            "none",
            (),
            None,
        )
        assert cell.assertions == ("effect", "cleanup")
    rejections = [c for c in remote if c.kind == "rejection"]
    assert len(rejections) == 3 * len(refused)
    assert all(c.guest_arch == c.host_arch and c.accelerator != "none" for c in rejections)
    local = [c for c in cells if c.operation == "images.publish" and c.provider == "local-libvirt"]
    assert {c.kind for c in local} == {"functional", "rejection"}


_HOTPLUG_TOOLS = ("systems.list_devices", "systems.plug_device", "systems.unplug_device")
_HOTPLUG_NODE = "tests/integration/test_hotplug_tool_cells_live.py::test_hotplug_tool_cell"
_FORCE_UNPLUG_TOOL = "systems.force_unplug_device"
_FORCE_UNPLUG_NODE = (
    "tests/integration/test_force_unplug_tool_cells_live.py::test_force_unplug_tool_cell"
)
_SNAPSHOT_TOOLS = {
    "systems.delete_snapshot",
    "systems.list_snapshots",
    "systems.restore",
    "systems.snapshot",
}


def _capability_cells(cells: tuple[Cell, ...]) -> dict[str, Cell]:
    return {c.id: c for c in cells if c.id.endswith("/capability")}


def test_capability_cells_follow_the_support_verdict(inventory: Inventory) -> None:
    # Operator decision R2 (2026-10-13), ADR-0722: a supported capability is proven by its
    # functional cell, so only an unsupported verdict has a capability refusal to prove.
    cells = build_contract(inventory=inventory).cells
    by_id = {c.id: c for c in cells}
    capability = _capability_cells(cells)
    for cell in capability.values():
        sibling = by_id[cell.id.removesuffix("/capability") + "/functional"]
        assert sibling.kind == "unsupported" and sibling.unsupported_reason, cell.id
        assert cell.kind == "rejection"
        assert cell.assertions == ("capability", "unchanged-state", "cleanup")
    # Every capability the libvirt providers serve is supported, except fadump on x86_64,
    # which ArchTraits refuses after the provider verdict.
    expected = [
        f"tool/vmcore.fetch/fadump/{configuration}/{exposure}/local-libvirt/x86_64/capability"
        for configuration in ("default", "recovery")
        for exposure in ("direct", "gateway")
    ]
    assert sorted(capability) == sorted(expected)
    gated = {name for g in load_mapping().groups for name in g.capabilities}
    supported = [c for c in cells if c.operation in gated and c.kind == "functional"]
    assert supported and not any(c.id.rsplit("/", 1)[0] + "/capability" in by_id for c in supported)


def test_unsupported_capability_gains_its_refusal_cell(inventory: Inventory) -> None:
    support = dict(inventory.capabilities)
    support["local-libvirt"] = replace(support["local-libvirt"], supports_snapshots=False)
    baseline = build_contract(inventory=inventory).cells
    changed = build_contract(inventory=replace(inventory, capabilities=support)).cells
    added = _capability_cells(changed).keys() - _capability_cells(baseline).keys()
    assert sorted(added) == sorted(
        f"tool/{tool}/supports_snapshots/{configuration}/{exposure}/local-libvirt/{arch}/capability"
        for tool in _SNAPSHOT_TOOLS
        for configuration in ("default", "recovery")
        for exposure in ("direct", "gateway")
        for arch in inventory.arches
    )
    for cell_id in added:
        functional = next(c for c in changed if c.id == cell_id.rsplit("/", 1)[0] + "/functional")
        assert functional.kind == "unsupported"
        assert functional.unsupported_reason == "ProviderSupport.supports_snapshots"
    # Identities other than the added refusals are unchanged.
    assert {c.id for c in changed} - added == {c.id for c in baseline}


_POWER_SNAPSHOT_TOOLS = {"control.power", *_SNAPSHOT_TOOLS}
_LOCAL_CONTROL_TOOLS = {
    "control.capture_traffic",
    "control.diagnostic_sysrq",
    "control.watch_for_crash",
}


def test_power_snapshot_owners_follow_the_approved_split(inventory: Inventory) -> None:
    # Campaign scope (2026-10-07): #2815 proves the five local x86_64 power/snapshot tools; local
    # traffic/SysRq/watch is #3115's, remote #3116's and every ppc64le cell the POWER lane's.
    cells = [
        c
        for c in build_contract(inventory=inventory).cells
        if c.operation in _POWER_SNAPSHOT_TOOLS | _LOCAL_CONTROL_TOOLS
    ]
    for cell in cells:
        expected = (
            2818
            if cell.guest_arch == "ppc64le"
            else 3116
            if cell.provider == "remote-libvirt"
            else 3115
            if cell.operation in _LOCAL_CONTROL_TOOLS
            else 2815
        )
        assert cell.owner == expected, cell.id
    counts = {o: len([c for c in cells if c.owner == o]) for o in (2815, 2818, 3115, 3116)}
    assert counts == {2815: 100, 2818: 320, 3115: 60, 3116: 160}
    owned = [c for c in cells if c.owner == 2815]
    assert {c.kind for c in owned if c.id.endswith("/functional")} == {"functional"}
    assert len([c for c in owned if c.kind == "functional"]) == 20


_CAPTURE_TOOLS = {
    "control.force_crash",
    "introspect.from_vmcore",
    "introspect.run",
    "introspect.script",
    "postmortem.crash",
    "vmcore.fetch",
}


def test_capture_owners_follow_the_approved_split(inventory: Inventory) -> None:
    # Operator split (2026-10-06) and decision D1-A (2026-10-13): #2814 proves the x86_64 local
    # cells without the authority role; remote is #3114's and every ppc64le cell the POWER lane's.
    cells = [c for c in build_contract(inventory=inventory).cells if c.operation in _CAPTURE_TOOLS]
    assert cells and all("authority" not in c.roles for c in cells)
    for cell in cells:
        expected = (
            2818
            if cell.guest_arch == "ppc64le"
            else 3114
            if cell.provider == "remote-libvirt"
            else 2814
        )
        assert cell.owner == expected, cell.id
    local = [c for c in cells if c.owner == 2814]
    kinds = Counter(c.kind for c in local)
    assert (len(local), kinds["functional"], kinds["unsupported"]) == (164, 28, 4)
    remote = [c for c in cells if c.owner == 3114]
    kinds = Counter(c.kind for c in remote)
    assert (len(remote), kinds["functional"], kinds["unsupported"]) == (180, 28, 8)


def test_remote_capture_cells_bind_the_capture_carrier(inventory: Inventory) -> None:
    cells = [c for c in build_contract(inventory=inventory).cells if c.owner == 3114]
    assert len(cells) == 180 and {c.node_id for c in cells} == {_CAPTURE_NODE}


def test_handler_refused_capture_variants_are_unsupported(inventory: Inventory) -> None:
    # ADR-0722 (2026-10-20): vmcore.fetch refuses console/gdbstub itself, on every lane, so
    # those variants are unsupported and carry no capability refusal cell.
    cells = build_contract(inventory=inventory).cells
    ids = {c.id for c in cells}
    fetch = [c for c in cells if c.operation == "vmcore.fetch" and c.kind != "rejection"]
    refused = {c.id for c in fetch if c.unsupported_reason == HANDLER_REFUSAL}
    assert refused == {
        f"tool/vmcore.fetch/{method}/{configuration}/{exposure}/remote-libvirt/{arch}/functional"
        for method in ("console", "gdbstub")
        for configuration in ("default", "recovery")
        for exposure in ("direct", "gateway")
        for arch in inventory.arches
    }
    assert all(c.kind == "unsupported" for c in fetch if c.id in refused)
    assert not {i.removesuffix("/functional") + "/capability" for i in refused} & ids


def test_handler_refusal_follows_the_core_method_set(inventory: Inventory) -> None:
    advertised = {m.value for m in inventory.capabilities["remote-libvirt"].capture_methods}
    cells = build_contract(inventory=inventory).cells
    refused = {
        c.scenario_id.split("/")[-2]
        for c in cells
        if c.provider == "remote-libvirt" and c.unsupported_reason == HANDLER_REFUSAL
    }
    assert refused == advertised - {m.value for m in VMCORE_METHODS} == {"console", "gdbstub"}


_DEBUG_NODE = "tests/integration/test_debug_tool_cells_live.py::test_debug_tool_cell"


def test_debug_owners_and_carrier_follow_the_approved_split(inventory: Inventory) -> None:
    # Approved exclusions (2026-10-07): #2813 proves the x86_64 local debug cells; remote is
    # #3113's and every ppc64le cell the POWER lane's (#2818).
    cells = [
        c for c in build_contract(inventory=inventory).cells if c.operation.startswith("debug.")
    ]
    assert len({c.operation for c in cells}) == 23
    for cell in cells:
        expected = (
            2818
            if cell.guest_arch == "ppc64le"
            else 3113
            if cell.provider == "remote-libvirt"
            else 2813
        )
        assert cell.owner == expected, cell.id
    local = [c for c in cells if c.provider == "local-libvirt"]
    owned = [c for c in local if c.owner == 2813]
    kinds = Counter(c.kind for c in owned)
    assert (len(owned), kinds["functional"], kinds["rejection"]) == (480, 96, 384)
    assert not [c for c in owned if c.id.endswith("/capability")]
    assert len(local) == 960 and {c.node_id for c in local} == {_DEBUG_NODE}
    remote = [c for c in cells if c.provider == "remote-libvirt"]
    # As for local: the remote ppc64le cells (#2818's) share the provider-qualified ids.
    assert len(remote) == 960 and {c.node_id for c in remote} == {_DEBUG_NODE}


def test_debug_capability_cells_follow_the_policy(inventory: Inventory) -> None:
    # ADR-0878: the kind of a gdbstub-capability cell is the ADR-0712 policy's verdict.
    contract_cells = build_contract(inventory=inventory).cells
    debug = [c for c in contract_cells if c.operation.startswith("debug.")]
    cells = [c for c in debug if c.operation in DEBUG_NEEDS and c.kind != "rejection"]
    for cell in cells:
        need = DEBUG_NEEDS[cell.operation]
        refused = not supports(cell.guest_arch, system_accel(cell.accelerator), need)
        assert (cell.kind == "unsupported") is refused, cell.id
        tool, code = REFUSAL_CODES[need]
        tool = tool or cell.operation
        if refused:
            assert cell.unsupported_reason is not None, cell.id
            adr = "ADR-0878" if need is DebugCapability.NONLINEAR_MEMORY else "ADR-0712"
            assert adr in cell.unsupported_reason, cell.id
            assert f"{tool} refuses with not_implemented code {code}" in cell.unsupported_reason
        else:
            assert cell.kind == "functional" and cell.unsupported_reason is None, cell.id
    unsupported = [c for c in cells if c.kind == "unsupported"]
    assert {(c.guest_arch, c.accelerator) for c in unsupported} == {("ppc64le", "kvm-hv")}
    assert Counter(c.operation for c in unsupported) == dict.fromkeys(DEBUG_NEEDS, 8)
    x86 = [c for c in cells if c.guest_arch == "x86_64"]
    assert len(x86) == 48 and {c.kind for c in x86} == {"functional"}
    # The tcg case (verified, not assumed): the policy refuses nothing under tcg, and the
    # contract binds no tcg debug cell.
    assert all(supports("ppc64le", "tcg", capability) for capability in DebugCapability)
    assert "tcg" not in {c.accelerator for c in debug}


def test_debug_needs_match_the_product_refusals() -> None:
    # The product's refusal requirements name the capability and code the contract uses.
    watch = DEBUG_NEEDS["debug.set_watchpoint"]
    assert _WATCHPOINT_REQUIREMENT.capability is watch
    assert REFUSAL_CODES[watch] == ("debug.set_watchpoint", _WATCHPOINT_REQUIREMENT.code)
    step = DEBUG_NEEDS["debug.advance"]
    for mode in ("into", "over", "instruction"):
        requirement = _advance_requirement(mode)
        assert requirement is not None and requirement.capability is step, mode
        assert REFUSAL_CODES[step] == ("debug.advance", requirement.code)
    assert _advance_requirement("out") is None
    assert {DEBUG_NEEDS[t] for t in ("debug.list_watchpoints", "debug.clear_watchpoint")} == {watch}
    for tool in ("debug.list_modules", "debug.load_module_symbols"):
        assert DEBUG_NEEDS[tool] is _MODULE_REQUIREMENT.capability, tool
    assert REFUSAL_CODES[_MODULE_REQUIREMENT.capability] == (None, _MODULE_REQUIREMENT.code)


def test_system_accel_names_the_persisted_accelerator() -> None:
    assert [system_accel(a) for a in ("kvm", "kvm-hv", "tcg")] == ["kvm", "kvm", "tcg"]


_CLI_GROUPS = (2811, *_SPLIT)


def test_cli_cells_twin_the_core_direct_cells(inventory: Inventory) -> None:
    cells = build_contract(inventory=inventory).cells
    by_id = {c.id: c for c in cells}
    cli = [c for c in cells if c.exposure == "cli"]
    assert len(cli) == 460
    for cell in cli:
        twin = by_id[cell.id.replace("/cli/", "/direct/")]
        assert replace(cell, id=twin.id, exposure="direct", owner=twin.owner) == twin
        assert cell.owner == (2818 if cell.guest_arch == "ppc64le" else 3099)
        assert cell.node_id is not None
    core = {t for g in load_mapping().groups if g.owner in _CLI_GROUPS for t in g.tools}
    assert {c.operation for c in cli} == core and len(core) == 52


def test_guest_observing_tools_have_lane_functional_cells(inventory: Inventory) -> None:
    marked = {t for g in load_mapping().groups for t in g.guest_observing}
    assert marked == {"accounting.usage", "allocations.release", "reports.generate"}
    cells = [c for c in build_contract(inventory=inventory).cells if c.operation in marked]
    functional = [c for c in cells if c.kind == "functional"]
    assert {(c.host_arch, c.guest_arch, c.accelerator) for c in functional} == {
        ("x86_64", "x86_64", "kvm"),
        ("ppc64le", "ppc64le", "kvm-hv"),
    }
    assert {c.provider for c in functional} == {"service"}
    roles = {c.operation: c.roles for c in functional}
    assert (
        roles["accounting.usage"] == roles["reports.generate"] == ("server", "worker", "reconciler")
    )
    assert roles["allocations.release"] == ("server", "worker", "reconciler")
    rejections = [c for c in cells if c.kind == "rejection"]
    assert {(c.host_arch, c.guest_arch, c.accelerator) for c in rejections} == {
        (None, None, "none")
    }


def test_guest_observing_must_name_service_tools(inventory: Inventory) -> None:
    mapping = load_mapping().model_copy(deep=True)
    group = next(g for g in mapping.groups if g.guest_observing)
    group.guest_observing = [*group.guest_observing, "no.such_tool"]
    with pytest.raises(ValueError, match="guest_observing names an unknown tool"):
        build_contract(mapping=mapping, inventory=inventory)
    mapping = load_mapping().model_copy(deep=True)
    provider = next(g for g in mapping.groups if g.execution == "provider")
    provider.guest_observing = [next(iter(provider.tools))]
    with pytest.raises(ValueError, match="marks service tools only"):
        build_contract(mapping=mapping, inventory=inventory)


def test_cli_exposure_validators_fail_closed(
    inventory: Inventory, monkeypatch: pytest.MonkeyPatch
) -> None:
    mapping = load_mapping().model_copy(deep=True)
    provider = next(g for g in mapping.groups if g.execution == "provider")
    provider.cli = True
    with pytest.raises(ValueError, match="service tools only"):
        build_contract(mapping=mapping, inventory=inventory)
    verbs = tuple(v for v in contract.GENERATED_VERBS if v.tool != "session.whoami")
    monkeypatch.setattr(contract, "GENERATED_VERBS", verbs)
    with pytest.raises(ValueError, match="no generated kdivectl verb"):
        build_contract(inventory=inventory)


_AUTHORITY_CELL_TOOLS = {
    "ops.resolve_recovery_orphan",
    "runs.release_external_boot",
    "systems.resolve_external_boot_conflict",
}
_SHA = "a" * 40


def _authority_cells(inventory: Inventory) -> list[Cell]:
    """The 24 x86_64 functional cells #3186 qualifies on the installed authority lanes."""
    return [
        c
        for c in build_contract(inventory=inventory).cells
        if c.operation in _AUTHORITY_CELL_TOOLS
        and c.kind == "functional"
        and c.guest_arch == "x86_64"
    ]


def _authority_evidence(cell: Cell, roles: dict[str, str]) -> tuple[Context, Evidence]:
    values = {"kernel_source_sha": "c" * 40, "kernel_build_id": "c" * 40}
    inputs = {name: values.get(name, "d" * 64) for name in ("image_sha256", *cell.inputs)}
    context = Context.model_validate(
        {
            "host_os": "fedora:44",
            "host_arch": "x86_64",
            "guest_os": "fedora:44",
            "guest_arch": "x86_64",
            "accelerator": cell.accelerator,
            **inputs,
        }
    )
    record = Evidence.model_validate(
        {
            "version": 1,
            "cell_id": cell.id,
            "scenario_id": cell.scenario_id,
            "node_id": cell.node_id,
            "outcome": Outcome.SUCCESS,
            "candidate_sha": _SHA,
            "matrix_sha256": "b" * 64,
            "input_sha256": digest(context),
            "deployed_roles": roles,
            "context": context,
            "duration_seconds": 1.0,
            "assertions": {name: "e" * 64 for name in cell.assertions},
            "artifacts": ["e" * 64],
            "impediments": [],
        }
    )
    return context, record


@pytest.mark.parametrize("fault", ["none", "authority-missing", "authority-stale", "missing"])
def test_the_24_authority_cells_judge_the_serving_authority(
    inventory: Inventory, fault: str
) -> None:
    # #3186 criteria 4 and 6: missing, stale or absent evidence cannot qualify any of the 24.
    cells = _authority_cells(inventory)
    assert len(cells) == 24
    assert all("authority" in c.roles and c.node_id for c in cells)
    # 0.6.0 does not require the external-boot cells; this is about how one is judged.
    cells = [replace(cell, required=True) for cell in cells]
    full = dict.fromkeys(("server", "worker", "reconciler", "authority"), _SHA)
    roles = {
        "none": full,
        "authority-missing": {k: v for k, v in full.items() if k != "authority"},
        "authority-stale": {**full, "authority": "f" * 40},
        "missing": full,
    }[fault]
    pairs = [_authority_evidence(cell, roles) for cell in cells]
    bindings = InputBindings(
        version=1,
        candidate_sha=_SHA,
        matrix_sha256="b" * 64,
        cells={cell.id: context for cell, (context, _) in zip(cells, pairs, strict=True)},
    )
    results = [] if fault == "missing" else [record for _, record in pairs]
    report = qualify(Contract(1, "b" * 64, tuple(cells), inventory), bindings, results)
    reason = {
        "none": None,
        "authority-missing": "deployed-role-missing",
        "authority-stale": "deployed-revision-mismatch",
        "missing": "missing-result",
    }[fault]
    assert report.passed is (reason is None)
    assert len(report.cells) == 24
    for verdict in report.cells:
        assert verdict.qualified is (reason is None), verdict.reasons
        if reason is not None:
            assert reason in verdict.reasons


def test_hotplug_ppc64le_cells_belong_to_the_power_lane(inventory: Inventory) -> None:
    cells = [
        c
        for c in build_contract(inventory=inventory).cells
        if c.operation in {"systems.plug_device", "systems.unplug_device", "systems.list_devices"}
    ]
    assert {c.owner for c in cells if c.guest_arch == "x86_64"} == {3687}
    assert {c.owner for c in cells if c.guest_arch == "ppc64le"} == {2818}


def test_closed_owner_ppc64le_cells_belong_to_the_power_lane(inventory: Inventory) -> None:
    cells = build_contract(inventory=inventory).cells
    stranded = [c for c in cells if c.operation == "ops.recover_stranded_activation"]
    cli = [c for c in cells if c.exposure == "cli"]
    assert {c.owner for c in stranded if c.guest_arch == "ppc64le"} == {2818}
    assert {c.owner for c in stranded if c.guest_arch == "x86_64"} == {3552}
    assert {c.owner for c in cli if c.guest_arch == "ppc64le"} == {2818}
    assert {c.owner for c in cli if c.guest_arch == "x86_64"} == {3099}
    assert not {c.id for c in cells if c.guest_arch == "ppc64le" and c.owner in {3552, 3099}}


def test_switched_off_and_unverified_cells_are_not_required(inventory: Inventory) -> None:
    cells = build_contract(inventory=inventory).cells
    required = [c for c in cells if c.required]
    optional = [c for c in cells if not c.required]

    assert not [c for c in required if c.provider == "remote-libvirt"]
    assert not [c for c in required if c.family not in (None, "fedora")]
    assert not [c for c in required if "fedora-kdive-ready-43" in c.id]
    assert [c for c in required if "fedora-kdive-ready-44-ppc64le" in c.id]
    operations = {c.operation for c in required}
    for operation in (
        "control.capture_traffic",
        "faultinject.set",
        "introspect.run",
        "introspect.script",
        "runs.release_external_boot",
        "systems.snapshot",
        "systems.plug_device",
        "images.upload",
        "runs.bind",
        "tcg-upload-boot",
    ):
        assert operation not in operations, operation
    local = [c for c in required if c.provider == "local-libvirt" and c.kind == "functional"]
    for guest in ("x86_64", "ppc64le"):
        variants = {
            (c.operation, c.id.split("/")[2])
            for c in local
            if c.id.startswith("tool/") and c.guest_arch == guest
        }
        assert ("vmcore.fetch", "kdump") in variants
        assert ("debug.start_session", "gdbstub") in variants
        assert ("vmcore.fetch", "host_dump") not in variants
        assert ("debug.start_session", "drgn-live") not in variants
        assert {("control.power", "default"), ("runs.boot", "default")} <= variants
    # The cells stay in the contract, so the harness still finds what it runs.
    assert {c.operation for c in optional} >= {"remote-quiescence", "control.capture_traffic"}
