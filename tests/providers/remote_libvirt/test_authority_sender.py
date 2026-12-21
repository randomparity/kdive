"""Worker authority borrowing and Resource routing contracts (ADR-0606)."""

from __future__ import annotations

import asyncio
import inspect
import json
import ssl
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from pydantic import SecretStr

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.external_boot_values import (
    ExternalBootActivationBinding,
    ExternalBootPreparationObservation,
    OpaqueProviderRef,
)
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.external_boot_authority import protocol, transport
from kdive.providers.external_boot_authority.device_identity import (
    DeviceIdentityInodeV1,
    DeviceIdentityRequestV1,
)
from kdive.providers.external_boot_authority.module_protocol import (
    RemoteModuleLifecycleRequestV1,
    RemoteModuleLifecycleResponseV1,
    RemoteModulePreparationBeginRequestV1,
    RemoteModulePreparationBeginResponseV1,
    RemoteModuleTerminalPreparationResponseV1,
    RemoteModuleVolumePreparationRequestV1,
)
from kdive.providers.external_boot_authority.module_volume_sweep import (
    ModuleVolumeSweepRequestV1,
    ModuleVolumeSweepResponseV1,
)
from kdive.providers.external_boot_authority.network_client import _AuthorityNetworkTransport
from kdive.providers.external_boot_authority.protocol import (
    AuthenticatedPeer,
    AuthorityObservationV1,
    AuthorityPreparationMutationRequestV1,
    AuthorityPreparationResponseV1,
)
from kdive.providers.remote_libvirt import composition
from kdive.providers.remote_libvirt.config import (
    RemoteAuthorityBinding,
    RemoteLibvirtConfig,
    TlsCertRefs,
)
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.security.secrets.secrets import FileRefBackend
from tests.providers.remote_libvirt.fakes import FakeControlConn, FakeDomain, FakeStoragePool
from tests.support.external_boot_plan import external_boot_materialization, external_boot_plan

pytestmark = pytest.mark.anyio


def _sender(backend: object, borrow: object):
    from kdive.jobs.authority_sender import AuthorityRequestSender

    return AuthorityRequestSender(
        lambda: cast(_AuthorityNetworkTransport, backend), cast(Callable[[], SecretStr], borrow)
    )


def _preparation_request() -> AuthorityPreparationMutationRequestV1:
    system_id, activation_id, run_id = uuid4(), uuid4(), uuid4()
    plan = external_boot_plan(system_id, run_id)
    return AuthorityPreparationMutationRequestV1(
        authority_id=uuid4(),
        generation=1,
        system_id=system_id,
        activation_id=activation_id,
        run_id=run_id,
        plan_identity=plan.identity,
        purpose="activate",
        operation="materialize",
        provider_kind="local-libvirt",
        authority_instance="authority-a",
        operation_identity="materialize-a",
        operation_digest="sha256:" + "a" * 64,
        attempt_id=uuid4(),
        expected_source_identity="sha256:" + "b" * 64,
        intended_target_identity="sha256:" + "c" * 64,
        recovery_objects=(),
        plan=plan,
    )


def _preparation_response(
    request: AuthorityPreparationMutationRequestV1,
) -> AuthorityPreparationResponseV1:
    materialization = external_boot_materialization(request.plan)
    receipt = ExternalBootPreparationObservation(
        state="materialized",
        binding=ExternalBootActivationBinding(
            system_id=str(request.system_id),
            activation_id=str(request.activation_id),
            run_id=str(request.run_id),
        ),
        plan_identity=request.plan_identity,
        authority=OpaqueProviderRef(ref="authority/preparation"),
        operation_identity=request.operation_identity,
        materialization=materialization,
    )
    return AuthorityPreparationResponseV1(
        observation=AuthorityObservationV1(
            observation_id=uuid4(), category="target", composite_state=receipt.identity
        ),
        receipt=receipt,
        journal_sequence=1,
        journal_digest="sha256:" + "d" * 64,
    )


