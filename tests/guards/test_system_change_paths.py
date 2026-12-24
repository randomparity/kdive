"""Every caller that changes a System through a provider checks for a hold or says why not (#3940).

A new port method must be placed in ``_READS`` or ``_CHANGES``. A new caller of a changing method
must be placed in ``_CHECKED``, with a seeded-hold test of its own, or in ``_EXEMPT``.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

from kdive.providers.core import transport_reset
from kdive.providers.infra import reaping
from kdive.providers.ports import console, fault_injection, lifecycle, retrieve, traffic

_SRC = Path(__file__).parents[2] / "src/kdive"
_PORT_MODULES = (console, fault_injection, lifecycle, retrieve, traffic, reaping, transport_reset)
# Engine calls need an attachment, so the runtime methods that own one stand in for the engine.
# The capture child process runs the executor; its launch is the supervisor's.
_NOT_A_PORT = {"CaptureExecutionRequest", "OwnedDomain", "TrafficCaptureExecutor"}
_ATTACHMENT_METHODS = {"attach_or_reuse", "reap"}


def _names(text: str) -> set[str]:
    return set(text.split())


_READS = _names(
    "captured_size fetch from_vmcore is_attached list_dump_volumes list_owned "
    "mark_boot_window read_resolved_cpu read_state read_window recorded_ssh_endpoint "
    "run_crash_postmortem snapshot write_remediation"
)
_CHANGES = _names(
    "attach boot capture close_transport create delete delete_all delete_dump_volume destroy "
    "detach diagnostic_sysrq force_crash force_unplug install introspect_live open_transport plug "
    "power prepare prove_absent provision reap_module_volumes reclaim reclaim_capture release_all "
    "reprovision reset revert run_script set_knob teardown unplug"
)
# Other objects with a method of the same name.
_OTHER_RECEIVERS = _names(
    "ExternalBootActivationRepository() Resource SNAPSHOTS SYSTEM_DEVICES SYSTEM_SHAPES _Seccomp "
    "_CAPTURE_AUTHORITY_LOST _registry() domain mutations progress self self._diagnostics "
    "state store var"
)
_CHECKED = {
    "jobs/capture_operations/recovery.py": "_recover_identified",
    "jobs/handlers/artifacts/vmcore.py": "capture_handler",
    "jobs/handlers/control/control.py": "_power_non_resume _resume_handler force_crash_handler",
    "jobs/handlers/control/diagnostic_sysrq.py": "diagnostic_sysrq_handler",
    "jobs/handlers/devices.py": "_drive_plug _drive_unplug",
    "jobs/handlers/runs/boot.py": "_run_boot_and_capture_outcome",
    "jobs/handlers/runs/install.py": "_run_install_step",
    "jobs/handlers/systems.py": "_execute_system_lifecycle_call _reclaim_devices "
    "_reclaim_snapshots provision_handler reprovision_handler restore_handler "
    "snapshot_delete_handler snapshot_handler teardown_handler",
    "mcp/tools/debug/faultinject.py": "reset_faults set_fault",
    "mcp/tools/debug/introspection/gate.py": "probe_symbol_resolution",
    "mcp/tools/debug/introspection/live.py": "_introspect_live_session _run_live_script",
    "mcp/tools/debug/operations/runtime.py": "_attach_and_run attach_or_reuse sweep_once",
    "mcp/tools/debug/sessions/lifecycle.py": "_close _end_debug_session _open_transport",
    "reconciler/cleanup/provider_resources/capture_reaping.py": "_dispatch_capture",
    "reconciler/cleanup/provider_resources/dump_volume_reaping.py": "_delete_if_still_orphaned",
    "reconciler/cleanup/provider_resources/provider_domain_reaping.py": "repair_leaked_domains",
    "reconciler/repairs/debug_sessions.py": "_reset_dead_transport",
    "services/debug/lifecycle.py": "close_transport",
}
_EXEMPT = {
    "diagnostics/egress_probe.py": "_provision_exec_verdict _teardown",  # a probe guest
    "reconciler/cleanup/provider_resources/provider_domain_reaping.py": "_destroy_probe",  # same
    "jobs/capture_operations/supervisor.py": "_acknowledge",  # ends the checked job's own capture
    "jobs/handlers/module_volume_reaping.py": "remote_module_volume_reap_handler",  # no guest
    "jobs/handlers/runs/boot_evidence.py": "gdbstub_reachable",  # opens and closes a probe
}


def _pairs(table: dict[str, str]) -> set[tuple[str, str]]:
    return {(path, name) for path, names in table.items() for name in names.split()}


def _changes(node: ast.Attribute) -> bool:
    receiver = ast.unparse(node.value)
    if node.attr in _ATTACHMENT_METHODS:
        return receiver != "self._registry"
    return node.attr in _CHANGES and receiver not in _OTHER_RECEIVERS


def _callers() -> set[tuple[str, str]]:
    """Return (file, outermost function) for each use of a changing method outside providers."""
    found = set()
    for path in _SRC.rglob("*.py"):
        name = path.relative_to(_SRC).as_posix()
        if name.startswith("providers/"):
            continue
        body = ast.parse(path.read_text()).body
        body += [node for cls in body if isinstance(cls, ast.ClassDef) for node in cls.body]
        for top in body:
            if not isinstance(top, ast.ClassDef):
                found |= {
                    (name, getattr(top, "name", "<module>"))
                    for node in ast.walk(top)
                    if isinstance(node, ast.Attribute) and _changes(node)
                }
    return found


def test_every_port_method_is_known_to_read_or_to_change() -> None:
    methods = {
        method
        for module in _PORT_MODULES
        for name, port in inspect.getmembers(module, inspect.isclass)
        if getattr(port, "_is_protocol", False) and port.__module__ == module.__name__
        if name not in _NOT_A_PORT
        for method in vars(port)
        if not method.startswith("_")
    }
    assert methods == _READS | _CHANGES and not _READS & _CHANGES


def test_every_caller_of_a_changing_method_checks_for_a_hold_or_is_exempt() -> None:
    checked, exempt = _pairs(_CHECKED), _pairs(_EXEMPT)
    assert not checked & exempt
    assert _callers() == checked | exempt
