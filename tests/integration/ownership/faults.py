"""Observe real calls through the assembled ports, including otherwise empty delegates."""

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass, field
from inspect import signature
from typing import Any, cast
from unittest.mock import patch
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from kdive.artifacts.vmcore_retention import vmcore_keys
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import PowerAction
from kdive.profiles.provisioning import ProvisioningProfile
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.faulting.engine import (
    FaultDecision,
    FaultEngine,
    FaultFacet,
    FaultPlane,
    fault_for,
)
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.connect import FaultInjectConnect
from kdive.providers.fault_inject.lifecycle.control import FaultInjectControl
from kdive.providers.fault_inject.lifecycle.install import FaultInjectInstall
from kdive.providers.fault_inject.lifecycle.provisioning import FaultInjectProvisioning, domain_name
from kdive.providers.fault_inject.retrieve import FaultInjectRetrieve
from kdive.providers.ports.handles import SystemHandle, TransportHandle
from kdive.providers.ports.lifecycle import (
    DeviceSpec,
    HotplugDeviceKind,
    InstallRequest,
    TransportHandleData,
)
from kdive.providers.ports.retrieve import CaptureOutput
from kdive.store.objectstore import ObjectStore
from tests.integration.conftest import open_pool
from tests.integration.ownership.resources import Bucket, seed_system
from tests.mcp._seed import _PROFILE

MISSING = ("gdbstub", "drgn-live", "power", "diagnostic_sysrq", "force_crash", "capture")
METHODS = {
    "provision": (FaultPlane.PROVISION, FaultInjectProvisioning),
    "reprovision": (FaultPlane.PROVISION, FaultInjectProvisioning),
    "install": (FaultPlane.INSTALL, FaultInjectInstall),
    "boot": (FaultPlane.BOOT, FaultInjectInstall),
    "drgn-live": (FaultPlane.CONNECT, FaultInjectConnect),
    "gdbstub": (FaultPlane.CONNECT, FaultInjectConnect),
    "power": (FaultPlane.CONTROL, FaultInjectControl),
    "diagnostic_sysrq": (FaultPlane.CONTROL, FaultInjectControl),
    "force_crash": (FaultPlane.CONTROL, FaultInjectControl),
    "capture": (FaultPlane.RETRIEVE, FaultInjectRetrieve),
}
_CATEGORIES = {
    FaultPlane.PROVISION: (ErrorCategory.PROVISIONING_FAILURE,),
    FaultPlane.INSTALL: (ErrorCategory.INSTALL_FAILURE, ErrorCategory.BOOT_TIMEOUT),
    FaultPlane.BOOT: (ErrorCategory.READINESS_FAILURE, ErrorCategory.BOOT_TIMEOUT),
    FaultPlane.CONNECT: (ErrorCategory.TRANSPORT_FAILURE,),
    FaultPlane.CONTROL: (ErrorCategory.CONTROL_FAILURE,),
    FaultPlane.RETRIEVE: (ErrorCategory.INFRASTRUCTURE_FAILURE,),
}


@dataclass
class Call:
    system: UUID
    run: UUID
    execution: UUID
    method: str
    invocation: ProviderInvocation

    def invoke(self, runtime: ProviderRuntime) -> object:
        system = self.system
        domain = SystemHandle(domain_name(system))
        profile = ProvisioningProfile.parse(_PROFILE)
        match self.method:
            case "provision":
                return runtime.provisioner.provision(system, profile)
            case "reprovision":
                return runtime.provisioner.reprovision(system, profile)
            case "install":
                runtime.installer.install(InstallRequest(system, self.run, "kernel", "quiet"))
            case "boot":
                runtime.booter.boot(system)
            case "gdbstub" | "drgn-live" as kind:
                return runtime.connector.open_transport(domain, kind)
            case _:
                return self._other(runtime, domain)

    def _other(self, runtime: ProviderRuntime, domain: SystemHandle) -> object:
        match self.method:
            case "power":
                runtime.controller.power(domain, PowerAction.OFF)
            case "diagnostic_sysrq":
                runtime.controller.diagnostic_sysrq(domain, "t")
            case "force_crash":
                runtime.controller.force_crash(domain)
            case "capture":
                return runtime.retriever.capture(
                    self.system, self.run, CaptureMethod.HOST_DUMP, execution_id=self.execution
                )
            case _:
                raise ValueError(f"unsupported fault request {self.method}")
        return None

    def verify_result(self, runtime: ProviderRuntime, store: ObjectStore, result: object) -> None:
        if self.method == "capture":
            self.verify_capture(store, result)
        elif self.method in ("provision", "reprovision"):
            assert result == domain_name(self.system)
        elif self.method in ("gdbstub", "drgn-live"):
            assert isinstance(result, str)
            assert TransportHandleData.decode(result).kind == self.method
            runtime.connector.close_transport(TransportHandle(result))
        else:
            assert result is None

    def verify_capture(self, store: ObjectStore, result: object) -> None:
        assert isinstance(result, CaptureOutput)
        keys = vmcore_keys("fault-inject", self.run, CaptureMethod.HOST_DUMP, self.execution)
        for key, stored, sensitivity in zip(
            keys,
            (result.raw, result.redacted),
            (Sensitivity.SENSITIVE, Sensitivity.REDACTED),
            strict=True,
        ):
            assert stored.key == key
            head = store.head(key)
            assert head and head.version_id and head.version_id == stored.version_id
            assert head.sensitivity == sensitivity
            assert head.metadata["vmcore-execution"] == str(self.execution)
            assert (
                store.get_artifact(key, head.etag, version_id=head.version_id).data
                == b"fault-inject-vmcore"
            )