async def test_sender_uses_typed_identity_operation_and_rejects_malformed_success() -> None:
    class IdentityService:
        async def resolve(self, request: DeviceIdentityRequestV1) -> DeviceIdentityInodeV1:
            assert request.path == "/disk"
            return DeviceIdentityInodeV1(primary=3, secondary=4)

    class Backend:
        malformed = False

        async def _request_frame(self, envelope: bytes, *, deadline: float) -> bytes:
            assert deadline == 123.0
            if self.malformed:
                return b'{"status":"ok","value":{"kind":"inode"}}'

            async def authenticate(_value: SecretStr) -> AuthenticatedPeer:
                return AuthenticatedPeer("worker")

            return await transport._dispatch(envelope, authenticate, None, IdentityService())

    backend = Backend()
    sender = _sender(backend, lambda: SecretStr("credential"))
    assert await sender.resolve_device_identity(
        DeviceIdentityRequestV1(path="/disk"), deadline=123.0
    ) == DeviceIdentityInodeV1(primary=3, secondary=4)
    backend.malformed = True
    with pytest.raises(CategorizedError, match="remote device identity is invalid") as caught:
        await sender.resolve_device_identity(DeviceIdentityRequestV1(path="/disk"), deadline=123.0)
    assert caught.value.category is ErrorCategory.CONFLICT


