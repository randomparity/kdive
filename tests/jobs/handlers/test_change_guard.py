"""A change that could not be recovered is refused before it starts (#3940)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from kdive.domain.capacity.state import RunState, SystemState
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import JobKind
from kdive.jobs.handlers import change_guard, systems
from kdive.jobs.handlers.artifacts import vmcore
from kdive.jobs.handlers.change_guard import PROVED_ON_FAKE, FakeCase
from kdive.jobs.handlers.control import control, diagnostic_sysrq
from kdive.jobs.handlers.runs import boot, install
from kdive.jobs.payloads import (
    ActivePayloadModel,
    AuthorizeSshKeyPayload,
    Authorizing,
    BootPayload,
    CaptureVmcorePayload,
    InstallPayload,
    PowerPayload,
    ReprovisionPayload,
    SysRqPayload,
    SystemPayload,
    TeardownPayload,
)
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import ChangeRecovery, ProviderRuntime
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from tests.mcp.systems_support import TEST_PROFILE_POLICY, provisioning_profile
from tests.reconciler.conftest import seed_run, seed_system
from tests.support.worker_fence import enqueue_and_claim, run_claimed

_LOCAL = ChangeRecovery("qemu:///system", lambda _exc: False)
_OPERATIONS = pytest.mark.parametrize("operation", list(PROVED_ON_FAKE))
# A key change asks nothing of the provider, so how that would recover does not matter to it.
_PROVIDER_CALLS = pytest.mark.parametrize(
    "operation", [kind for kind in PROVED_ON_FAKE if kind is not JobKind.AUTHORIZE_SSH_KEY]
)

_JOBS: dict[JobKind, tuple[SystemState, Callable[..., ActivePayloadModel], dict[str, Any]]] = {
    JobKind.PROVISION: (SystemState.PROVISIONING, SystemPayload, {}),
    JobKind.TEARDOWN: (SystemState.READY, TeardownPayload, {}),
    JobKind.REPROVISION: (
        SystemState.REPROVISIONING,
        ReprovisionPayload,
        {"profile_digest": "d"},
    ),
    JobKind.AUTHORIZE_SSH_KEY: (SystemState.READY, AuthorizeSshKeyPayload, {"public_key": "k"}),
    JobKind.INSTALL: (SystemState.READY, InstallPayload, {}),
    JobKind.BOOT: (SystemState.READY, BootPayload, {}),
    JobKind.POWER: (SystemState.READY, PowerPayload, {"action": "off"}),
    JobKind.FORCE_CRASH: (SystemState.READY, SystemPayload, {}),
    JobKind.DIAGNOSTIC_SYSRQ: (SystemState.READY, SysRqPayload, {"command": "show_memory"}),
    JobKind.CAPTURE_VMCORE: (
        SystemState.CRASHED,
        CaptureVmcorePayload,
        {"method": CaptureMethod.KDUMP},
    ),
}

_OF_A_RUN = {JobKind.INSTALL: install, JobKind.BOOT: boot, JobKind.CAPTURE_VMCORE: vmcore}
_MODULES = {
    **_OF_A_RUN,
    JobKind.POWER: control,
    JobKind.FORCE_CRASH: control,
    JobKind.DIAGNOSTIC_SYSRQ: diagnostic_sysrq,
}


class _NoProvider(FaultInjectInventory):
    def record(self, system_id: Any, domain_name: str) -> None:
        raise AssertionError("a refused provision reached the provider")

    def forget(self, domain_name: str) -> None:
        raise AssertionError("a refused teardown reached the provider")


def _runtime(recovery: ChangeRecovery | None) -> ProviderRuntime:
    runtime = build_runtime(inventory=_NoProvider(), invocation=ProviderInvocation.synchronous())
    return replace(
        runtime, binding=None, change_recovery=recovery, profile_policy=TEST_PROFILE_POLICY
    )


def _refusal(
    url: str,
    worker_dsn: str,
    operation: JobKind,
    kind: ResourceKind,
    recovery: ChangeRecovery | None,
    *,
    boot_id: bool = True,
    profile: dict[str, Any] | None = None,
) -> CategorizedError:
    """Run the operation's job as a worker and return why it was refused."""

    async def run() -> CategorizedError:
        async with (
            await AsyncConnection.connect(url, autocommit=True) as owner,
            await AsyncConnection.connect(worker_dsn, autocommit=True) as worker,
        ):
            state, payload, fields = _JOBS[operation]
            system = await seed_system(owner, system_state=state)
            await owner.execute("UPDATE resources SET kind = %s", (kind.value,))
            if profile is not None:
                await owner.execute(
                    "UPDATE systems SET provisioning_profile = %s", (Jsonb(profile),)
                )
            target = {"system_id": str(system)}
            if operation in _OF_A_RUN:
                run = await seed_run(owner, system, run_state=RunState.SUCCEEDED)
                await owner.execute("UPDATE runs SET kernel_ref = 'kernel'")
                await owner.execute(
                    "UPDATE systems SET provisioning_profile = %s", (Jsonb(provisioning_profile()),)
                )
                target = {"run_id": str(run)}
            job = await enqueue_and_claim(
                owner,
                operation,
                payload(**target, **fields),
                Authorizing(principal="alice", agent_session=None, project="proj"),
                f"{system}:{operation.value}",
            )
            if not boot_id:
                await owner.execute(
                    "UPDATE worker_incarnations SET authority_kind = 'docker', "
                    "authority_binding = authority_binding - 'boot_id'"
                )
            module = _MODULES.get(operation, systems)
            name = operation.value.removesuffix("_vmcore")
            handler: Callable[..., Any] = getattr(module, f"{name}_handler")
            stores = operation in (
                JobKind.TEARDOWN,
                JobKind.BOOT,
                JobKind.DIAGNOSTIC_SYSRQ,
                JobKind.CAPTURE_VMCORE,
            )
            ports = {"artifact_store": object()} if stores else {}
            resolver = ProviderResolver({kind: _runtime(recovery)})
            with pytest.raises(CategorizedError) as refused:
                await run_claimed(handler, worker, job, resolver=resolver, **ports)
            row = await (
                await owner.execute("SELECT s.state, (SELECT count(*) FROM effects) FROM systems s")
            ).fetchone()
            assert row == (state.value, 0), "a refused operation left a trace"
            return refused.value

    return asyncio.run(run())


