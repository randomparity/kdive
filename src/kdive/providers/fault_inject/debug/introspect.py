"""Fault-inject introspection ports."""

from __future__ import annotations

from collections.abc import Callable

from kdive.providers.fault_inject._common import StorePort, read_fake_core
from kdive.providers.ports.retrieve import (
    IntrospectOutput,
    LiveScriptOutput,
)


class FaultInjectIntrospect:
    """VmcoreIntrospector + LiveIntrospector ports: synthetic introspection output."""

    def __init__(self, *, store_factory: Callable[[], StorePort]) -> None:
        self._store_factory = store_factory

    def from_vmcore(
        self,
        *,
        vmcore_ref: str,
        vmcore_version_id: str,
        debuginfo_ref: str,
        debuginfo_version_id: str | None = None,
        expected_build_id: str,
    ) -> IntrospectOutput:
        read_fake_core(self._store_factory(), vmcore_ref, vmcore_version_id)
        return IntrospectOutput(tasks={}, modules={}, sysinfo={}, truncated=False)

    def introspect_live(
        self, *, transport_handle: str, helper: str, key_path: str
    ) -> IntrospectOutput:
        return IntrospectOutput(tasks={}, modules={}, sysinfo={}, truncated=False)

    def run_script(
        self, *, transport_handle: str, script: str, timeout_sec: float, key_path: str
    ) -> LiveScriptOutput:
        # fault-inject does not advertise the "live-script" mode, so the descriptor gate rejects
        # before this is reached; the synthetic body only satisfies the port for ty (ADR-0240).
        return LiveScriptOutput(output="", truncated=False)