async def test_sender_encodes_preparation_request_and_requires_closed_response() -> None:
    request = _preparation_request()
    response = _preparation_response(request)

    class Backend:
        malformed = False

        async def _request_frame(self, envelope: bytes, *, deadline: float) -> bytes:
            assert deadline == 123.0
            decoded = json.loads(envelope)
            assert decoded["operation"] == "execute-preparation"
            assert decoded["request"]["attempt_id"] == str(request.attempt_id)
            if self.malformed:
                return b'{"status":"ok","value":{"schema":"wrong"}}'
            return json.dumps(
                {"status": "ok", "value": response.model_dump(mode="json", by_alias=True)},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()

    backend = Backend()
    sender = _sender(backend, lambda: SecretStr("preparation-incarnation"))
    assert await sender.execute_preparation(request, deadline=123.0) == response
    backend.malformed = True
    with pytest.raises(CategorizedError, match="^authority: invalid-response$") as caught:
        await sender.execute_preparation(request, deadline=123.0)
    assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE


async def test_sender_dispatches_remote_module_preparation_as_a_closed_operation() -> None:
    from kdive.providers.ports.module_operation import ModulePreparationRequest
    from kdive.providers.remote_libvirt.authority_client import (
        RemoteModuleAuthorityAdapter,
        module_completion,
        module_operation,
    )
    from tests.providers.remote_libvirt.authority_module_support import (
        _remote_preparation_request,
        _terminal_response,
    )

    remote_request = _remote_preparation_request()
    authority = remote_request.authority
    response = _terminal_response(remote_request)
    expected_envelope = json.dumps(
        {
            "operation": "execute-remote-module-preparation",
            "credential": "remote-module-incarnation",
            "request": remote_request.model_dump(mode="json", by_alias=True),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()

    class ModuleService:
        failed = False
        refused = False

        async def open_remote_module_attempt(
            self,
            peer: AuthenticatedPeer,
            begin: RemoteModulePreparationBeginRequestV1,
        ) -> RemoteModulePreparationBeginResponseV1:
            raise AssertionError(f"unexpected begin request from {peer}: {begin!r}")

        async def execute_remote_module_preparation(
            self, peer: AuthenticatedPeer, remote: RemoteModuleVolumePreparationRequestV1
        ) -> RemoteModuleTerminalPreparationResponseV1:
            assert peer == AuthenticatedPeer("worker")
            assert remote == remote_request
            if self.refused:
                raise CategorizedError(
                    "private provider refusal",
                    category=ErrorCategory.CONFLICT,
                    details={"completion": "refused-before-mutation"},
                )
            if self.failed:
                raise CategorizedError(
                    "private provider failure",
                    category=ErrorCategory.CONFLICT,
                    details={"completion": "failed-after-mutation"},
                )
            return response

        async def execute_remote_module_lifecycle(
            self, peer: AuthenticatedPeer, remote: RemoteModuleLifecycleRequestV1
        ) -> RemoteModuleLifecycleResponseV1:
            raise AssertionError(f"unexpected lifecycle request from {peer}: {remote!r}")

    class Backend:
        async def _request_frame(self, envelope: bytes, *, deadline: float) -> bytes:
            assert deadline == 123.0

            async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
                return AuthenticatedPeer("worker")

            assert envelope == expected_envelope
            return await transport._dispatch(
                envelope, authenticate, None, remote_module_service=ModuleService()
            )

    sender = _sender(Backend(), lambda: SecretStr("remote-module-incarnation"))
    adapter = RemoteModuleAuthorityAdapter(sender)
    neutral_request = ModulePreparationRequest(
        authority, module_operation(remote_request.operation)
    )
    assert await adapter.execute_remote_module_preparation(neutral_request, deadline=123.0) == (
        module_completion(remote_request.operation, response)
    )
    ModuleService.refused = True
    with pytest.raises(CategorizedError, match="remote-module-refused") as refused:
        await adapter.execute_remote_module_preparation(neutral_request, deadline=123.0)
    assert refused.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert refused.value.details == {"completion": "refused-before-mutation"}
    ModuleService.refused = False
    ModuleService.failed = True
    with pytest.raises(CategorizedError, match="remote-module-failed") as failed:
        await adapter.execute_remote_module_preparation(neutral_request, deadline=123.0)
    assert failed.value.category is ErrorCategory.CONFLICT
    assert failed.value.details == {"completion": "failed-after-mutation"}


async def test_sender_borrows_only_while_encoding_and_authenticates_active_incarnation() -> None:
    owner = SimpleNamespace(incarnation_credential=SecretStr("active-test-incarnation"))
    borrowed: list[SecretStr] = []

    def borrow() -> SecretStr:
        borrowed.append(owner.incarnation_credential)
        return owner.incarnation_credential

    async def authenticate(value: SecretStr) -> AuthenticatedPeer:
        if value.get_secret_value() != "active-test-incarnation":
            raise ValueError("private authentication detail")
        return AuthenticatedPeer("worker-a")

    class Backend:
        async def _request_frame(self, envelope: bytes, *, deadline: float) -> bytes:
            assert deadline == 123.0
            return await transport._dispatch(envelope, authenticate, None)

    sender = _sender(Backend(), borrow)
    assert borrowed == []
    assert await sender.health(deadline=123.0) == protocol.AuthorityHealthAcknowledgementV1()
    assert borrowed == [owner.incarnation_credential]
    owner.incarnation_credential = SecretStr("inactive-test-incarnation")
    with pytest.raises(CategorizedError, match="authority: unauthenticated") as caught:
        await sender.health(deadline=123.0)
    assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert borrowed[-1] is owner.incarnation_credential
    assert {name for name in dir(sender) if not name.startswith("_")} == {
        "observe_stranded_activation",
        "health",
        "acknowledge_takeover",
        "acknowledge_system_takeover",
        "execute_mutation",
        "execute_system_operation",
        "execute_preparation",
        "execute_teardown",
        "execute_conflict_resolution",
        "observe_authority",
        "observe_running",
        "resolve_device_identity",
        "sweep_module_volumes",
        "resolve_recovery_orphan",
    }
    assert all(not isinstance(getattr(sender, slot), SecretStr) for slot in sender.__slots__)


async def test_cancellation_retains_no_method_local_secret_or_copied_credential() -> None:
    started = asyncio.Event()
    owner = SimpleNamespace(incarnation_credential=SecretStr("cancellation-test-incarnation"))

    class Backend:
        async def _request_frame(self, envelope: bytes, *, deadline: float) -> bytes:
            started.set()
            await asyncio.Event().wait()
            return b""

    sender = _sender(Backend(), lambda: owner.incarnation_credential)
    task = asyncio.create_task(sender.health(deadline=123.0))
    await started.wait()
    coroutine = task.get_coro()
    while coroutine is not None:
        frame = getattr(coroutine, "cr_frame", None)
        if frame is not None:
            assert all(not isinstance(value, SecretStr) for value in frame.f_locals.values())
            assert owner.incarnation_credential.get_secret_value() not in [
                value for value in frame.f_locals.values() if isinstance(value, str)
            ]
        coroutine = getattr(coroutine, "cr_await", None)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert all(not isinstance(getattr(sender, slot), SecretStr) for slot in sender.__slots__)


@pytest.mark.parametrize(
    "payload",
    [
        b"not-json",
        b"[]",
        b'{"status":"ok","value":{},"address":"private"}',
        b'{"status":"error","category":"private-peer-detail"}',
        b'{"status":"ok","value":{"schema":"wrong"}}',
    ],
)
async def test_sender_rejects_malformed_response_without_peer_text(payload: bytes) -> None:
    class Backend:
        async def _request_frame(self, envelope: bytes, *, deadline: float) -> bytes:
            return payload

    sender = _sender(Backend(), lambda: SecretStr("response-test-incarnation"))
    with pytest.raises(CategorizedError, match="^authority: invalid-response$") as caught:
        await sender.health(deadline=123.0)
    assert caught.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert caught.value.details == {}


def test_resource_rebinding_selects_its_own_closed_route(monkeypatch: pytest.MonkeyPatch) -> None:
    configs = {
        name: RemoteLibvirtConfig(
            uri="qemu+tls://example.invalid/system",
            cert_refs=TlsCertRefs("cert", "key", "ca"),
            concurrent_allocation_cap=1,
            authority=RemoteAuthorityBinding(name, address, 9443, "ca", "cert", "key"),
        )
        for name, address in (("resource-a", "192.0.2.1"), ("resource-b", "192.0.2.2"))
    }
    selected = []

    def factory(binding):
        selected.append(binding)
        return SimpleNamespace(health=None)

    monkeypatch.setattr(composition, "remote_config_for_resource", configs.__getitem__)
    runtime = composition.build_runtime(
        secret_registry=SecretRegistry(), authority_sender_factory=factory
    )
    assert runtime.authority is None
    first = runtime.for_resource("resource-a", invocation=ProviderInvocation.synchronous())
    second = runtime.for_resource("resource-b", invocation=ProviderInvocation.synchronous())
    assert first.authority is not second.authority
    assert first.authority is not None and second.authority is not None
    assert first.authority.authority_instance == "resource-a"
    assert second.authority.authority_instance == "resource-b"
    assert first.authority.sender is not second.authority.sender
    assert selected == [configs["resource-a"].authority, configs["resource-b"].authority]
    configs["resource-a"] = replace(configs["resource-a"], authority=None)
    assert (
        runtime.for_resource("resource-a", invocation=ProviderInvocation.synchronous()).authority
        is None
    )
    server = composition.build_runtime(secret_registry=SecretRegistry()).for_resource(
        "resource-b", invocation=ProviderInvocation.synchronous()
    )
    assert server.authority is not None
    assert server.authority.authority_instance == "resource-b"
    assert server.authority.sender is None


@pytest.mark.parametrize("material", ["missing", "malformed"])
async def test_authority_material_failure_does_not_block_rebinding_power_or_teardown(
    material: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kdive.domain.operations.jobs import PowerAction
    from kdive.jobs.assembly import authority_sender_factory
    from kdive.providers.remote_libvirt.connection import transport as libvirt_transport
    from kdive.providers.remote_libvirt.diagnostics.authority import AuthorityReadinessCheck
    from kdive.providers.remote_libvirt.lifecycle import control

    registry = SecretRegistry()
    backend = FileRefBackend(tmp_path, registry)
    config = RemoteLibvirtConfig(
        uri="qemu+tls://example.invalid/system",
        cert_refs=TlsCertRefs("libvirt-cert", "libvirt-key", "libvirt-ca"),
        concurrent_allocation_cap=1,
        authority=RemoteAuthorityBinding("authority-a", "192.0.2.1", 9443, "ca", "cert", "key"),
    )
    if material == "malformed":
        for name in ("ca", "cert", "key"):
            (tmp_path / name).write_text("private-malformed-material")
    monkeypatch.setattr(composition, "remote_config_for_resource", lambda _: config)

    class Domain(FakeDomain):
        def XMLDesc(self, flags: int = 0) -> str:  # noqa: N802 - libvirt binding name
            return "<domain/>"

        def undefine(self) -> int:
            self.calls.append("undefine")
            return 0

    domain = Domain("kdive-test")

    class Connection(FakeControlConn):
        def storagePoolLookupByName(self, name: str):  # noqa: N802 - libvirt binding name
            return FakeStoragePool()

    def connection(selected, *_args, **_kwargs):
        assert selected is config
        return nullcontext(Connection({domain.name(): domain}))

    monkeypatch.setattr(control, "remote_connection", connection)
    monkeypatch.setattr(libvirt_transport, "remote_connection", connection)
    runtime = composition.build_runtime(
        secret_registry=registry,
        authority_sender_factory=authority_sender_factory(
            backend, lambda: SecretStr("lifecycle-test-incarnation")
        ),
    ).for_resource("resource-a", invocation=ProviderInvocation.synchronous())
    runtime.controller.power(domain.name(), PowerAction.ON)
    runtime.provisioner.teardown(domain.name())
    assert domain.calls == ["create", "destroy", "undefine"]
    assert runtime.authority is not None and runtime.authority.sender is not None
    with pytest.raises(
        CategorizedError, match="^authority: tls-(secret-unavailable|material-invalid)$"
    ):
        await runtime.authority.sender.health(deadline=asyncio.get_running_loop().time() + 1)
    capability = runtime.authority
    result = await AuthorityReadinessCheck(lambda: capability.sender).run()
    assert result.failure_category is ErrorCategory.READINESS_FAILURE
    assert result.data == {"readiness": "unavailable"}
    assert "private" not in str(result)
    runtime.controller.power(domain.name(), PowerAction.ON)
    assert domain.calls[-1] == "create"


async def test_standing_route_retains_only_references_and_materializes_each_typed_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kdive.jobs import assembly as authority_sender

    backend = FileRefBackend(tmp_path, SecretRegistry())
    binding = RemoteAuthorityBinding("authority-a", "192.0.2.1", 9443, "ca", "cert", "key")
    resolved = []
    transports = []

    def resolve(selected, secrets):
        assert selected is binding and secrets is backend
        resolved.append(selected)
        return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    async def request(self, envelope, *, deadline):
        transports.append(self)
        assert (self._address, self._port) == (binding.address, binding.port)
        assert json.loads(envelope)["credential"] == "standing-test-incarnation"
        return b'{"status":"ok","value":{"schema":"external-boot-authority-health-v1"}}'

    monkeypatch.setattr(authority_sender, "_resolve_tls_material", resolve)
    monkeypatch.setattr(_AuthorityNetworkTransport, "_request_frame", request)
    sender = authority_sender.authority_sender_factory(
        backend, lambda: SecretStr("standing-test-incarnation")
    )(binding)
    assert resolved == [], "generic route construction must not materialize authority secrets"
    for _ in range(2):
        await sender.health(deadline=asyncio.get_running_loop().time() + 1)
        for name in sender.__slots__:
            value = getattr(sender, name)
            assert callable(value)
            if inspect.isfunction(value):
                captures = inspect.getclosurevars(value).nonlocals.values()
                assert all(item is binding or item is backend for item in captures)
        assert not hasattr(sender, "_transport")
    assert resolved == [binding, binding]
    assert transports[0] is not transports[1]
    assert transports[0]._tls_material is not transports[1]._tls_material


async def test_missing_credential_fails_before_transport() -> None:
    class Backend:
        async def _request_frame(self, envelope: bytes, *, deadline: float) -> bytes:
            raise AssertionError("missing credential reached transport")

    sender = _sender(Backend(), lambda: None)
    with pytest.raises(CategorizedError, match="^authority: credential-unavailable$"):
        await sender.health(deadline=123.0)


@pytest.mark.parametrize("mutation", [False, True])
async def test_existing_operations_preserve_envelopes_and_typed_responses(mutation: bool) -> None:
    binding = {
        "authority_id": uuid4(),
        "generation": 1,
        "system_id": uuid4(),
        "activation_id": uuid4(),
        "run_id": uuid4(),
        "plan_identity": "sha256:" + "a" * 64,
        "purpose": "recover",
        "operation": "recover",
        "provider_kind": "remote-libvirt",
        "authority_instance": "authority-a",
        "operation_identity": "operation-a",
        "operation_digest": "sha256:" + "b" * 64,
    }
    takeover = protocol.AuthorityTakeoverRequestV1.model_validate(binding)
    request = (
        protocol.AuthorityMutationRequestV1.model_validate(
            {
                **binding,
                "attempt_id": uuid4(),
                "expected_source_identity": "source",
                "intended_target_identity": "target",
                "recovery_objects": [],
            }
        )
        if mutation
        else takeover
    )
    expected = (
        protocol.AuthorityObservationV1(
            observation_id=uuid4(),
            category="target",
            composite_state="sha256:" + "c" * 64,
        )
        if mutation
        else protocol.AuthorityAcknowledgementV1(
            authority_id=takeover.authority_id,
            generation=1,
            system_id=takeover.system_id,
            journal_sequence=1,
            journal_digest="sha256:" + "d" * 64,
            positive_quiescence_digest="sha256:" + "e" * 64,
        )
    )
    operation = "execute-mutation" if mutation else "acknowledge-takeover"

    class Backend:
        async def _request_frame(self, envelope: bytes, *, deadline: float) -> bytes:
            assert envelope == transport.encode_request_envelope(
                operation,
                request.model_dump(mode="json", by_alias=True),
                "operation-test-incarnation",
            )
            assert deadline == 321.0
            return json.dumps(
                {"status": "ok", "value": expected.model_dump(mode="json", by_alias=True)},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()

    sender = _sender(Backend(), lambda: SecretStr("operation-test-incarnation"))
    method = sender.execute_mutation if mutation else sender.acknowledge_takeover
    assert set(inspect.signature(method).parameters) == {"request", "deadline"}
    assert await method(request, deadline=321.0) == expected


async def test_sender_encodes_read_only_observation_as_its_own_operation() -> None:
    request = protocol.AuthorityMutationRequestV1.model_validate(
        {
            "authority_id": uuid4(),
            "generation": 1,
            "system_id": uuid4(),
            "activation_id": uuid4(),
            "run_id": uuid4(),
            "plan_identity": "sha256:" + "a" * 64,
            "purpose": "recover",
            "operation": "recover",
            "provider_kind": "remote-libvirt",
            "authority_instance": "authority-a",
            "operation_identity": "operation-a",
            "operation_digest": "sha256:" + "b" * 64,
            "attempt_id": uuid4(),
            "expected_source_identity": "source",
            "intended_target_identity": "target",
            "recovery_objects": [],
        }
    )
    expected = protocol.AuthorityObservationV1(
        observation_id=uuid4(),
        category="target",
        composite_state="sha256:" + "c" * 64,
    )

    class Backend:
        async def _request_frame(self, envelope: bytes, *, deadline: float) -> bytes:
            assert envelope == transport.encode_request_envelope(
                "observe-authority",
                request.model_dump(mode="json", by_alias=True),
                "operation-test-incarnation",
            )
            assert deadline == 321.0
            return json.dumps(
                {"status": "ok", "value": expected.model_dump(mode="json", by_alias=True)},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()

    sender = _sender(Backend(), lambda: SecretStr("operation-test-incarnation"))
    assert set(inspect.signature(sender.observe_authority).parameters) == {"request", "deadline"}
    assert await sender.observe_authority(request, deadline=321.0) == expected


@pytest.mark.parametrize("credential", ["", "a" * 4097])
async def test_invalid_credential_is_redacted_before_io(credential: str) -> None:
    class Backend:
        async def _request_frame(self, envelope: bytes, *, deadline: float) -> bytes:
            raise AssertionError("invalid credential reached transport")

    sender = _sender(Backend(), lambda: SecretStr(credential))
    with pytest.raises(CategorizedError, match="^authority: invalid-request$"):
        await sender.health(deadline=123.0)


async def test_sender_sweeps_module_volumes_and_rejects_a_malformed_answer() -> None:
    class Sweeper:
        async def sweep_module_volumes(
            self, peer: AuthenticatedPeer, request: ModuleVolumeSweepRequestV1
        ) -> ModuleVolumeSweepResponseV1:
            assert request.retained == () and request.phase == "sweep"
            return ModuleVolumeSweepResponseV1(removed=2)

    class Backend:
        mode = "ok"

        async def _request_frame(self, envelope: bytes, *, deadline: float) -> bytes:
            assert deadline == 123.0
            if self.mode == "malformed":
                return b'{"status":"ok","value":{"removed":"two"}}'
            if self.mode == "refused":
                return b'{"category":"provider-not-configured","status":"error"}'

            async def authenticate(_value: SecretStr) -> AuthenticatedPeer:
                return AuthenticatedPeer("worker")

            return await transport._dispatch(
                envelope, authenticate, None, None, cast(Any, Sweeper())
            )

    backend = Backend()
    sender = _sender(backend, lambda: SecretStr("credential"))
    request = ModuleVolumeSweepRequestV1()

    assert await sender.sweep_module_volumes(request, deadline=123.0) == (
        ModuleVolumeSweepResponseV1(removed=2)
    )
    backend.mode = "malformed"
    with pytest.raises(CategorizedError):
        await sender.sweep_module_volumes(request, deadline=123.0)
    backend.mode = "refused"
    with pytest.raises(CategorizedError):
        await sender.sweep_module_volumes(request, deadline=123.0)