@pytest.fixture
def worker_dsn(authority_role_dsns: Callable[[str], str]) -> str:
    return authority_role_dsns("kdive_worker")


def _expect(error: CategorizedError, reason: str) -> None:
    assert (error.category, error.terminal) == (ErrorCategory.CONFIGURATION_ERROR, True)
    assert error.details["reason"] == reason


@_OPERATIONS
@pytest.mark.parametrize("missing", list(FakeCase))
def test_a_real_provider_waits_for_every_case_on_the_fake(
    migrated_url: str,
    worker_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
    operation: JobKind,
    missing: FakeCase,
) -> None:
    proved = {operation: frozenset(FakeCase) - {missing}}
    monkeypatch.setattr(change_guard, "PROVED_ON_FAKE", proved)
    error = _refusal(migrated_url, worker_dsn, operation, ResourceKind.LOCAL_LIBVIRT, _LOCAL)
    _expect(error, "operation_not_proved_on_fake")
    assert missing.value in str(error)


@_OPERATIONS
def test_an_operation_that_claims_no_case_is_refused(
    migrated_url: str,
    worker_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
    operation: JobKind,
) -> None:
    monkeypatch.setattr(change_guard, "PROVED_ON_FAKE", {})
    error = _refusal(migrated_url, worker_dsn, operation, ResourceKind.LOCAL_LIBVIRT, _LOCAL)
    _expect(error, "operation_not_proved_on_fake")


@_PROVIDER_CALLS
@pytest.mark.parametrize("kind", [ResourceKind.LOCAL_LIBVIRT, ResourceKind.REMOTE_LIBVIRT])
@pytest.mark.usefixtures("switched_off_features_on")
def test_a_provider_on_another_host_is_refused(
    migrated_url: str, worker_dsn: str, operation: JobKind, kind: ResourceKind
) -> None:
    error = _refusal(migrated_url, worker_dsn, operation, kind, None)
    _expect(error, "provider_change_not_recoverable")


_BUILDS = pytest.mark.parametrize("operation", [JobKind.PROVISION, JobKind.REPROVISION])


@_BUILDS
def test_a_queued_build_on_a_remote_host_is_refused_as_switched_off(
    migrated_url: str, worker_dsn: str, operation: JobKind
) -> None:
    error = _refusal(migrated_url, worker_dsn, operation, ResourceKind.REMOTE_LIBVIRT, None)
    assert error.details["capability"] == "provision"


@_BUILDS
@pytest.mark.parametrize("fadump", [True, False])
def test_a_queued_build_of_a_ppc64le_fadump_system_is_refused(
    migrated_url: str, worker_dsn: str, operation: JobKind, fadump: bool
) -> None:
    profile = provisioning_profile()
    profile["arch"] = "ppc64le"
    section = profile["provider"]["local-libvirt"]
    section["crashkernel"] = "512M"
    section["debug"] = {"fadump": fadump}

    error = _refusal(
        migrated_url,
        worker_dsn,
        operation,
        ResourceKind.LOCAL_LIBVIRT,
        None,
        profile=profile,
    )

    # Without fadump the build passes the switch-off and reaches the change guard.
    if fadump:
        assert error.details["capability"] == "fadump"
    else:
        _expect(error, "provider_change_not_recoverable")


@_PROVIDER_CALLS
def test_a_local_worker_without_a_boot_id_is_refused(
    migrated_url: str, worker_dsn: str, operation: JobKind
) -> None:
    error = _refusal(
        migrated_url, worker_dsn, operation, ResourceKind.LOCAL_LIBVIRT, _LOCAL, boot_id=False
    )
    _expect(error, "worker_boot_id_missing")
    assert "has no recorded boot ID" in str(error)
    assert "This attempt did not touch the guest" in str(error)
