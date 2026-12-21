"""Ordinary controls for the assembled Resource-bound runtime."""

import pytest

from tests.integration.ownership.faults import MISSING, exercise
from tests.integration.ownership.resources import Bucket

WIRED = ("provision", "reprovision", "install", "boot")


@pytest.mark.parametrize("method", WIRED + MISSING)
def test_success(migrated_url: str, bucket: Bucket, method: str) -> None:
    exercise(migrated_url, bucket, method, fault=False)


@pytest.mark.parametrize("method", WIRED + MISSING)
def test_pre_effect_failure(migrated_url: str, bucket: Bucket, method: str) -> None:
    exercise(migrated_url, bucket, method, fault=True)


@pytest.mark.parametrize("method", WIRED + MISSING)
@pytest.mark.parametrize("fault", [False, True])
def test_latency(migrated_url: str, bucket: Bucket, method: str, fault: bool) -> None:
    exercise(migrated_url, bucket, method, fault=fault, latency_s=3.0)


def test_unsupported(migrated_url: str, bucket: Bucket) -> None:
    with pytest.raises(ValueError, match="unsupported"):
        exercise(migrated_url, bucket, "unknown", fault=True)


def test_silent_success_rejected(
    migrated_url: str, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kdive.providers.fault_inject.faulting.engine import FaultDecision, FaultEngine

    monkeypatch.setattr(FaultEngine, "decide", lambda *a, **kw: FaultDecision(False, None, 0.0))
    with pytest.raises(AssertionError, match="silent fault: provision"):
        exercise(migrated_url, bucket, "provision", fault=True)


@pytest.mark.parametrize("fault", [True, False])
def test_replacement_effects(
    migrated_url: str, bucket: Bucket, monkeypatch: pytest.MonkeyPatch, fault: bool
) -> None:
    from uuid import UUID

    from kdive.profiles.provisioning import ProvisioningProfile
    from kdive.providers.fault_inject.lifecycle.faulted import FaultedProvisioning
    from kdive.providers.fault_inject.lifecycle.provisioning import (
        FaultInjectProvisioning,
        domain_name,
    )

    reprovision = FaultedProvisioning.reprovision

    def early_create(
        provider: FaultedProvisioning, system: UUID, profile: ProvisioningProfile
    ) -> str:
        provider._inner.provision(system, profile)
        return reprovision(provider, system, profile)

    if fault:
        monkeypatch.setattr(FaultedProvisioning, "reprovision", early_create)
    else:
        monkeypatch.setattr(
            FaultInjectProvisioning,
            "reprovision",
            lambda self, system, *a, **kw: domain_name(system),
        )
    with pytest.raises(AssertionError, match="inventory changes"):
        exercise(migrated_url, bucket, "reprovision", fault=fault)


@pytest.mark.parametrize("method", ["install", "power", "gdbstub"])
def test_wrong_delegation(
    migrated_url: str, bucket: Bucket, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    from kdive.domain.operations.jobs import PowerAction
    from kdive.providers.core.runtime import ProviderRuntime
    from kdive.providers.fault_inject.lifecycle.faulted import FaultedInstall
    from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
    from kdive.providers.ports.handles import SystemHandle
    from kdive.providers.ports.lifecycle import InstallRequest, TransportHandleData
    from tests.integration.ownership.faults import Call

    invoke = Call.invoke
    install = FaultedInstall.install

    def early_boot(provider: FaultedInstall, request: InstallRequest) -> None:
        provider._inner.boot(request.system_id)
        install(provider, request)

    def substitute(call: Call, runtime: ProviderRuntime) -> object:
        if method == "power":
            runtime.controller.power(SystemHandle(domain_name(call.system)), PowerAction.CYCLE)
            return None
        result = invoke(call, runtime)
        if method == "gdbstub":
            return TransportHandleData("gdbstub", "127.0.0.1", 1).encode()
        return result

    monkeypatch.setattr(FaultedInstall, "install", early_boot)
    monkeypatch.setattr(Call, "invoke", substitute)
    with pytest.raises(AssertionError, match="delegate"):
        exercise(migrated_url, bucket, method, fault=method == "install")


def test_private_arguments(request: pytest.FixtureRequest) -> None:
    from uuid import uuid4

    migrated_url = request.getfixturevalue("migrated_url")
    endpoint_settings = request.getfixturevalue("endpoint_settings")
    marker = uuid4().hex
    url = type(migrated_url)(marker)
    endpoint, access, secret = endpoint_settings
    settings = type(endpoint)(marker), type(access)(marker), type(secret)(marker)
    with pytest.raises(ValueError, match="unsupported") as failure:
        exercise(url, Bucket("test", settings), "unknown", fault=True)
    report = str(failure.getrepr(style="long", funcargs=True))
    assert "unsupported fault request" in report
    assert marker not in report
    assert marker not in repr(settings)


def test_zero_delay_sleep_rejected(
    migrated_url: str, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kdive.providers.fault_inject.lifecycle.faulted import FaultedConnect
    from kdive.providers.ports.handles import SystemHandle, TransportHandle
    from kdive.providers.ports.lifecycle import DebugTransportKind

    open_transport = FaultedConnect.open_transport

    def sleep_zero(
        provider: FaultedConnect,
        system: SystemHandle,
        kind: DebugTransportKind,
        *,
        ssh_forward_port: int | None = None,
    ) -> TransportHandle:
        provider._sleep_s(0.0)
        return open_transport(provider, system, kind, ssh_forward_port=ssh_forward_port)

    monkeypatch.setattr(FaultedConnect, "open_transport", sleep_zero)
    with pytest.raises(AssertionError, match="wrong requested latency"):
        exercise(migrated_url, bucket, "gdbstub", fault=False)


@pytest.mark.parametrize(
    ("method", "violation", "message"),
    [
        ("power", "latency", "wrong requested latency"),
        ("boot", "category", "wrong seeded category"),
    ],
)
def test_seeded_oracle_rejects_mutated_decision(
    migrated_url: str,
    bucket: Bucket,
    monkeypatch: pytest.MonkeyPatch,
    *,
    method: str,
    violation: str,
    message: str,
) -> None:
    from dataclasses import replace
    from uuid import UUID

    from kdive.domain.errors import ErrorCategory
    from kdive.providers.fault_inject.faulting.engine import FaultDecision, FaultEngine, FaultPlane

    decide = FaultEngine.decide

    def altered(
        engine: FaultEngine, *, system_id: UUID, plane: FaultPlane, attempt: int
    ) -> FaultDecision:
        decision = decide(engine, system_id=system_id, plane=plane, attempt=attempt)
        if violation == "latency" and plane is FaultPlane.CONTROL:
            return replace(decision, latency_s=0.0 if decision.latency_s else 1.0)
        if violation == "category" and plane is FaultPlane.BOOT:
            category = (
                ErrorCategory.READINESS_FAILURE
                if decision.category is ErrorCategory.BOOT_TIMEOUT
                else ErrorCategory.BOOT_TIMEOUT
            )
            return replace(decision, category=category)
        return decision

    monkeypatch.setattr(FaultEngine, "decide", altered)
    with pytest.raises(AssertionError, match=message):
        exercise(migrated_url, bucket, method, fault=True, latency_s=3.0)