@dataclass
class DelegateLog:
    calls: list[tuple[str, tuple[object, ...]]] = field(default_factory=list)
    results: list[object] = field(default_factory=list)

    def watch_all(self, stack: ExitStack) -> None:
        operations = {
            ("open_transport" if plane is FaultPlane.CONNECT else method): delegate
            for method, (plane, delegate) in METHODS.items()
        }
        for operation, delegate in operations.items():
            self.watch(stack, delegate, operation)

    def watch(self, stack: ExitStack, delegate: type, operation: str) -> None:
        original = getattr(delegate, operation)

        def invoke(instance: object, *args: Any, **kwargs: Any) -> object:
            bound = signature(original).bind(instance, *args, **kwargs)
            bound.apply_defaults()
            self.calls.append((operation, tuple(bound.arguments.values())[1:]))
            result = original(instance, *args, **kwargs)
            self.results.append(result)
            return result

        stack.enter_context(patch.object(delegate, operation, invoke))

    def verify(self, call: Call, result: object) -> None:
        name = domain_name(call.system)
        provision = (call.system, ProvisioningProfile.parse(_PROFILE), (), None, None)
        expected = {
            "provision": provision,
            "reprovision": provision,
            "install": (InstallRequest(call.system, call.run, "kernel", "quiet"),),
            "boot": (call.system, None),
            "open_transport": (name, call.method, None),
            "power": (name, PowerAction.OFF),
            "diagnostic_sysrq": (name, "t"),
            "force_crash": (name,),
            "capture": (call.system, call.run, CaptureMethod.HOST_DUMP, call.execution),
        }
        operation = "open_transport" if call.method in {"drgn-live", "gdbstub"} else call.method
        operations = [operation]
        if operation == "reprovision":
            operations.append("provision")
        assert self.calls == [(op, expected[op]) for op in operations], "wrong delegate calls"
        assert self.results == [result] * len(operations), "wrong delegate result"


class MutationLog(FaultInjectInventory):
    def __init__(self) -> None:
        super().__init__()
        self.changes: list[tuple[str, UUID | None]] = []

    def record(self, system_id: UUID, domain_name: str) -> None:
        super().record(system_id, domain_name)
        self.changes.append((domain_name, system_id))

    def forget(self, domain_name: str) -> None:
        super().forget(domain_name)
        self.changes.append((domain_name, None))

    def verify(self, call: Call, *, fault: bool) -> None:
        name = domain_name(call.system)
        expected: list[tuple[str, UUID | None]] = []
        if not fault and call.method == "reprovision":
            expected.append((name, None))
        if not fault and call.method in {"provision", "reprovision"}:
            expected.append((name, call.system))
        assert self.changes == expected, "wrong inventory changes"


def exercise(url: str, bucket: Bucket, method: str, *, fault: bool, latency_s: float = 0.0) -> None:
    if method not in METHODS:
        raise ValueError(f"unsupported fault request {method}")
    plane, _ = METHODS[method]
    caps = {
        "seed": 73,
        "fault_rate": {plane.value: float(fault)},
        "max_latency_s": {plane.value: latency_s},
    }
    store = bucket.open()
    inventory = MutationLog()
    resolver = ProviderResolver(
        {
            ResourceKind.FAULT_INJECT: build_runtime(
                store=store, inventory=inventory, invocation=ProviderInvocation.synchronous()
            )
        }
    )

    async def bind() -> tuple[Call, ProviderRuntime]:
        invocation = ProviderInvocation.synchronous()
        async with open_pool(url) as pool:
            system = await seed_system(pool)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE resources SET capabilities=capabilities || %s WHERE name='ownership'",
                    (Jsonb(caps),),
                )
                runtime = await resolver.runtime_for_system(conn, system, invocation=invocation)
        return Call(system, uuid4(), uuid4(), method, invocation), runtime

    call, runtime = asyncio.run(bind())
    _exercise_bound(call, runtime, store, inventory, caps=caps, fault=fault, latency_s=latency_s)


