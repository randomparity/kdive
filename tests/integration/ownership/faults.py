"""Observe real calls through the assembled ports, including otherwise empty delegates."""

import asyncio
from dataclasses import dataclass
from typing import Any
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
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.faulting.engine import FaultEngine, FaultPlane
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.connect import FaultInjectConnect
from kdive.providers.fault_inject.lifecycle.control import FaultInjectControl
from kdive.providers.fault_inject.lifecycle.install import FaultInjectInstall
from kdive.providers.fault_inject.lifecycle.provisioning import FaultInjectProvisioning, domain_name
from kdive.providers.fault_inject.retrieve import FaultInjectRetrieve
from kdive.providers.ports.handles import SystemHandle, TransportHandle
from kdive.providers.ports.lifecycle import InstallRequest, TransportHandleData
from kdive.providers.ports.retrieve import CaptureOutput
from kdive.store.objectstore import ObjectStore
from tests.integration.conftest import open_pool
from tests.integration.ownership.resources import Bucket, seed_system
from tests.mcp._seed import _PROFILE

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


@dataclass
class Call:
    system: UUID
    run: UUID
    execution: UUID
    method: str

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
                runtime.controller.power(domain, PowerAction.RESET)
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


def exercise(url: str, bucket: Bucket, method: str, *, fault: bool) -> None:
    if method not in METHODS:
        raise ValueError(f"unsupported fault request {method}")
    plane, delegate = METHODS[method]
    caps = {"seed": 73, "fault_rate": {plane.value: float(fault)}}
    store = bucket.open()
    inventory = MutationLog()
    resolver = ProviderResolver(
        {ResourceKind.FAULT_INJECT: build_runtime(store=store, inventory=inventory)}
    )

    async def bind() -> tuple[Call, ProviderRuntime]:
        async with open_pool(url) as pool:
            system = await seed_system(pool)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE resources SET capabilities=capabilities || %s WHERE name='ownership'",
                    (Jsonb(caps),),
                )
                runtime = await resolver.runtime_for_system(conn, system)
        return Call(system, uuid4(), uuid4(), method), runtime

    call, runtime = asyncio.run(bind())
    name = domain_name(call.system)
    if method != "provision":
        inventory.record(call.system, name)
    inventory.changes.clear()
    expected = FaultEngine.from_capabilities(caps).decide(
        system_id=call.system, plane=plane, attempt=1
    )
    draws: list[tuple[UUID, FaultPlane, int, int, float]] = []
    decision = FaultEngine.decide
    operation = "open_transport" if plane is FaultPlane.CONNECT else method
    delegate_method = getattr(delegate, operation)

    def observe(engine: FaultEngine, *, system_id: UUID, plane: FaultPlane, attempt: int):
        draws.append((system_id, plane, attempt, engine.seed, engine.fault_rate[plane]))
        return decision(engine, system_id=system_id, plane=plane, attempt=attempt)

    def invoke(instance: object, target: Any, *args: Any, **kwargs: Any) -> Any:
        effects.append(target.system_id if isinstance(target, InstallRequest) else target)
        return delegate_method(instance, target, *args, **kwargs)

    effects: list[object] = []
    category = None
    result = None
    try:
        with (
            patch.object(FaultEngine, "decide", observe),
            patch.object(delegate, operation, invoke),
        ):
            result = call.invoke(runtime)
    except CategorizedError as exc:
        category = exc.category
    if fault:
        assert category is not None, f"silent fault: {method} returned normally"
        assert category == expected.category
        assert not effects
        assert (
            category
            in {
                FaultPlane.PROVISION: {ErrorCategory.PROVISIONING_FAILURE},
                FaultPlane.INSTALL: {ErrorCategory.INSTALL_FAILURE, ErrorCategory.BOOT_TIMEOUT},
                FaultPlane.BOOT: {ErrorCategory.READINESS_FAILURE, ErrorCategory.BOOT_TIMEOUT},
                FaultPlane.CONNECT: {ErrorCategory.TRANSPORT_FAILURE},
                FaultPlane.CONTROL: {ErrorCategory.CONTROL_FAILURE},
                FaultPlane.RETRIEVE: {ErrorCategory.INFRASTRUCTURE_FAILURE},
            }[plane]
        )
        assert store.list_prefix("") == []
        assert draws == [(call.system, plane, 1, 73, 1.0)]
    else:
        assert category is None
        call.verify_result(runtime, store, result)
        target = name if plane in (FaultPlane.CONTROL, FaultPlane.CONNECT) else call.system
        assert effects == [target], "wrong or missing delegate"
    inventory.verify(call, fault=fault)
    assert inventory.system_id_of(name) == (
        None if fault and method == "provision" else call.system
    )
