"""Authenticated dormant Unix transport for the external-boot authority."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import socket
import ssl
import tempfile
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from pydantic import SecretStr

from kdive.providers.external_boot_authority import host, protocol, transport
from kdive.providers.external_boot_authority.device_identity import (
    DeviceIdentityInodeV1,
    DeviceIdentityRequestV1,
)
from kdive.providers.external_boot_authority.host import (
    AuthorityHostConfig,
    HostReadinessError,
    check_tls_health,
)
from kdive.providers.external_boot_authority.module_volume_sweep import (
    ModuleVolumeSweepResponseV1,
)
from kdive.providers.external_boot_authority.protocol import (
    AuthenticatedPeer,
    AuthorityServiceError,
    AuthorityStrandedObservationResponseV1,
)
from kdive.providers.external_boot_authority.transport import (
    MAX_CREDENTIAL_BYTES,
    MAX_ENVELOPE_BYTES,
    authority_server_name,
    encode_request_envelope,
    read_frame,
    serve_authority_transport,
)
from tests.providers.external_boot_authority.service_support import _mutation, _takeover


def test_configuration_refusal_uses_closed_wire_category() -> None:
    async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
        return AuthenticatedPeer("worker")

    class RefusingService:
        async def execute_mutation(
            self, peer: AuthenticatedPeer, request: protocol.AuthorityMutationRequestV1
        ) -> protocol.AuthorityObservationV1:
            del peer, request
            raise AuthorityServiceError("configuration_error")

    async def exercise() -> None:
        request = _mutation(_takeover())
        response = await transport._dispatch(
            encode_request_envelope(
                "execute-mutation", request.model_dump(mode="json", by_alias=True), "worker"
            ),
            authenticate,
            cast(Any, RefusingService()),
        )
        assert response == b'{"category":"configuration-error","status":"error"}'

    asyncio.run(exercise())


def test_install_refusal_frame_carries_only_the_sizes() -> None:
    async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
        return AuthenticatedPeer("worker")

    class RefusingService:
        async def execute_mutation(
            self, peer: AuthenticatedPeer, request: protocol.AuthorityMutationRequestV1
        ) -> protocol.AuthorityObservationV1:
            del peer, request
            raise AuthorityServiceError(
                "install_failure",
                install_refusal=protocol.AuthorityInstallRefusalV1(
                    vmlinux_bytes=3, free_bytes=1, headroom_bytes=2
                ),
            )

    async def exercise() -> None:
        request = _mutation(_takeover())
        response = await transport._dispatch(
            encode_request_envelope(
                "execute-mutation", request.model_dump(mode="json", by_alias=True), "worker"
            ),
            authenticate,
            cast(Any, RefusingService()),
        )
        assert response == (
            b'{"category":"install-failure","install_refusal":'
            b'{"free_bytes":1,"headroom_bytes":2,"vmlinux_bytes":3},"status":"error"}'
        )

    asyncio.run(exercise())


def test_identity_dispatch_authenticates_before_independent_service() -> None:
    called = False

    async def reject(_credential: SecretStr) -> AuthenticatedPeer:
        raise ValueError

    class IdentityService:
        async def resolve(self, request: DeviceIdentityRequestV1) -> DeviceIdentityInodeV1:
            del request
            nonlocal called
            called = True
            return DeviceIdentityInodeV1(primary=1, secondary=2)

    async def exercise() -> None:
        response = await transport._dispatch(
            encode_request_envelope(
                "resolve-device-identity",
                DeviceIdentityRequestV1(path="/disk").model_dump(mode="json"),
                "credential",
            ),
            reject,
            None,
            IdentityService(),
        )
        assert json.loads(response) == {"category": "unauthenticated", "status": "error"}

    asyncio.run(exercise())
    assert called is False


def test_identity_dispatch_is_independent_of_mutation_service() -> None:
    async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
        return AuthenticatedPeer("worker")

    class IdentityService:
        async def resolve(self, request: DeviceIdentityRequestV1) -> DeviceIdentityInodeV1:
            assert request.path == "/disk"
            return DeviceIdentityInodeV1(primary=1, secondary=2)

    async def exercise() -> None:
        response = await transport._dispatch(
            encode_request_envelope(
                "resolve-device-identity",
                DeviceIdentityRequestV1(path="/disk").model_dump(mode="json"),
                "credential",
            ),
            authenticate,
            None,
            IdentityService(),
        )
        assert json.loads(response) == {
            "status": "ok",
            "value": {
                "kind": "inode",
                "primary": 1,
                "secondary": 2,
                "version": "device-identity-v1",
            },
        }

    asyncio.run(exercise())


def test_observation_dispatches_to_the_read_only_service_method() -> None:
    async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
        return AuthenticatedPeer("worker")

    class ObservationService:
        def __init__(self) -> None:
            self.observations = 0

        async def acknowledge_takeover(
            self,
            peer: AuthenticatedPeer,
            request: protocol.AuthorityTakeoverRequestV1,
        ) -> protocol.AuthorityAcknowledgementV1:
            del peer, request
            pytest.fail("an observation must not acknowledge a takeover")

        async def observe_authority(
            self,
            peer: AuthenticatedPeer,
            request: protocol.AuthorityMutationRequestV1,
        ) -> protocol.AuthorityObservationV1:
            assert peer.incarnation_id == "worker"
            assert request.attempt_id
            self.observations += 1
            return protocol.AuthorityObservationV1(
                observation_id=uuid4(),
                category="target",
                composite_state="sha256:" + "3" * 64,
            )

        async def execute_mutation(
            self,
            peer: AuthenticatedPeer,
            request: protocol.AuthorityMutationRequestV1,
        ) -> protocol.AuthorityObservationV1:
            del peer, request
            pytest.fail("an observation must not dispatch as a mutation")

        async def execute_conflict_resolution(
            self,
            peer: AuthenticatedPeer,
            request: protocol.AuthorityConflictResolutionRequestV1,
        ) -> protocol.AuthorityObservationV1:
            del peer, request
            pytest.fail("an observation must not dispatch as conflict resolution")

    async def exercise() -> None:
        service = ObservationService()
        request = _request() | {
            "attempt_id": str(uuid4()),
            "expected_source_identity": "source",
            "intended_target_identity": "target",
            "recovery_objects": [],
        }
        response = await transport._dispatch(
            encode_request_envelope("observe-authority", request, "credential"),
            authenticate,
            service,
        )
        decoded = json.loads(response)
        assert decoded["status"] == "ok"
        assert decoded["value"] == {
            "category": "target",
            "composite_state": "sha256:" + "3" * 64,
            "observation_id": decoded["value"]["observation_id"],
            "schema": "external-boot-authority-v1",
        }
        assert service.observations == 1

    asyncio.run(exercise())


@pytest.fixture
def tmp_path() -> Iterator[Path]:
    """Keep trust-path tests below an owner-controlled, non-writable parent chain."""
    with tempfile.TemporaryDirectory(prefix="kdive-authority-test-", dir=Path.home()) as path:
        yield Path(path)


def _write(path: Path, content: bytes, mode: int) -> Path:
    path.write_bytes(content)
    path.chmod(mode)
    return path


def _certificate(
    *,
    subject: str,
    issuer: x509.Name,
    issuer_key: ec.EllipticCurvePrivateKey,
    public_key: ec.EllipticCurvePublicKey,
    eku: x509.ObjectIdentifier,
    dns_name: str | None = None,
    valid: bool = True,
    valid_seconds: float = 300,
    not_yet_valid: bool = False,
) -> x509.Certificate:
    now = datetime.now(UTC) + timedelta(minutes=5 if not_yet_valid else 0)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
        .issuer_name(issuer)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1) if valid else now - timedelta(minutes=2))
        .not_valid_after(
            now + timedelta(seconds=valid_seconds) if valid else now - timedelta(minutes=1)
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()),
            critical=False,
        )
        .add_extension(x509.ExtendedKeyUsage([eku]), critical=False)
    )
    if dns_name is not None:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(dns_name)]), critical=False
        )
    return builder.sign(issuer_key, hashes.SHA256())


def _tls_material(
    root: Path,
    instance: str,
    *,
    client_eku: x509.ObjectIdentifier = ExtendedKeyUsageOID.CLIENT_AUTH,
    server_eku: x509.ObjectIdentifier = ExtendedKeyUsageOID.SERVER_AUTH,
    server_name: str | None = None,
    trusted_client: bool = True,
    server_valid: bool = True,
    client_valid: bool = True,
    ca_valid: bool = True,
    client_valid_seconds: float = 300,
    server_not_yet_valid: bool = False,
    client_not_yet_valid: bool = False,
) -> dict[str, Path]:
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "authority test CA")])
    now = datetime.now(UTC)
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(minutes=5) if ca_valid else now - timedelta(minutes=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    foreign_key = ec.generate_private_key(ec.SECP256R1())
    foreign_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "foreign CA")])
    foreign_ca = (
        x509.CertificateBuilder()
        .subject_name(foreign_name)
        .issuer_name(foreign_name)
        .public_key(foreign_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(minutes=5))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(foreign_key.public_key()), critical=False
        )
        .sign(foreign_key, hashes.SHA256())
    )
    server_key = ec.generate_private_key(ec.SECP256R1())
    server = _certificate(
        subject="authority server",
        issuer=ca_name,
        issuer_key=ca_key,
        public_key=server_key.public_key(),
        eku=server_eku,
        dns_name=server_name or authority_server_name(instance),
        valid=server_valid,
        not_yet_valid=server_not_yet_valid,
    )
    client_key = ec.generate_private_key(ec.SECP256R1())
    client_ca_name = ca_name if trusted_client else foreign_name
    client_ca_key = ca_key if trusted_client else foreign_key
    client = _certificate(
        subject="authority client",
        issuer=client_ca_name,
        issuer_key=client_ca_key,
        public_key=client_key.public_key(),
        eku=client_eku,
        valid=client_valid,
        valid_seconds=client_valid_seconds,
        not_yet_valid=client_not_yet_valid,
    )

    paths = {
        "server_certificate": root / "server-certificate",
        "server_key": root / "service-credential",
        "server_ca": root / "server-ca",
        "worker_client_ca": root / "worker-client-ca",
        "health_client_certificate": root / "health-client-certificate",
        "health_client_key": root / "health-client-key",
        "client_certificate": root / "client-certificate",
        "client_key": root / "client-key",
        "foreign_ca": root / "foreign-ca",
    }
    _write(paths["server_certificate"], server.public_bytes(serialization.Encoding.PEM), 0o400)
    _write(
        paths["server_key"],
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        0o400,
    )
    _write(paths["server_ca"], ca.public_bytes(serialization.Encoding.PEM), 0o400)
    _write(paths["worker_client_ca"], ca.public_bytes(serialization.Encoding.PEM), 0o400)
    _write(
        paths["health_client_certificate"], client.public_bytes(serialization.Encoding.PEM), 0o400
    )
    _write(
        paths["health_client_key"],
        client_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        0o400,
    )
    _write(paths["client_certificate"], client.public_bytes(serialization.Encoding.PEM), 0o444)
    _write(
        paths["client_key"],
        client_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        0o400,
    )
    _write(paths["foreign_ca"], foreign_ca.public_bytes(serialization.Encoding.PEM), 0o444)
    return paths


def _config(tmp_path: Path, material: dict[str, Path], instance: str = "authority-a"):
    journal = tmp_path / "journal"
    journal.mkdir(mode=0o700)
    database_dsn = _write(tmp_path / "database-dsn", b"postgresql:///kdive", 0o400)
    provider_socket = tmp_path / "provider.sock"
    request_dir = tmp_path / "request"
    request_dir.mkdir(mode=0o2750)
    request_dir.chmod(0o2750)
    return AuthorityHostConfig(
        authority_instance=instance,
        authority_uid=os.geteuid(),
        authority_gid=os.getegid(),
        authority_client_gid=os.getegid(),
        journal_dir=journal,
        request_socket=request_dir / "authority.sock",
        provider_socket=provider_socket,
        database_dsn=database_dsn,
        server_private_key=material["server_key"],
        server_certificate=material["server_certificate"],
        server_ca=material["server_ca"],
        worker_client_ca=material["worker_client_ca"],
        health_client_certificate=material["health_client_certificate"],
        health_client_key=material["health_client_key"],
        state_dir=tmp_path / "state",
    )


def _request() -> dict[str, Any]:
    authority_id = uuid4()
    system_id = uuid4()
    return {
        "schema": "external-boot-authority-v1",
        "authority_id": str(authority_id),
        "generation": 1,
        "system_id": str(system_id),
        "activation_id": str(uuid4()),
        "run_id": str(uuid4()),
        "plan_identity": "sha256:" + "1" * 64,
        "purpose": "activate",
        "operation": "activate",
        "provider_kind": "local-libvirt",
        "authority_instance": "authority-a",
        "operation_identity": "operation-a",
        "operation_digest": "sha256:" + "2" * 64,
    }


def _client_context(material: dict[str, Path], *, certificate: bool = True) -> ssl.SSLContext:
    context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(material["server_ca"]))
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.maximum_version = ssl.TLSVersion.TLSv1_3
    if certificate:
        context.load_cert_chain(str(material["client_certificate"]), str(material["client_key"]))
    return context


async def _exchange(
    config: AuthorityHostConfig,
    material: dict[str, Path],
    payload: bytes,
    *,
    context: ssl.SSLContext | None = None,
    server_name: str | None = None,
) -> bytes:
    reader, writer = await asyncio.open_unix_connection(
        str(config.request_socket),
        ssl=context or _client_context(material),
        server_hostname=server_name or authority_server_name(config.authority_instance),
    )
    writer.write(len(payload).to_bytes(4, "big") + payload)
    await writer.drain()
    response = await read_frame(reader, maximum=MAX_ENVELOPE_BYTES)
    writer.close()
    await writer.wait_closed()
    return response


def test_transport_requires_mutual_tls(tmp_path: Path) -> None:
    async def run() -> None:
        material = _tls_material(tmp_path, "authority-a")
        config = _config(tmp_path, material)

        async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
            pytest.fail("TLS rejection must happen before worker authentication")

        listener = await serve_authority_transport(config, authenticate)
        await listener.start_serving()
        try:
            with pytest.raises((ConnectionError, ssl.SSLError, asyncio.IncompleteReadError)):
                await _exchange(
                    config,
                    material,
                    encode_request_envelope("acknowledge-takeover", _request(), "credential"),
                    context=_client_context(material, certificate=False),
                )
        finally:
            await listener.close()

    asyncio.run(run())


def test_transport_rejects_oversize_before_read() -> None:
    assert MAX_ENVELOPE_BYTES == 1_048_576
    assert MAX_CREDENTIAL_BYTES == 4_096

    async def run() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data((MAX_ENVELOPE_BYTES + 1).to_bytes(4, "big"))
        with pytest.raises(ValueError, match="invalid-request"):
            await read_frame(reader, maximum=MAX_ENVELOPE_BYTES)

    asyncio.run(run())


def test_transport_rejects_deep_json_with_a_bounded_response(tmp_path: Path) -> None:
    async def run() -> None:
        material = _tls_material(tmp_path, "authority-a")
        config = _config(tmp_path, material)
        authenticated = False

        async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
            nonlocal authenticated
            authenticated = True
            return AuthenticatedPeer("worker-a")

        listener = await serve_authority_transport(config, authenticate)
        await listener.start_serving()
        try:
            levels = 100_000
            payload = (
                b'{"credential":"x","operation":"execute-mutation","request":'
                + b"[" * levels
                + b"0"
                + b"]" * levels
                + b"}"
            )
            assert len(payload) < MAX_ENVELOPE_BYTES
            response = json.loads(await _exchange(config, material, payload))
            assert response == {"category": "invalid-request", "status": "error"}
            assert authenticated is False
        finally:
            await listener.close()

    asyncio.run(run())


def test_transport_authenticates_incarnation_before_dispatch(tmp_path: Path) -> None:
    async def run() -> None:
        material = _tls_material(tmp_path, "authority-a")
        config = _config(tmp_path, material)
        seen: list[str] = []

        async def reject(credential: SecretStr) -> AuthenticatedPeer:
            seen.append(credential.get_secret_value())
            raise ValueError("credential rejected")

        class Service:
            async def acknowledge_takeover(self, *_args: object) -> object:
                pytest.fail("invalid worker credential reached service dispatch")

        listener = await serve_authority_transport(config, reject, service=cast(Any, Service()))
        await listener.start_serving()
        try:
            encoded = encode_request_envelope(
                "acknowledge-takeover", _request(), "sensitive-worker-credential"
            )
            response = json.loads(await _exchange(config, material, encoded))
            assert response == {"category": "unauthenticated", "status": "error"}
            assert seen == ["sensitive-worker-credential"]
            assert "sensitive-worker-credential" not in json.dumps(response)
            with pytest.raises(ValueError, match="4096"):
                encode_request_envelope(
                    "acknowledge-takeover", _request(), "x" * (MAX_CREDENTIAL_BYTES + 1)
                )
        finally:
            await listener.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "fault",
    [
        "wrong-instance",
        "wrong-server-eku",
        "wrong-client-eku",
        "expired-server",
        "expired-client",
        "expired-ca",
        "untrusted",
    ],
)
def test_transport_binds_certificate_purpose_and_instance(tmp_path: Path, fault: str) -> None:
    async def run() -> None:
        material = _tls_material(
            tmp_path,
            "authority-a",
            server_name=authority_server_name("authority-b") if fault == "wrong-instance" else None,
            server_eku=(
                ExtendedKeyUsageOID.CLIENT_AUTH
                if fault == "wrong-server-eku"
                else ExtendedKeyUsageOID.SERVER_AUTH
            ),
            client_eku=(
                ExtendedKeyUsageOID.SERVER_AUTH
                if fault == "wrong-client-eku"
                else ExtendedKeyUsageOID.CLIENT_AUTH
            ),
            trusted_client=fault != "untrusted",
            server_valid=fault != "expired-server",
            client_valid=fault != "expired-client",
            ca_valid=fault != "expired-ca",
        )
        config = _config(tmp_path, material)
        called = False

        async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
            nonlocal called
            called = True
            return AuthenticatedPeer("worker")

        listener = await serve_authority_transport(config, authenticate)
        await listener.start_serving()
        try:
            with pytest.raises((ConnectionError, ssl.SSLError, asyncio.IncompleteReadError)):
                await _exchange(
                    config,
                    material,
                    encode_request_envelope("acknowledge-takeover", _request(), "credential"),
                )
            assert called is False
        finally:
            await listener.close()

    asyncio.run(run())


def test_dormant_transport_refuses_before_provider_dispatch(tmp_path: Path) -> None:
    async def run() -> None:
        material = _tls_material(tmp_path, "authority-a")
        config = _config(tmp_path, material)

        async def authenticate(credential: SecretStr) -> AuthenticatedPeer:
            assert credential.get_secret_value() == "credential"
            return AuthenticatedPeer("worker-a")

        listener = await serve_authority_transport(config, authenticate, service=None)
        await listener.start_serving()
        try:
            response = json.loads(
                await _exchange(
                    config,
                    material,
                    encode_request_envelope("acknowledge-takeover", _request(), "credential"),
                )
            )
            assert response == {"category": "provider-not-configured", "status": "error"}
        finally:
            await listener.close()

    asyncio.run(run())


def test_transport_recovers_stale_main_socket_and_rejects_unsafe_owners(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def run() -> None:
        material = _tls_material(tmp_path, "authority-a")
        config = _config(tmp_path, material)

        async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
            return AuthenticatedPeer("worker-a")

        stale = socket.socket(socket.AF_UNIX)
        stale.bind(str(config.request_socket))
        stale.close()
        listener = await serve_authority_transport(config, authenticate)
        with pytest.raises(OSError, match="busy"):
            await serve_authority_transport(config, authenticate)
        await listener.close()
        assert not config.request_socket.exists()

        live = socket.socket(socket.AF_UNIX)
        live.bind(str(config.request_socket))
        live.listen()
        try:
            with pytest.raises(OSError, match="live-socket"):
                await serve_authority_transport(config, authenticate)
        finally:
            live.close()
            config.request_socket.unlink()

        foreign = socket.socket(socket.AF_UNIX)
        foreign.bind(str(config.request_socket))
        foreign.close()
        real_stat = transport.os.stat

        def foreign_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
            status = real_stat(path, *args, **kwargs)
            if Path(path) == config.request_socket:
                return type(status)(
                    (
                        status.st_mode,
                        status.st_ino,
                        status.st_dev,
                        status.st_nlink,
                        status.st_uid + 1,
                        status.st_gid,
                        status.st_size,
                        status.st_atime,
                        status.st_mtime,
                        status.st_ctime,
                    )
                )
            return status

        monkeypatch.setattr(transport.os, "stat", foreign_stat)
        with pytest.raises(OSError, match="unsafe-socket"):
            await serve_authority_transport(config, authenticate)
        monkeypatch.setattr(transport.os, "stat", real_stat)
        config.request_socket.unlink()

        target = tmp_path / "target"
        target.touch()
        config.request_socket.symlink_to(target)
        with pytest.raises(OSError, match="unsafe-socket"):
            await serve_authority_transport(config, authenticate)

    asyncio.run(run())


def test_transport_rejects_linked_request_parent(tmp_path: Path) -> None:
    async def run() -> None:
        material = _tls_material(tmp_path, "authority-a")
        config = _config(tmp_path, material)
        real_parent = tmp_path / "real-request"
        real_parent.mkdir(mode=0o750)
        linked_parent = tmp_path / "linked-request"
        linked_parent.symlink_to(real_parent, target_is_directory=True)
        config = replace(config, request_socket=linked_parent / "authority.sock")

        async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
            return AuthenticatedPeer("worker-a")

        with pytest.raises(OSError, match="parent chain"):
            await serve_authority_transport(config, authenticate)

    asyncio.run(run())


def test_listener_evidence_detects_socket_and_credential_drift(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def run() -> None:
        material = _tls_material(tmp_path, "authority-a")
        config = _config(tmp_path, material)

        async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
            return AuthenticatedPeer("worker-a")

        listener = await serve_authority_transport(config, authenticate)
        try:
            assert config.request_socket.stat().st_gid == config.request_socket.parent.stat().st_gid
            listener.validate()
            assert listener.server.is_serving() is False
            await listener.start_serving()
            listener.validate()
            listener.tls_context.minimum_version = ssl.TLSVersion.TLSv1_2
            with pytest.raises(OSError, match="listener evidence invalid"):
                listener.validate()
            listener.tls_context.minimum_version = ssl.TLSVersion.TLSv1_3
            config.request_socket.chmod(0o600)
            with pytest.raises(OSError, match="listener evidence invalid"):
                listener.validate()
            config.request_socket.chmod(0o660)
            real_stat = transport.os.stat

            def foreign_socket_group(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
                status = real_stat(path, *args, **kwargs)
                if Path(path) == config.request_socket:
                    fields = list(status)
                    fields[5] = status.st_gid + 1
                    return os.stat_result(fields)
                return status

            with monkeypatch.context() as drift:
                drift.setattr(transport.os, "stat", foreign_socket_group)
                with pytest.raises(OSError, match="listener evidence invalid"):
                    listener.validate()
            config.request_socket.parent.chmod(0o770)
            with pytest.raises(OSError, match="unsafe"):
                listener.validate()
            config.request_socket.parent.chmod(0o2750)
            real_listxattr = transport.os.listxattr

            def named_socket_acl(path: Any = None, *, follow_symlinks: bool = True) -> list[str]:
                if Path(path) == config.request_socket:
                    return ["system.posix_acl_access"]
                return real_listxattr(path, follow_symlinks=follow_symlinks)

            with monkeypatch.context() as drift:
                drift.setattr(transport.os, "listxattr", named_socket_acl)
                with pytest.raises(OSError, match="listener socket ACL is unsafe"):
                    listener.validate()
            material["worker_client_ca"].chmod(0o644)
            material["worker_client_ca"].write_bytes(
                material["worker_client_ca"].read_bytes() + b"\n"
            )
            with pytest.raises(OSError, match="TLS evidence changed"):
                listener.validate()
        finally:
            await listener.close()

    asyncio.run(run())


def test_listener_rejects_valid_health_chain_credential_replacement(tmp_path: Path) -> None:
    async def run() -> None:
        material = _tls_material(tmp_path, "authority-a")
        config = _config(tmp_path, material)

        async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
            return AuthenticatedPeer("worker-a")

        listener = await serve_authority_transport(config, authenticate)
        await listener.start_serving()
        try:
            await check_tls_health(listener, config)
            for path in (
                config.server_ca,
                config.health_client_certificate,
                config.health_client_key,
            ):
                replacement = path.with_suffix(".replacement")
                replacement.write_bytes(path.read_bytes())
                replacement.chmod(0o400)
                replacement.replace(path)
            await check_tls_health(listener, config)
            with pytest.raises(OSError, match="TLS evidence changed"):
                listener.validate()
        finally:
            await listener.close()

    asyncio.run(run())


def test_tls_health_rechecks_unchanged_client_certificate_expiry(tmp_path: Path) -> None:
    async def run() -> None:
        material = _tls_material(
            tmp_path,
            "authority-a",
            client_valid_seconds=2,
        )
        config = _config(tmp_path, material)
        authenticated = False

        async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
            nonlocal authenticated
            authenticated = True
            return AuthenticatedPeer("worker-a")

        listener = await serve_authority_transport(config, authenticate)
        await listener.start_serving()
        try:
            await check_tls_health(listener, config)
            fingerprint = hashlib.sha256(config.health_client_certificate.read_bytes()).digest()
            await asyncio.sleep(2.25)
            with pytest.raises(HostReadinessError, match="tls-health: certificate-expired"):
                await check_tls_health(listener, config)
            current = hashlib.sha256(config.health_client_certificate.read_bytes()).digest()
            assert current == fingerprint
            assert authenticated is False
        finally:
            await listener.close()

    asyncio.run(run())


def test_authority_server_name_is_lowercase_unpadded_base32_sha256() -> None:
    digest = base64.b32encode(hashlib.sha256(b"Authority-A").digest()).decode().rstrip("=").lower()
    assert authority_server_name("Authority-A") == f"{digest}.authority.kdive.invalid"
    assert "=" not in authority_server_name("Authority-A")
    assert socket.AF_UNIX is not None


@pytest.mark.parametrize("network", [False, True])
@pytest.mark.parametrize("authenticated", [False, True])
def test_health_authenticates_without_provider_dispatch(
    tmp_path: Path,
    network: bool,
    authenticated: bool,
) -> None:
    async def run() -> None:
        material = _tls_material(tmp_path, "authority-a")
        config = _config(tmp_path, material)
        calls: list[str] = []

        async def authenticate(credential: SecretStr) -> AuthenticatedPeer:
            calls.append(credential.get_secret_value())
            if not authenticated:
                raise ValueError("inactive worker")
            return AuthenticatedPeer("worker-a")

        if network:
            listener = await _network_listener(config, authenticate)
        else:
            listener = await serve_authority_transport(config, authenticate, service=None)
        await listener.start_serving()
        try:
            payload = encode_request_envelope(
                "health", {"schema": "external-boot-authority-health-v1"}, "credential"
            )
            if network:
                response = await _network_exchange(listener, material, payload)
            else:
                response = await _exchange(config, material, payload)
            assert json.loads(response) == (
                {"status": "ok", "value": {"schema": "external-boot-authority-health-v1"}}
                if authenticated
                else {"status": "error", "category": "unauthenticated"}
            )
            assert calls == ["credential"]
        finally:
            await listener.close()

    asyncio.run(run())


async def _network_listener(config: AuthorityHostConfig, authenticate: Any) -> Any:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config = replace(config, network_address="127.0.0.1", network_port=port)
    return await transport.serve_authority_network_transport(config, authenticate)


async def _network_exchange(
    listener: Any,
    material: dict[str, Path],
    payload: bytes,
    *,
    certificate: bool = True,
) -> bytes:
    reader, writer = await asyncio.open_connection(
        *listener.address,
        ssl=_client_context(material, certificate=certificate),
        server_hostname=listener.server_name,
    )
    try:
        writer.write(len(payload).to_bytes(4, "big") + payload)
        await writer.drain()
        return await read_frame(reader, maximum=MAX_ENVELOPE_BYTES)
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.parametrize("fault", ["missing", "untrusted", "expired", "server-name"])
def test_network_rejects_certificate_before_authentication(tmp_path: Path, fault: str) -> None:
    async def run() -> None:
        material = _tls_material(
            tmp_path,
            "authority-a",
            trusted_client=fault != "untrusted",
            client_valid=fault != "expired",
            server_name=authority_server_name("other") if fault == "server-name" else None,
        )
        config = _config(tmp_path, material)
        authenticated = False

        async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
            nonlocal authenticated
            authenticated = True
            return AuthenticatedPeer("worker-a")

        listener = await _network_listener(config, authenticate)
        await listener.start_serving()
        try:
            with pytest.raises((ConnectionError, ssl.SSLError, asyncio.IncompleteReadError)):
                await _network_exchange(listener, material, b"{}", certificate=fault != "missing")
            assert not authenticated
        finally:
            await listener.close()

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["address", "tls", "credential", "closed"])
def test_network_listener_rejects_drift(tmp_path: Path, fault: str) -> None:
    async def run() -> None:
        material = _tls_material(tmp_path, "authority-a")
        config = _config(tmp_path, material)

        async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
            return AuthenticatedPeer("worker-a")

        listener = await _network_listener(config, authenticate)
        try:
            listener.validate()
            assert not listener.server.is_serving()
            await listener.start_serving()
            listener.validate()
            await check_tls_health(listener, config)
            if fault == "address":
                listener.address = ("127.0.0.2", listener.address[1])
            elif fault == "tls":
                listener.tls_context.verify_mode = ssl.CERT_NONE
            elif fault == "credential":
                config.worker_client_ca.chmod(0o600)
            else:
                await listener.close()
            with pytest.raises(OSError, match="listener"):
                listener.validate()
        finally:
            await listener.close()

    asyncio.run(run())


def test_network_rejects_oversize_frame_before_authentication(tmp_path: Path) -> None:
    async def run() -> None:
        material = _tls_material(tmp_path, "authority-a")
        config = _config(tmp_path, material)

        async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
            pytest.fail("oversize frame must not authenticate")

        listener = await _network_listener(config, authenticate)
        await listener.start_serving()
        try:
            reader, writer = await asyncio.open_connection(
                *listener.address,
                ssl=_client_context(material),
                server_hostname=listener.server_name,
            )
            try:
                writer.write((MAX_ENVELOPE_BYTES + 1).to_bytes(4, "big"))
                await writer.drain()
                response = await read_frame(reader, maximum=MAX_ENVELOPE_BYTES)
                assert json.loads(response) == {"status": "error", "category": "invalid-request"}
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            await listener.close()

    asyncio.run(run())


@pytest.mark.parametrize("running", [False, True])
def test_one_shot_checks_existing_network_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    running: bool,
) -> None:
    async def run() -> None:
        material = _tls_material(tmp_path, "authority-a")
        config = _config(tmp_path, material)

        async def static(*_args: object) -> None:
            return None

        async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
            pytest.fail("host TLS probe has no worker credential")

        monkeypatch.setattr(host, "_check_static_authority_host", static)
        listener = await _network_listener(config, authenticate)
        config = replace(
            config,
            network_address=listener.address[0],
            network_port=listener.address[1],
        )
        if running:
            await listener.start_serving()
        try:
            if running:
                await host.check_authority_host_once(config)
                listener.validate()
            else:
                with pytest.raises(HostReadinessError, match="tls-health: handshake-failed"):
                    await host.check_authority_host_once(config)
            assert not config.request_socket.with_name("authority-probe.sock").exists()
        finally:
            await listener.close()

    asyncio.run(run())


def test_health_operation_cannot_carry_provider_request() -> None:
    with pytest.raises(ValueError, match="invalid-request"):
        encode_request_envelope("health", _request(), "credential")


@pytest.mark.parametrize("network", [False, True])
def test_tls_health_redacts_unreadable_material(tmp_path: Path, network: bool) -> None:
    async def run() -> None:
        material = _tls_material(tmp_path, "authority-a")
        config = _config(tmp_path, material)

        async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
            pytest.fail("TLS health never authenticates a worker")

        listener = (
            await _network_listener(config, authenticate)
            if network
            else await serve_authority_transport(config, authenticate)
        )
        await listener.start_serving()
        try:
            config.health_client_key.unlink()
            with pytest.raises(HostReadinessError, match="tls-health: handshake-failed"):
                await check_tls_health(listener, config)
        finally:
            await listener.close()

    asyncio.run(run())


@pytest.mark.parametrize("network", [False, True])
@pytest.mark.parametrize(
    ("material_options", "reason"),
    [
        ({"server_valid": False}, "certificate-expired"),
        ({"server_not_yet_valid": True}, "certificate-not-yet-valid"),
        ({"client_valid": False}, "certificate-expired"),
        ({"client_not_yet_valid": True}, "certificate-not-yet-valid"),
        ({"ca_valid": False}, "certificate-expired"),
        ({"trusted_client": False}, "handshake-failed"),
    ],
)
def test_tls_health_names_certificate_validity_failure(
    tmp_path: Path, network: bool, material_options: dict[str, Any], reason: str
) -> None:
    async def run() -> None:
        material = _tls_material(tmp_path, "authority-a", **material_options)
        config = _config(tmp_path, material)

        async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
            pytest.fail("TLS health never authenticates a worker")

        listener = (
            await _network_listener(config, authenticate)
            if network
            else await serve_authority_transport(config, authenticate)
        )
        await listener.start_serving()
        try:
            with pytest.raises(HostReadinessError) as raised:
                await check_tls_health(listener, config)
        finally:
            await listener.close()
        assert str(raised.value) == f"tls-health: {reason}"
        assert raised.value.details == {"component": "tls-health", "reason": reason}
        assert raised.value.__cause__ is None
        assert raised.value.__suppress_context__ is True

    asyncio.run(run())


@pytest.mark.parametrize(
    ("verify_code", "reason"),
    [
        (9, "certificate-not-yet-valid"),
        (10, "certificate-expired"),
        (20, "handshake-failed"),
    ],
)
def test_tls_failure_reason_maps_peer_verification_codes(
    tmp_path: Path, verify_code: int, reason: str
) -> None:
    config = _config(tmp_path, _tls_material(tmp_path, "authority-a", client_valid=False))
    error = ssl.SSLCertVerificationError()
    error.verify_code = verify_code

    assert host._tls_failure_reason(config, error) == reason


def test_tls_failure_reason_ignores_unreadable_local_certificate(tmp_path: Path) -> None:
    config = _config(tmp_path, _tls_material(tmp_path, "authority-a"))
    config.health_client_certificate.unlink()

    assert host._tls_failure_reason(config, OSError()) == "handshake-failed"

    _write(config.health_client_certificate, b"not a certificate", 0o400)

    assert host._tls_failure_reason(config, OSError()) == "handshake-failed"


@pytest.mark.parametrize(
    "material_options", [{"trusted_client": False}, {"server_name": "wrong.example"}]
)
def test_tls_health_ignores_expired_certificate_in_ca_bundle(
    tmp_path: Path, material_options: dict[str, Any]
) -> None:
    async def run() -> None:
        retired = tmp_path / "retired"
        retired.mkdir()
        retired_ca = _tls_material(retired, "authority-a", ca_valid=False)["server_ca"]
        material = _tls_material(tmp_path, "authority-a", **material_options)
        for name in ("server_ca", "worker_client_ca"):
            bundle = material[name].read_bytes() + retired_ca.read_bytes()
            material[name].unlink()
            _write(material[name], bundle, 0o400)
        config = _config(tmp_path, material)

        async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
            pytest.fail("TLS health never authenticates a worker")

        listener = await serve_authority_transport(config, authenticate)
        await listener.start_serving()
        try:
            with pytest.raises(HostReadinessError, match="^tls-health: handshake-failed$"):
                await check_tls_health(listener, config)
        finally:
            await listener.close()

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["acknowledge-takeover", "execute-mutation"])
def test_existing_operation_envelopes_keep_canonical_bytes(operation: Any) -> None:
    request = _request()
    if operation == "execute-mutation":
        request.update(
            attempt_id=str(uuid4()),
            expected_source_identity="source",
            intended_target_identity="target",
            recovery_objects=[],
        )
    expected = json.dumps(
        {"credential": "credential", "operation": operation, "request": request},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    assert encode_request_envelope(operation, request, "credential") == expected


def _incompatible_request(operation: str) -> dict[str, Any]:
    if operation == "health":
        return _request()
    if operation == "sweep-module-volumes":
        return {"retained": "malformed"}
    return protocol.AuthorityHealthRequestV1().model_dump(mode="json", by_alias=True)


@pytest.mark.parametrize(
    "operation",
    [
        "acknowledge-takeover",
        "execute-mutation",
        "observe-authority",
        "observe-running",
        "execute-conflict-resolution",
        "execute-preparation",
        "execute-teardown",
        "resolve-recovery-orphan",
        "health",
    ],
)
def test_shared_decoder_rejects_incompatible_generic_model(operation: transport.Operation) -> None:
    payload = transport._canonical_json(_incompatible_request(operation))
    with pytest.raises(ValueError, match="invalid-request"):
        transport._decode_operation_request(operation, payload)


def test_shared_decoder_rejects_unknown_operation() -> None:
    operation = cast(transport.Operation, "unknown-operation")
    payload = transport._canonical_json(_incompatible_request(operation))
    with pytest.raises(ValueError, match="invalid-request"):
        transport._decode_operation_request(operation, payload)


@pytest.mark.parametrize("direction", ["encode", "decode"])
@pytest.mark.parametrize(
    "operation", ["health", "execute-mutation", "sweep-module-volumes", "unknown-operation"]
)
def test_envelope_rejects_incompatible_request(operation: str, direction: str) -> None:
    request = _incompatible_request(operation)
    if direction == "encode":
        with pytest.raises(ValueError):
            encode_request_envelope(cast(transport.Operation, operation), request, "credential")
    else:
        payload = transport._canonical_json(
            {"credential": "credential", "operation": operation, "request": request}
        )
        with pytest.raises(transport._TransportError) as caught:
            transport._decode_envelope(payload)
        assert caught.value.category == "invalid-request"


@pytest.mark.parametrize(
    "operation", ["health", "execute-mutation", "sweep-module-volumes", "unknown-operation"]
)
def test_listener_rejects_incompatible_request(tmp_path: Path, operation: str) -> None:
    calls: list[str] = []

    async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
        calls.append("authenticate")
        return AuthenticatedPeer("worker")

    class Service:
        async def execute_mutation(
            self, peer: AuthenticatedPeer, request: protocol.AuthorityMutationRequestV1
        ) -> protocol.AuthorityObservationV1:
            calls.append("execute-mutation")
            raise AssertionError("incompatible request reached mutation")

        async def sweep_module_volumes(
            self, peer: AuthenticatedPeer, request: object
        ) -> ModuleVolumeSweepResponseV1:
            calls.append("sweep-module-volumes")
            raise AssertionError("malformed request reached sweep")

    async def run() -> None:
        material = _tls_material(tmp_path, "authority-a")
        config = _config(tmp_path, material)
        service = Service()
        listener = await serve_authority_transport(
            config,
            authenticate,
            service=cast(Any, service),
            remote_module_service=cast(Any, service),
        )
        await listener.start_serving()
        try:
            payload = transport._canonical_json(
                {
                    "credential": "credential",
                    "operation": operation,
                    "request": _incompatible_request(operation),
                }
            )
            assert await _exchange(config, material, payload) == (
                b'{"category":"invalid-request","status":"error"}'
            )
            assert calls == []
        finally:
            await listener.close()

    asyncio.run(run())


class _RecordingWriter:
    def __init__(self) -> None:
        self.written = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.written.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


def test_session_replies_after_dispatch_outlasts_the_tls_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Materialize and prepare run for minutes; only the peer's frame I/O is TLS-bounded.
    monkeypatch.setattr(transport, "_TLS_TIMEOUT_SECONDS", 0.05)

    async def slow_dispatch(*_args: object) -> bytes:
        await asyncio.sleep(0.2)
        return b"reply"

    monkeypatch.setattr(transport, "_dispatch", slow_dispatch)

    async def run() -> _RecordingWriter:
        reader = asyncio.StreamReader()
        reader.feed_data((7).to_bytes(4, "big") + b"request")
        writer = _RecordingWriter()
        await transport._handle_session(reader, cast(Any, writer), cast(Any, None), None)
        return writer

    writer = asyncio.run(run())

    assert bytes(writer.written) == (5).to_bytes(4, "big") + b"reply"
    assert writer.closed


def test_session_still_bounds_a_peer_that_never_sends_a_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(transport, "_TLS_TIMEOUT_SECONDS", 0.05)

    async def unexpected_dispatch(*_args: object) -> bytes:
        raise AssertionError("dispatch must not run without a request frame")

    monkeypatch.setattr(transport, "_dispatch", unexpected_dispatch)

    async def run() -> _RecordingWriter:
        writer = _RecordingWriter()
        await asyncio.wait_for(
            transport._handle_session(
                asyncio.StreamReader(), cast(Any, writer), cast(Any, None), None
            ),
            timeout=2,
        )
        return writer

    writer = asyncio.run(run())

    assert writer.written == bytearray()
    assert writer.closed


@pytest.mark.parametrize(
    ("category", "wire"),
    [("system_held", "system-held"), ("provider_conflict", "provider-conflict")],
)
def test_service_categories_cross_the_wire_as_closed_reasons(category: str, wire: str) -> None:
    assert transport._service_category(category) == wire


def _sweep_envelope(retained: list[dict[str, str]] | None = None) -> bytes:
    return encode_request_envelope(
        "sweep-module-volumes",
        {
            "candidates": [],
            "phase": "sweep",
            "retained": retained or [],
            "version": "module-volume-sweep-v1",
        },
        "credential",
    )


def test_sweep_dispatch_authenticates_before_the_sweep_runs() -> None:
    called = False

    async def reject(_credential: SecretStr) -> AuthenticatedPeer:
        raise ValueError

    class Sweeper:
        async def sweep_module_volumes(self, peer: object, request: object) -> object:
            nonlocal called
            called = True
            raise AssertionError

    async def exercise() -> None:
        response = await transport._dispatch(
            _sweep_envelope(), reject, None, None, cast(Any, Sweeper())
        )
        assert json.loads(response) == {"category": "unauthenticated", "status": "error"}

    asyncio.run(exercise())
    assert called is False


def test_sweep_dispatch_hands_the_closed_request_to_the_sweeper() -> None:
    seen: list[Any] = []

    async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
        return AuthenticatedPeer("worker")

    class Sweeper:
        async def sweep_module_volumes(self, peer: AuthenticatedPeer, request: Any) -> Any:
            seen.append((peer, request))
            return ModuleVolumeSweepResponseV1(removed=4)

    key = {
        "kind": "source.ext4",
        "operation_nonce": "3" * 32,
        "run_id": "00000000-0000-4000-8000-000000000002",
        "system_id": "00000000-0000-4000-8000-000000000001",
    }

    async def exercise() -> bytes:
        return await transport._dispatch(
            _sweep_envelope([key]), authenticate, None, None, cast(Any, Sweeper())
        )

    response = asyncio.run(exercise())

    assert json.loads(response) == {
        "status": "ok",
        "value": {"owned": [], "removed": 4, "version": "module-volume-sweep-v1"},
    }
    assert [item.model_dump(mode="json") for item in seen[0][1].retained] == [key]


def test_sweep_dispatch_without_a_sweeper_is_not_configured() -> None:
    async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
        return AuthenticatedPeer("worker")

    class NotASweeper:
        pass

    async def exercise() -> list[bytes]:
        return [
            await transport._dispatch(_sweep_envelope(), authenticate, None, None, None),
            await transport._dispatch(
                _sweep_envelope(), authenticate, None, None, cast(Any, NotASweeper())
            ),
        ]

    for response in asyncio.run(exercise()):
        assert json.loads(response) == {"category": "provider-not-configured", "status": "error"}


def test_sweep_dispatch_hides_provider_failure_details() -> None:
    async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
        return AuthenticatedPeer("worker")

    class Sweeper:
        async def sweep_module_volumes(self, peer: object, request: object) -> object:
            raise RuntimeError("/private/path leaked")

    async def exercise() -> bytes:
        return await transport._dispatch(
            _sweep_envelope(), authenticate, None, None, cast(Any, Sweeper())
        )

    response = asyncio.run(exercise())

    assert json.loads(response) == {"category": "provider-failure", "status": "error"}
    assert b"private" not in response


def test_sweep_envelope_rejects_a_malformed_request() -> None:
    with pytest.raises(ValueError):
        encode_request_envelope("sweep-module-volumes", {"retained": "x"}, "credential")


def _stranded_envelope() -> bytes:
    return encode_request_envelope(
        "observe-stranded-activation",
        {
            "activation_id": "00000000-0000-4000-8000-000000000003",
            "schema": "external-boot-authority-stranded-observation-v1",
        },
        "credential",
    )


def test_stranded_observation_reaches_the_service() -> None:
    seen: list[Any] = []

    async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
        return AuthenticatedPeer("worker")

    class Service:
        async def observe_stranded_activation(self, peer: AuthenticatedPeer, request: Any) -> Any:
            seen.append((peer, request))
            return AuthorityStrandedObservationResponseV1(disposition="recorded")

    response = asyncio.run(
        transport._dispatch(_stranded_envelope(), authenticate, cast(Any, Service()), None, None)
    )

    assert json.loads(response) == {
        "status": "ok",
        "value": {
            "disposition": "recorded",
            "objects": [],
            "schema": "external-boot-authority-stranded-observation-response-v1",
        },
    }
    assert str(seen[0][1].activation_id).endswith("0003")


def test_stranded_observation_on_a_service_without_it_is_not_configured() -> None:
    async def authenticate(_credential: SecretStr) -> AuthenticatedPeer:
        return AuthenticatedPeer("worker")

    response = asyncio.run(
        transport._dispatch(_stranded_envelope(), authenticate, cast(Any, object()), None, None)
    )

    assert json.loads(response) == {"category": "provider-not-configured", "status": "error"}


def test_stranded_observation_refuses_a_peer_supplied_fact_at_encode() -> None:
    with pytest.raises(ValueError, match="invalid-request|validation"):
        encode_request_envelope(
            "observe-stranded-activation",
            {
                "activation_id": "00000000-0000-4000-8000-000000000003",
                "domain_name": "chosen-by-the-peer",
            },
            "credential",
        )


def test_config_helper_keeps_the_system_manifest_below_tmp_path(tmp_path: Path) -> None:
    # The default state directory is the installed authority's; a provisioned host denies it.
    config = _config(tmp_path, _tls_material(tmp_path, "authority-a"))

    assert config.authority_system_manifest.is_relative_to(tmp_path)
