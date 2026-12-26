"""qemu+tls:// connection lifecycle for the remote-libvirt provider (ADR-0077).

Mutual TLS, fail-closed: the worker presents a client cert and verifies the libvirtd
server cert against the configured CA + hostname; ``no_verify`` and ``tls_priority`` are
forbidden. Because
``SecretBackend.resolve`` returns strings while libvirt's TLS client reads on-disk
files, each op materializes the resolved cert/key/CA into a private per-op pkipath
(dir ``0700``, files ``0600``), points the URI at it via ``?pkipath=``, and deletes
the directory on every exit path. The on-disk lifetime, not text masking, is the
control for the private key (it is consumed by the TLS layer and never echoed).
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast
from urllib.parse import quote, urlsplit, urlunsplit

import libvirt

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.remote_libvirt.config import RemoteLibvirtConfig
from kdive.providers.remote_libvirt.connection.uri_validation import (
    reportable_remote_uri,
    validate_remote_uri,
)
from kdive.security.secrets.paths import PathSafetyError
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.security.secrets.secrets import SecretBackend, secret_backend_from_env

if TYPE_CHECKING:
    from kdive.providers.remote_libvirt.config import TlsCertRefs

# libvirt resolves exactly these names inside a pkipath.
_CLIENT_CERT_NAME = "clientcert.pem"
_CLIENT_KEY_NAME = "clientkey.pem"  # pragma: allowlist secret - libvirt file name
_CA_CERT_NAME = "cacert.pem"
_log = logging.getLogger(__name__)


class ClosableConn(Protocol):
    """The minimum any plane's connection slice must satisfy: per-op close.

    ``close()`` is typed as returning ``object`` because libvirt's own ``virConnect.close()``
    returns an ``int`` status. Every caller discards it, so the protocol only has to admit a
    return value, not require it be ``None`` — which no real libvirt connection satisfies.
    """

    def close(self) -> object: ...


class _LibvirtConn(Protocol):
    """The slice of a libvirt connection discovery uses (duck-typed seam)."""

    def getInfo(self) -> list[Any]: ...  # noqa: N802 - libvirt binding name
    def getCapabilities(self) -> str: ...  # noqa: N802 - libvirt binding name
    def getDomainCapabilities(  # noqa: N802 - libvirt binding name
        self,
        emulatorbin: str | None = None,
        arch: str | None = None,
        machine: str | None = None,
        virttype: str | None = None,
        flags: int = 0,
    ) -> str: ...
    def close(self) -> None: ...


type OpenConnection = Callable[[str], _LibvirtConn]


def open_libvirt_protocol[C: ClosableConn](uri: str) -> C:
    """Open libvirt and narrow the binding object to a provider-local connection slice."""
    # libvirt-python's runtime object is duck-typed but its generated type does not
    # structurally match our narrow protocols. Keep the cast at the host seam; callers
    # receive only the operations their plane needs.
    return cast("C", libvirt.open(uri))


def compose_pkipath_uri(uri: str, pkipath: Path) -> str:
    """Append ``pkipath=<dir>`` to the URI query, preserving existing parameters.

    ``/`` stays literal (``safe='/'``) so the value is valid whether or not the
    consumer percent-unescapes query parameters; ``mkdtemp`` paths contain no
    reserved characters that would need escaping.
    """
    parsed = urlsplit(uri)
    pki_param = f"pkipath={quote(str(pkipath), safe='/')}"
    query = f"{parsed.query}&{pki_param}" if parsed.query else pki_param
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, parsed.fragment))


def _write_private(path: Path, value: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value)


@contextmanager
def materialized_pkipath(
    secret_backend: SecretBackend, refs: TlsCertRefs, *, base_dir: Path | None = None
) -> Generator[Path]:
    """Resolve the cert/key/CA refs into a private per-op pkipath; delete on every exit.

    The directory is ``0700`` (``mkdtemp``), files ``0600``. Resolution goes through
    ``SecretBackend`` so each value registers into the redaction registry before use
    (defense-in-depth, ADR-0027); the primary control is the bounded on-disk lifetime.
    A cleanup failure is logged at error level rather than raised, so it never
    replaces the op's typed in-flight error; the residue is bounded by worker-local
    storage (ADR-0077).

    Raises:
        CategorizedError: ``CONFIGURATION_ERROR`` when a ref cannot be resolved
            (missing file, escapes the secrets root, oversized) — mapped from
            ``PathSafetyError`` so the platform's typed taxonomy holds; the message
            names the refs, never the values.
    """
    try:
        client_cert = secret_backend.resolve(refs.client_cert_ref)
        client_key = secret_backend.resolve(refs.client_key_ref)
        ca_cert = secret_backend.resolve(refs.ca_cert_ref)
    except PathSafetyError as exc:
        raise CategorizedError(
            f"remote-libvirt TLS secret refs {refs.client_cert_ref!r}/"
            f"{refs.client_key_ref!r}/{refs.ca_cert_ref!r} could not be resolved: {exc}",
            category=ErrorCategory.CONFIGURATION_ERROR,
        ) from exc
    try:
        pkipath = Path(tempfile.mkdtemp(prefix="kdive-remote-pki-", dir=base_dir))
    except OSError as exc:
        raise CategorizedError(
            f"could not create a private pkipath directory: {exc}",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
        ) from exc
    try:
        try:
            _write_private(pkipath / _CLIENT_CERT_NAME, client_cert)
            _write_private(pkipath / _CLIENT_KEY_NAME, client_key)
            _write_private(pkipath / _CA_CERT_NAME, ca_cert)
        except OSError as exc:
            raise CategorizedError(
                f"could not materialize TLS material into pkipath {pkipath}: {exc}",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            ) from exc
        yield pkipath
    finally:
        try:
            shutil.rmtree(pkipath)
        except OSError:
            _log.exception(
                "failed to delete pkipath %s; private key material may remain on disk",
                pkipath,
            )


@contextmanager
def remote_connection[C: ClosableConn](
    config: RemoteLibvirtConfig,
    secret_backend: SecretBackend,
    *,
    open_connection: Callable[[str], C],
    pki_base_dir: Path | None = None,
) -> Generator[C]:
    """Open a mutual-TLS libvirt connection for one op; close it and the pkipath after.

    Generic over the connection slice: each plane injects an opener typed to the
    protocol it needs (discovery's ``_LibvirtConn``, provisioning's wider slice) and
    gets the same materialize→connect→cleanup lifecycle.

    Raises:
        CategorizedError: ``CONFIGURATION_ERROR`` for an unsafe URI or unresolvable
            secret refs, or ``TRANSPORT_FAILURE`` when the TLS connect or close fails.
    """
    validate_remote_uri(config.uri)
    reportable = reportable_remote_uri(config.uri)
    with materialized_pkipath(secret_backend, config.cert_refs, base_dir=pki_base_dir) as pki:
        uri = compose_pkipath_uri(config.uri, pki)
        try:
            conn = open_connection(uri)
        except libvirt.libvirtError as exc:
            raise CategorizedError(
                f"qemu+tls connect to {reportable!r} failed",
                category=ErrorCategory.TRANSPORT_FAILURE,
                details={"uri": reportable},
            ) from exc
        try:
            yield conn
        finally:
            if sys.exc_info()[0] is None:
                try:
                    conn.close()
                except libvirt.libvirtError as exc:
                    raise CategorizedError(
                        f"qemu+tls connection close for {reportable!r} failed",
                        category=ErrorCategory.TRANSPORT_FAILURE,
                        details={"uri": reportable},
                    ) from exc
            else:
                _close_best_effort(conn)


def _close_best_effort(conn: ClosableConn) -> None:
    try:
        conn.close()
    except libvirt.libvirtError:
        _log.warning("remote-libvirt connection close failed during cleanup", exc_info=True)


@dataclass(frozen=True)
class RemoteLibvirtConnections[C: ClosableConn]:
    """Shared dependency bundle for remote-libvirt provider libvirt connections."""

    config_factory: Callable[[], RemoteLibvirtConfig]
    open_connection: Callable[[str], C]
    secret_backend_factory: Callable[[], SecretBackend]
    pki_base_dir: Path | None = None
    configs_factory: Callable[[], list[RemoteLibvirtConfig]] | None = None

    def config(self) -> RemoteLibvirtConfig:
        """Return the current remote-libvirt operator configuration (the per-op single host)."""
        return self.config_factory()

    def configs(self) -> list[RemoteLibvirtConfig]:
        """Return every declared host's config for fleet-wide callers (reapers).

        Defaults to the single :meth:`config` host when no fleet factory is bound, so per-op
        single-host bundles need not declare one.
        """
        if self.configs_factory is not None:
            return self.configs_factory()
        return [self.config_factory()]

    def connection(self, config: RemoteLibvirtConfig) -> AbstractContextManager[C]:
        """Open one connection with the shared TLS materialization lifecycle."""
        return remote_connection(
            config,
            self.secret_backend_factory(),
            open_connection=self.open_connection,
            pki_base_dir=self.pki_base_dir,
        )


def remote_libvirt_connections[C: ClosableConn](
    *,
    secret_registry: SecretRegistry,
    config_factory: Callable[[], RemoteLibvirtConfig],
    open_connection: Callable[[str], C],
    secret_backend_factory: Callable[[], SecretBackend] | None = None,
    pki_base_dir: Path | None = None,
    configs_factory: Callable[[], list[RemoteLibvirtConfig]] | None = None,
) -> RemoteLibvirtConnections[C]:
    """Build the shared remote-libvirt connection dependency bundle.

    ``configs_factory`` (optional) supplies the whole declared fleet for host-agnostic callers
    (the reconciler reapers fan out over it); per-op single-host callers omit it and the bundle's
    :meth:`RemoteLibvirtConnections.configs` falls back to the single :meth:`config` host.
    """
    secret_backend_factory = secret_backend_factory or (
        lambda: secret_backend_from_env(registry=secret_registry)
    )
    return RemoteLibvirtConnections(
        config_factory=config_factory,
        open_connection=open_connection,
        secret_backend_factory=secret_backend_factory,
        pki_base_dir=pki_base_dir,
        configs_factory=configs_factory,
    )


def open_libvirt(uri: str) -> _LibvirtConn:
    """The production opener (live-host path; unit tests inject a fake)."""
    return open_libvirt_protocol(uri)
