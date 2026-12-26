"""Remote-libvirt reconciler ``InfraReaper`` adapter (ADR-0111, #1429).

Realizes the reconciler's :class:`~kdive.providers.infra.reaping.InfraReaper` port over the
``qemu+tls://`` remote-libvirt fleet, so a remote-only deployment sees its own leaked domains.

``list_owned`` fans out over the whole declared fleet with :func:`map_over_fleet`. A domain is
KDIVE's by its metadata tag, else by its ``kdive-<uuid>`` name: the same predicate that
:class:`~kdive.providers.local_libvirt.discovery.LocalLibvirtDiscovery` applies. A host that
cannot be reached or listed is logged and has no entry. The ownership predicate is unit-tested
directly with fakes.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Collection
from typing import Protocol
from uuid import UUID

import libvirt

from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.infra.reaping import HostDomains, OwnedDomain
from kdive.providers.remote_libvirt.config import RemoteLibvirtConfig
from kdive.providers.remote_libvirt.connection.transport import RemoteLibvirtConnections
from kdive.providers.remote_libvirt.connection.uri_validation import reportable_remote_uri
from kdive.providers.remote_libvirt.reaping.connections import (
    map_over_fleet,
    open_libvirt_reaper,
    remote_libvirt_reaper_connections,
)
from kdive.providers.shared.host_id import HostIdPool, read_host_id
from kdive.providers.shared.libvirt_xml import KDIVE_METADATA_NS, parse_metadata_system_id
from kdive.providers.shared.runtime_paths import system_id_from_domain_name
from kdive.security.secrets.secret_registry import SecretRegistry

_log = logging.getLogger(__name__)


class _Domain(Protocol):
    """The domain slice the reaper reads (duck-typed seam)."""

    def name(self) -> str: ...
    def metadata(self, kind: int, uri: str | None, flags: int) -> str: ...


class _ReaperConn(Protocol):
    """The connection slice the reaper needs (list + close)."""

    def listAllDomains(self, flags: int = 0) -> list[_Domain]: ...  # noqa: N802 - binding name
    def storagePoolLookupByName(self, name: str) -> HostIdPool: ...  # noqa: N802 - binding name
    def close(self) -> None: ...


type OpenReaperConnection = Callable[[str], _ReaperConn]


def _uuid_or_none(value: str) -> UUID | None:
    """Parse ``value`` to a ``UUID``; an empty or invalid string is ``None`` (never raises)."""
    try:
        return UUID(value)
    except ValueError:
        return None


def _name_fallback(name: str) -> OwnedDomain | None:
    """A convention-named domain with no usable tag is ours; else it is foreign and skipped.

    The System id is left ``None``: a name finds a domain but does not prove whose it is (ADR-0111).
    """
    if system_id_from_domain_name(name) is None:
        return None
    return OwnedDomain(name=name, system_id=None)


def _owned_domain(domain: _Domain) -> OwnedDomain | None:
    """Resolve one domain to an ``OwnedDomain``, or ``None`` when it is not kdive-owned.

    Ownership is the kdive metadata tag when present, else the ``kdive-<uuid>`` naming
    convention (ADR-0111) — the same predicate ``LocalLibvirtDiscovery.list_owned`` applies. A
    tagged System id is authoritative; an empty/malformed tag or an absent tag falls back to the
    naming convention. A domain that is neither tagged nor convention-named is skipped.
    """
    name = domain.name()
    try:
        meta = domain.metadata(libvirt.VIR_DOMAIN_METADATA_ELEMENT, KDIVE_METADATA_NS, 0)
    except libvirt.libvirtError as exc:
        if exc.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN_METADATA:
            return _name_fallback(name)  # no tag → try the naming convention
        raise _infra("reading domain metadata", domain=name) from exc
    tagged = parse_metadata_system_id(meta)
    if tagged is None:
        return _name_fallback(name)  # empty/malformed tag → naming convention
    return OwnedDomain(name=name, system_id=_uuid_or_none(tagged))


def list_host_owned(conn: _ReaperConn) -> list[OwnedDomain]:
    """Return one host's kdive-owned domains in the reconciler ``OwnedDomain`` shape."""
    owned: list[OwnedDomain] = []
    for domain in conn.listAllDomains(0):
        entry = _owned_domain(domain)
        if entry is not None:
            owned.append(entry)
    return owned


class RemoteLibvirtInfraReaper:
    """List KDIVE domains across the remote-libvirt fleet (the reconciler seam)."""

    def __init__(
        self,
        *,
        secret_registry: SecretRegistry,
        connections: RemoteLibvirtConnections[_ReaperConn] | None = None,
    ) -> None:
        self._connections = connections or remote_libvirt_reaper_connections(
            secret_registry=secret_registry,
            open_connection=open_libvirt_reaper,
        )

    @classmethod
    def from_env(cls, *, secret_registry: SecretRegistry) -> RemoteLibvirtInfraReaper:
        """Build from the shared worker env; opens no connection here."""
        return cls(secret_registry=secret_registry)

    async def list_owned(
        self, registered: Collection[tuple[ResourceKind, str]] = ()
    ) -> list[HostDomains]:
        """List the KDIVE domains of each declared host that answers (offloaded)."""
        del registered
        return await asyncio.to_thread(self._list_blocking)

    def _list_blocking(self) -> list[HostDomains]:  # pragma: no cover - live_vm thread body
        listed = map_over_fleet(self._connections, _host_domains, operation="leaked-domain list")
        return [host for host in listed if host is not None]


def _host_domains(conn: _ReaperConn, config: RemoteLibvirtConfig) -> HostDomains | None:
    """List one host, or return ``None``, so that its fault does not hide the other hosts."""
    label = reportable_remote_uri(config.uri)
    try:
        domains = tuple(list_host_owned(conn))
    except CategorizedError, libvirt.libvirtError:
        _log.warning("reconciler: could not list the domains of %s", label, exc_info=True)
        return None
    return HostDomains(
        ResourceKind.REMOTE_LIBVIRT,
        domains,
        host_uri=config.uri,
        label=label,
        host_id=read_host_id(conn, label),
    )


def _infra(verb: str, **details: str) -> CategorizedError:
    return CategorizedError(
        f"libvirt error {verb}",
        category=ErrorCategory.INFRASTRUCTURE_FAILURE,
        details=dict(details),
    )


__all__ = [
    "OpenReaperConnection",
    "RemoteLibvirtInfraReaper",
    "list_host_owned",
]
