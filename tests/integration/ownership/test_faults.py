"""Ordinary controls for the assembled Resource-bound runtime."""

import pytest

from tests.integration.ownership.faults import exercise
from tests.integration.ownership.resources import Bucket

WIRED = ("provision", "reprovision", "install", "boot")
MISSING = ("gdbstub", "drgn-live", "power", "diagnostic_sysrq", "force_crash", "capture")


@pytest.mark.parametrize("method", WIRED + MISSING)
def test_success(migrated_url: str, bucket: Bucket, method: str) -> None:
    exercise(migrated_url, bucket, method, fault=False)


@pytest.mark.parametrize("method", WIRED)
def test_pre_effect_failure(migrated_url: str, bucket: Bucket, method: str) -> None:
    exercise(migrated_url, bucket, method, fault=True)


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
