"""Cleanup bypasses random draws and Resource bindings share inventory."""

from uuid import UUID

import pytest

from kdive.domain.errors import CategorizedError, ErrorCategory, retryable_category
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.faulting.engine import FaultEngine
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.connect import FaultInjectConnect
from kdive.providers.fault_inject.lifecycle.control import FaultInjectControl
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.ports.handles import SystemHandle, TransportHandle
from kdive.providers.ports.lifecycle import TransportHandleData
from tests.integration.ownership.faults import Call


def test_cleanup_ignores_faults(monkeypatch: pytest.MonkeyPatch) -> None:
    system = UUID(int=37)
    inventory = FaultInjectInventory()
    name = domain_name(system)
    inventory.record(system, name)
    runtime = build_runtime(
        inventory=inventory, invocation=ProviderInvocation.synchronous()
    ).for_resource(
        "fi",
        {"fault_rate": {"connect": 1.0, "provision": 1.0}},
        invocation=ProviderInvocation.synchronous(),
    )

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("cleanup drew a random fault")

    monkeypatch.setattr(FaultEngine, "decide", forbidden)
    handle = TransportHandle(TransportHandleData("gdbstub", "127.0.0.1", 1024).encode())
    runtime.connector.close_transport(handle)
    assert runtime.connector.recorded_ssh_endpoint(SystemHandle(name)) is None
    runtime.provisioner.teardown(name)
    assert inventory.system_id_of(name) is None


def test_rebinding_observes_shared_inventory() -> None:
    system = UUID(int=38)
    inventory = FaultInjectInventory()
    name = "opaque-synthetic-alias"
    inventory.record(system, name)
    base = build_runtime(inventory=inventory, invocation=ProviderInvocation.synchronous())
    success = base.for_resource(
        "fi", {"fault_rate": {"connect": 0.0}}, invocation=ProviderInvocation.synchronous()
    )
    failing = base.for_resource(
        "fi", {"fault_rate": {"connect": 1.0}}, invocation=ProviderInvocation.synchronous()
    )
    handle = success.connector.open_transport(SystemHandle(name), "gdbstub")
    with pytest.raises(CategorizedError):
        failing.connector.open_transport(SystemHandle(name), "drgn-live")
    failing.connector.close_transport(handle)
    success.provisioner.teardown(name)
    assert inventory.owned_domains() == []


@pytest.mark.parametrize(
    "method", ["gdbstub", "drgn-live", "power", "diagnostic_sysrq", "force_crash"]
)
def test_unknown_handle_refuses_before_draw(method: str, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = build_runtime(
        engine=FaultEngine.from_capabilities({"fault_rate": {"connect": 1.0, "control": 1.0}}),
        invocation=ProviderInvocation.synchronous(),
    )

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("unknown handle reached fault draw or delegate")

    monkeypatch.setattr(FaultEngine, "decide", forbidden)
    monkeypatch.setattr(FaultInjectConnect, "open_transport", forbidden)
    for operation in ("power", "diagnostic_sysrq", "force_crash"):
        monkeypatch.setattr(FaultInjectControl, operation, forbidden)
    call = Call(UUID(int=77), UUID(int=78), UUID(int=79), method, ProviderInvocation.synchronous())
    with pytest.raises(CategorizedError, match="check the handle.*inventory") as failure:
        call.invoke(runtime)
    assert failure.value.category is ErrorCategory.NOT_FOUND
    assert retryable_category(failure.value.category) is False
    assert domain_name(call.system) in str(failure.value)