def _configure_probe(
    runtime: ProviderRuntime, delegates: DelegateLog, invocation: ProviderInvocation
) -> list[float]:
    slept: list[float] = []

    def sleep_s(delay: float) -> None:
        assert not delegates.calls, "delegate ran before latency"
        slept.append(delay)

    for port in (
        runtime.provisioner,
        runtime.installer,
        runtime.connector,
        runtime.controller,
        runtime.retriever,
    ):
        cast(Any, port)._sleep_s = sleep_s
        assert cast(Any, port)._invocation == invocation, "wrong bound invocation identity"
    return slept


def _expected_decision(
    system: UUID, plane: FaultPlane, *, attempt: int, fault: bool, latency_s: float
) -> FaultDecision:
    category = None
    if fault:
        category_draw = fault_for(
            seed=73, system_id=system, plane=plane, attempt=attempt, facet=FaultFacet.CATEGORY
        )
        categories = _CATEGORIES[plane]
        category = categories[int(category_draw * len(categories))]
    latency_draw = fault_for(
        seed=73, system_id=system, plane=plane, attempt=attempt, facet=FaultFacet.LATENCY
    )
    return FaultDecision(fail=fault, category=category, latency_s=latency_draw * latency_s)


def _exercise_bound(
    call: Call,
    runtime: ProviderRuntime,
    store: ObjectStore,
    inventory: MutationLog,
    *,
    caps: dict[str, Any],
    fault: bool,
    latency_s: float,
) -> None:
    method = call.method
    plane, _ = METHODS[method]
    name = domain_name(call.system)
    if method != "provision":
        inventory.record(call.system, name)
    inventory.changes.clear()
    power_handle: str | None = None
    if method == "power":
        hotplug = runtime.device_hotplug
        assert hotplug is not None
        spec = DeviceSpec(HotplugDeviceKind.NIC, "power-proof", network=None, size_gb=None)
        power_handle = hotplug.plug(name, spec).provider_handle
    attempt = call.invocation.attempt
    expected = _expected_decision(
        call.system, plane, attempt=attempt, fault=fault, latency_s=latency_s
    )
    draws: list[tuple[UUID, FaultPlane, int, int, float]] = []
    decision = FaultEngine.decide

    def observe(engine: FaultEngine, *, system_id: UUID, plane: FaultPlane, attempt: int):
        draws.append((system_id, plane, attempt, engine.seed, engine.fault_rate[plane]))
        return decision(engine, system_id=system_id, plane=plane, attempt=attempt)

    delegates = DelegateLog()
    slept = _configure_probe(runtime, delegates, call.invocation)
    category = None
    result = None
    try:
        with ExitStack() as stack:
            stack.enter_context(patch.object(FaultEngine, "decide", observe))
            delegates.watch_all(stack)
            result = call.invoke(runtime)
    except CategorizedError as exc:
        category = exc.category
    if fault:
        assert category is not None, f"silent fault: {method} returned normally"
        assert category == expected.category, "wrong seeded category"
        assert category in _CATEGORIES[plane]
        assert store.list_prefix("") == []
    else:
        assert category is None
        call.verify_result(runtime, store, result)
    inventory.verify(call, fault=fault)
    assert draws == [(call.system, plane, attempt, 73, float(fault))]
    assert slept == ([expected.latency_s] if expected.latency_s > 0.0 else []), (
        "wrong requested latency"
    )
    if method == "power":
        rebound = runtime.for_resource(
            "ownership", caps, invocation=ProviderInvocation.synchronous()
        ).device_hotplug
        assert rebound is not None and power_handle is not None
        assert (
            rebound.is_attached(name, "power-proof", power_handle, kind=HotplugDeviceKind.NIC)
            is fault
        )
    if fault:
        assert not delegates.calls, "delegate ran before fault"
    else:
        delegates.verify(call, result)
    assert inventory.system_id_of(name) == (
        None if fault and method == "provision" else call.system
    )
