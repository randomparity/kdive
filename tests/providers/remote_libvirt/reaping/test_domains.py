"""Unit tests for the remote-libvirt leaked-domain reaper (ADR-0111, #1429).

The libvirt I/O is ``live_vm``-gated; these cover the ownership predicate directly
(synchronous, fully hermetic) plus the fleet fan-out over fakes — an unreachable host must be
isolated, and so must one whose listing fails.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import cast
from uuid import UUID

import libvirt
import pytest

from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.infra.reaping import HostIdProblem, InfraReaper, OwnedDomain
from kdive.providers.remote_libvirt.config import RemoteLibvirtConfig, TlsCertRefs
from kdive.providers.remote_libvirt.connection.transport import remote_libvirt_connections
from kdive.providers.remote_libvirt.lifecycle.xml import overlay_volume_name
from kdive.providers.remote_libvirt.reaping.domains import (
    OpenReaperConnection,
    RemoteLibvirtInfraReaper,
    _owned_domain,
    _ReaperConn,
    list_host_owned,
)
from kdive.providers.shared.libvirt_xml import KDIVE_METADATA_NS
from kdive.providers.shared.runtime_paths import domain_name_for
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.providers.remote_libvirt.conftest import libvirt_error
from tests.support.host_id import FakePool, HostIdPools

_SID = UUID("00000000-0000-0000-0000-0000000000dd")
_DOMAIN = domain_name_for(_SID)
_OVERLAY = overlay_volume_name(_SID)
_CERT_REFS = TlsCertRefs(
    client_cert_ref="secret://client-cert",
    client_key_ref="secret://client-key",  # pragma: allowlist secret
    ca_cert_ref="secret://ca-cert",
)
_METADATA_ERROR = libvirt_error(libvirt.VIR_ERR_NO_DOMAIN_METADATA)
_NO_DOMAIN = libvirt_error(libvirt.VIR_ERR_NO_DOMAIN)


def _list(conn: _FakeConn) -> list[OwnedDomain]:
    # The fakes duck-type the reaper's private conn slice; cast at the seam (list invariance).
    return list_host_owned(cast("_ReaperConn", conn))


def test_reaper_satisfies_the_infra_reaper_port() -> None:
    reaper = RemoteLibvirtInfraReaper.from_env(secret_registry=SecretRegistry())
    assert isinstance(reaper, InfraReaper)


# --- ownership predicate ------------------------------------------------------------------


def test_owned_domain_uses_the_metadata_tag_when_present() -> None:
    domain = _FakeDomain(_DOMAIN, metadata=f"<system>{_SID}</system>")
    owned = _owned_domain(domain)
    assert owned is not None
    assert owned.name == _DOMAIN
    assert owned.system_id == _SID


def test_owned_domain_uses_grouped_metadata_fragment_before_name_fallback() -> None:
    tagged = UUID("00000000-0000-0000-0000-0000000000ee")
    domain = _FakeDomain(_DOMAIN, metadata=f"<domain><system>{tagged}</system></domain>")
    owned = _owned_domain(domain)
    assert owned is not None
    assert owned.name == _DOMAIN
    assert owned.system_id == tagged


def test_owned_domain_falls_back_to_the_naming_convention_without_a_tag() -> None:
    # No kdive metadata element, but the name matches kdive-<uuid>: still ours, system_id
    # deferred to the reconciler's name resolution (surfaced as None here).
    domain = _FakeDomain(_DOMAIN, metadata_error=_METADATA_ERROR)
    owned = _owned_domain(domain)
    assert owned is not None
    assert owned.name == _DOMAIN
    assert owned.system_id is None


def test_owned_domain_falls_back_when_the_tag_is_empty() -> None:
    domain = _FakeDomain(_DOMAIN, metadata="<system></system>")
    owned = _owned_domain(domain)
    assert owned is not None
    assert owned.system_id is None


def test_owned_domain_skips_a_foreign_untagged_domain() -> None:
    # Neither tagged nor kdive-<uuid> named → not ours → never reaped.
    domain = _FakeDomain("someone-elses-vm", metadata_error=_METADATA_ERROR)
    assert _owned_domain(domain) is None


def test_owned_domain_ignores_the_build_vm_naming_form() -> None:
    # kdive-build-<uuid> is an in-flight build VM (own sweep), not a leaked System domain.
    domain = _FakeDomain(f"kdive-build-{_SID}", metadata_error=_METADATA_ERROR)
    assert _owned_domain(domain) is None


def test_owned_domain_surfaces_a_non_absence_metadata_error() -> None:
    domain = _FakeDomain(_DOMAIN, metadata_error=libvirt_error(libvirt.VIR_ERR_INTERNAL_ERROR))
    with pytest.raises(CategorizedError) as raised:
        _owned_domain(domain)
    assert raised.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert raised.value.details == {"domain": _DOMAIN}


def test_list_host_owned_filters_to_kdive_domains() -> None:
    mine = _FakeDomain(_DOMAIN, metadata_error=_METADATA_ERROR)
    foreign = _FakeDomain("postgres-vm", metadata_error=_METADATA_ERROR)
    conn = _FakeConn(domains=[mine, foreign])
    owned = _list(conn)
    assert [d.name for d in owned] == [_DOMAIN]


# --- fleet fan-out ------------------------------------------------------------------------


def test_list_owned_fans_out_over_the_fleet(tmp_path: Path) -> None:
    conn_a = _FakeConn(domains=[_FakeDomain(_DOMAIN, metadata_error=_METADATA_ERROR)])
    other = domain_name_for(UUID("11111111-1111-1111-1111-111111111111"))
    conn_b = _FakeConn(domains=[_FakeDomain(other, metadata_error=_METADATA_ERROR)])
    reaper = _fleet_reaper(
        {"qemu+tls://host-a.example/system": conn_a, "qemu+tls://host-b.example/system": conn_b},
        tmp_path,
    )

    owned = asyncio.run(reaper.list_owned())

    assert {(host.host_uri, tuple(d.name for d in host.domains)) for host in owned} == {
        ("qemu+tls://host-a.example/system", (_DOMAIN,)),
        ("qemu+tls://host-b.example/system", (other,)),
    }
    assert {host.kind for host in owned} == {ResourceKind.REMOTE_LIBVIRT}
    assert conn_a.closed and conn_b.closed


def test_list_owned_isolates_an_unreachable_host(tmp_path: Path) -> None:
    # Host A is unreachable (connect raises); host B is still listed. Host A is absent from the
    # answer and not listed as empty: an empty listing would say that its domains are gone.
    reachable = _FakeConn(domains=[_FakeDomain(_DOMAIN, metadata_error=_METADATA_ERROR)])
    reaper = _fleet_reaper(
        {"qemu+tls://host-b.example/system": reachable},
        tmp_path,
        unreachable=("qemu+tls://host-a.example/system",),
    )

    owned = asyncio.run(reaper.list_owned())

    assert [(host.host_uri, [d.name for d in host.domains]) for host in owned] == [
        ("qemu+tls://host-b.example/system", [_DOMAIN])
    ]


@pytest.mark.parametrize("fault", ["domains", "metadata"])
def test_list_owned_isolates_a_host_whose_listing_fails(tmp_path: Path, fault: str) -> None:
    error = libvirt_error(libvirt.VIR_ERR_INTERNAL_ERROR)
    broken = _FakeConn(domains=[_FakeDomain(_DOMAIN, metadata_error=error)])
    if fault == "domains":
        broken.list_error = error
    healthy = _FakeConn(domains=[_FakeDomain(_DOMAIN, metadata_error=_METADATA_ERROR)])
    reaper = _fleet_reaper(
        {"qemu+tls://host-a.example/system": broken, "qemu+tls://host-b.example/system": healthy},
        tmp_path,
    )

    owned = asyncio.run(reaper.list_owned())

    assert [(host.host_uri, [d.name for d in host.domains]) for host in owned] == [
        ("qemu+tls://host-b.example/system", [_DOMAIN])
    ]


def test_the_reportable_uri_names_a_host_in_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    broken = _FakeConn()
    broken.list_error = libvirt_error(libvirt.VIR_ERR_INTERNAL_ERROR)
    configured = "qemu+tls://someone@host-b.example/system?keepalive_interval=5"
    reaper = _fleet_reaper(
        {"qemu+tls://someone@host-a.example/system": broken, configured: _FakeConn()}, tmp_path
    )

    (listed,) = asyncio.run(reaper.list_owned())

    assert "qemu+tls://host-a.example/system" in caplog.text
    assert "someone" not in caplog.text
    # The configured URI still finds the host's row; the label is what the sweep logs.
    assert (listed.host_uri, listed.label) == (configured, "qemu+tls://host-b.example/system")


def test_a_failed_id_read_does_not_hide_the_domains(tmp_path: Path) -> None:
    with_id, without, broken = (
        _FakeConn(domains=[_FakeDomain(_DOMAIN, metadata_error=_METADATA_ERROR)]) for _ in range(3)
    )
    with_id.pools = HostIdPools(_SID)
    broken.pools = HostIdPools(libvirt.VIR_ERR_NO_SUPPORT)
    conns = (("a", with_id), ("b", without), ("c", broken))
    reaper = _fleet_reaper(
        {f"qemu+tls://host-{name}.example/system": conn for name, conn in conns}, tmp_path
    )

    listed = asyncio.run(reaper.list_owned())

    assert [host.host_id for host in listed] == [
        _SID,
        HostIdProblem.MISSING,
        HostIdProblem.UNREADABLE,
    ]
    assert [len(host.domains) for host in listed] == [1, 1, 1]


# --- fakes --------------------------------------------------------------------------------


class _SecretBackend:
    def resolve(self, ref: str) -> str:
        return f"PEM::{ref}"


class _FakeDomain:
    def __init__(
        self,
        name: str,
        *,
        metadata: str | None = None,
        metadata_error: libvirt.libvirtError | None = None,
    ) -> None:
        self._name = name
        self._metadata = metadata
        self._metadata_error = metadata_error

    def name(self) -> str:
        return self._name

    def metadata(self, kind: int, uri: str | None, flags: int) -> str:
        del kind, flags
        assert uri == KDIVE_METADATA_NS
        if self._metadata_error is not None:
            raise self._metadata_error
        assert self._metadata is not None
        return self._metadata


class _FakeConn:
    def __init__(
        self,
        *,
        domains: list[_FakeDomain] | None = None,
    ) -> None:
        self.domains = {d.name(): d for d in (domains or [])}
        self.closed = False
        self.list_error: libvirt.libvirtError | None = None
        self.pools = HostIdPools()

    def listAllDomains(self, flags: int = 0) -> list[_FakeDomain]:  # noqa: N802
        del flags
        if self.list_error is not None:
            raise self.list_error
        return list(self.domains.values())

    def storagePoolLookupByName(self, name: str) -> FakePool:  # noqa: N802
        return self.pools.storagePoolLookupByName(name)

    def close(self) -> None:
        self.closed = True


def _fleet_reaper(
    conns_by_uri: dict[str, _FakeConn],
    pki_base_dir: Path,
    *,
    unreachable: tuple[str, ...] = (),
) -> RemoteLibvirtInfraReaper:
    configs = [
        RemoteLibvirtConfig(uri=uri, cert_refs=_CERT_REFS, concurrent_allocation_cap=1)
        for uri in (*conns_by_uri, *unreachable)
    ]

    def open_connection(uri: str) -> _FakeConn:
        for base in unreachable:
            if uri.startswith(base):
                raise libvirt_error(libvirt.VIR_ERR_INTERNAL_ERROR)
        for base, conn in conns_by_uri.items():
            if uri.startswith(base):
                return conn
        raise AssertionError(f"unexpected uri {uri!r}")

    return RemoteLibvirtInfraReaper(
        secret_registry=SecretRegistry(),
        connections=remote_libvirt_connections(
            secret_registry=SecretRegistry(),
            config_factory=lambda: configs[0],
            open_connection=cast("OpenReaperConnection", open_connection),
            secret_backend_factory=_SecretBackend,
            pki_base_dir=pki_base_dir,
            configs_factory=lambda: configs,
        ),
    )
