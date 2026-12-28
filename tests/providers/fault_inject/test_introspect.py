"""Fault-inject introspection: synthetic output; the live-script mode stays unadvertised."""

from __future__ import annotations

from kdive.providers.fault_inject.debug.introspect import FaultInjectIntrospect
from kdive.store.assembly import UNCONFIGURED_OBJECT_STORE


def test_run_script_returns_synthetic_output() -> None:
    out = FaultInjectIntrospect(store_factory=lambda: UNCONFIGURED_OBJECT_STORE).run_script(
        transport_handle="x", script="print(1)", timeout_sec=5.0, key_path="/tmp/key"
    )
    assert out.output == ""
    assert out.truncated is False
