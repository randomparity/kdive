"""``ProviderRuntime.for_resource`` capabilities hook is additive (ADR-0074, #3716)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import cast
from uuid import uuid4

import pytest

from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.runtime import ProviderRuntime, ResourceBindingCapabilities
from kdive.providers.fault_inject import composition
from kdive.providers.ports.work_status import (
    ChangeTarget,
    RecordedChange,
    WorkAnswer,
    WorkFound,
    WorkState,
)


def _base() -> ProviderRuntime:
    return composition.build_runtime(invocation=ProviderInvocation.synchronous())


def test_a_provider_without_the_hook_ignores_capabilities() -> None:
    runtime = replace(
        _base(),
        binding=ResourceBindingCapabilities(rebind_for_resource=lambda name: bound(name)),
    )
    bound_to: list[str] = []

    def bound(name: str) -> ProviderRuntime:
        bound_to.append(name)
        return runtime

    assert (
        runtime.for_resource(
            "r1", {"fault_rate": {"provision": 1.0}}, invocation=ProviderInvocation.synchronous()
        )
        is runtime
    )
    assert bound_to == ["r1"]


def test_a_provider_with_no_binding_returns_itself() -> None:
    runtime = replace(_base(), binding=None)

    assert (
        runtime.for_resource("r1", {"seed": 1}, invocation=ProviderInvocation.synchronous())
        is runtime
    )


def test_the_hook_receives_the_name_capabilities_and_invocation() -> None:
    seen: list[tuple[str, Mapping[str, object] | None, ProviderInvocation]] = []
    runtime = _base()
    target = replace(runtime, binding=None)

    def hook(
        name: str, capabilities: Mapping[str, object] | None, invocation: ProviderInvocation
    ) -> ProviderRuntime:
        seen.append((name, capabilities, invocation))
        return target

    hooked = replace(
        runtime,
        binding=ResourceBindingCapabilities(
            rebind_for_resource=lambda _name: runtime, rebind_with_capabilities=hook
        ),
    )

    invocation = ProviderInvocation.synchronous()
    assert hooked.for_resource("r1", {"seed": 1}, invocation=invocation) is target
    assert hooked.for_resource("r1", invocation=invocation) is target
    assert seen == [("r1", {"seed": 1}, invocation), ("r1", None, invocation)]


def test_rebinding_preserves_shared_state_and_replaces_invocation() -> None:
    from kdive.domain.errors import CategorizedError, ErrorCategory
    from kdive.profiles.provisioning import ProvisioningProfile
    from kdive.providers.core.invocation import ProviderInvocation
    from kdive.providers.fault_inject.inventory import FaultInjectInventory
    from kdive.providers.fault_inject.lifecycle.faulted import FaultedProvisioning
    from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
    from kdive.providers.ports.lifecycle import DeviceSpec, HotplugDeviceKind

    inventory = FaultInjectInventory()
    system = uuid4()
    inventory.record(system, domain_name(system))
    first = ProviderInvocation(identity=uuid4(), attempt=2, claim_number=2, origin="queued")
    second = replace(first, attempt=3, claim_number=3)
    template = composition.build_runtime(
        inventory=inventory, invocation=ProviderInvocation.synchronous()
    )
    configured = template.for_resource(
        "r1",
        {"fault_rate": {"provision": 1.0}, "hotplug_behaviour": "busy"},
        invocation=first,
    )
    rebound = configured.for_resource("r1", invocation=second)
    cleared = configured.for_resource("r1", {}, invocation=second)
    assert isinstance(configured.provisioner, FaultedProvisioning)
    assert isinstance(rebound.provisioner, FaultedProvisioning)
    assert configured.provisioner._invocation == first
    assert rebound.provisioner._invocation == second
    profile = cast(ProvisioningProfile, object())
    with pytest.raises(CategorizedError) as failure:
        rebound.provisioner.provision(uuid4(), profile)
    assert failure.value.category is ErrorCategory.PROVISIONING_FAILURE
    assert [(owned.name, owned.system_id) for owned in inventory.owned_domains()] == [
        (domain_name(system), system)
    ]
    cleared.provisioner.teardown(domain_name(system))  # a provision refuses a guest left (#3949)
    assert cleared.provisioner.provision(system, profile) == domain_name(system)

    port = configured.device_hotplug
    preserved = rebound.device_hotplug
    default = cleared.device_hotplug
    assert port is not None and preserved is not None and default is not None
    spec = DeviceSpec(HotplugDeviceKind.NIC, "invocation-proof", network=None, size_gb=None)
    attached = port.plug(domain_name(system), spec)
    with pytest.raises(CategorizedError) as refused:
        preserved.unplug(
            domain_name(system), spec.device_id, attached.provider_handle, kind=spec.kind
        )
    assert refused.value.category is ErrorCategory.CONTROL_FAILURE
    assert refused.value.details["reason"] == "unplug_refused"
    assert default.unplug(
        domain_name(system), spec.device_id, attached.provider_handle, kind=spec.kind
    )


@pytest.mark.parametrize("attempt", [0, -1])
def test_nonpositive_draw_fails_before_provision_effect(attempt: int) -> None:
    from kdive.profiles.provisioning import ProvisioningProfile
    from kdive.providers.fault_inject.faulting.engine import FaultEngine
    from kdive.providers.fault_inject.inventory import FaultInjectInventory

    inventory = FaultInjectInventory()
    invocation = ProviderInvocation(
        identity=uuid4(), attempt=attempt, claim_number=1, origin="queued"
    )
    runtime = composition.build_runtime(
        invocation=invocation,
        inventory=inventory,
        engine=FaultEngine(seed=73, fault_rate={"provision": 0.0}, max_latency_s={}),
    )
    with pytest.raises(ValueError, match="1-based durable ordinal"):
        runtime.provisioner.provision(uuid4(), cast(ProvisioningProfile, object()))
    assert inventory.owned_domains() == [], "nonpositive draw delegated an effect"


def test_synchronous_invocations_have_distinct_identity_and_first_attempt() -> None:
    from dataclasses import FrozenInstanceError

    from kdive.providers.core.invocation import ProviderInvocation

    first = ProviderInvocation.synchronous()
    second = ProviderInvocation.synchronous()
    assert first.identity != second.identity
    assert (first.origin, first.attempt) == ("synchronous", 1)
    with pytest.raises(FrozenInstanceError):
        first.attempt = 2  # ty: ignore[invalid-assignment] - deliberate frozen-value violation


def test_concurrent_bindings_do_not_share_invocation_draw_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock

    from kdive.profiles.provisioning import ProvisioningProfile
    from kdive.providers.fault_inject.faulting.engine import FaultEngine, FaultPlane
    from kdive.providers.fault_inject.lifecycle.faulted import FaultedProvisioning

    system = uuid4()
    job = uuid4()
    first = ProviderInvocation(identity=job, attempt=2, claim_number=2, origin="queued")
    second = replace(first, attempt=3, claim_number=3)
    engine = FaultEngine(seed=73, fault_rate={"provision": 0.0}, max_latency_s={"provision": 3})
    runtime = composition.build_runtime(engine=engine, invocation=ProviderInvocation.synchronous())
    runtimes = [runtime.for_resource("r1", invocation=value) for value in (first, second)]
    gate = Barrier(2)
    lock = Lock()
    seen: list[tuple[object, FaultPlane, int]] = []
    decide = FaultEngine.decide

    def observe(engine: FaultEngine, *, system_id, plane: FaultPlane, attempt: int):
        with lock:
            seen.append((system_id, plane, attempt))
        return decide(engine, system_id=system_id, plane=plane, attempt=attempt)

    def arrive(_delay: float) -> None:
        gate.wait(timeout=5)

    monkeypatch.setattr(FaultEngine, "decide", observe)
    ports = [bound.provisioner for bound in runtimes]
    for port in ports:
        assert isinstance(port, FaultedProvisioning)
        monkeypatch.setattr(port, "_sleep_s", arrive)
        # Only the draws are under test; a second guest of one System would be refused (#3949).
        monkeypatch.setattr(port._inner, "provision", lambda *_args, **_kwargs: "")
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(port.provision, system, cast(ProvisioningProfile, object()))
            for port in ports
        ]
        for future in futures:
            future.result(timeout=10)
    assert sorted(seen, key=lambda value: value[2]) == [
        (system, FaultPlane.PROVISION, 2),
        (system, FaultPlane.PROVISION, 3),
    ]


def test_a_missing_work_status_port_reads_as_unknown() -> None:
    change = RecordedChange(uuid4(), 1, "provision")
    target = ChangeTarget(uuid4(), "domain")

    answer = replace(_base(), work_status=None).check_work(change, target)

    assert answer == WorkAnswer(WorkState.UNKNOWN)


@pytest.mark.parametrize(
    ("state", "found"),
    [
        (WorkState.FINISHED, None),
        (WorkState.RUNNING, WorkFound.COMPLETED),
        (WorkState.UNKNOWN, WorkFound.NOTHING),
    ],
)
def test_a_work_answer_reports_findings_exactly_when_finished(
    state: WorkState, found: WorkFound | None
) -> None:
    with pytest.raises(ValueError, match="exactly when work finished"):
        WorkAnswer(state, found)
