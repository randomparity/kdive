"""What can be proved about a local-libvirt change after its worker lost touch with it (#3940)."""

from __future__ import annotations

import os
from urllib.parse import parse_qs, urlsplit

import libvirt

from kdive.providers.core.runtime import ChangeRecovery


def is_on_this_host(uri: str) -> bool:
    """Whether the libvirt daemon of ``uri`` runs on the host of this process."""
    parts = urlsplit(uri)
    transport = parts.scheme.partition("+")[2]
    return bool(parts.scheme) and not parts.netloc and transport in ("", "unix")


def build_change_recovery(uri: str) -> ChangeRecovery | None:
    """Return the recovery facts for ``uri``, or ``None`` if its daemon runs on another host."""
    if not is_on_this_host(uri):
        return None
    parts = urlsplit(uri)
    endpoint = uri
    if parts.path == "/session" and "socket" not in parse_qs(parts.query):
        endpoint = f"{uri} uid={os.getuid()}"  # Each user has a session daemon of their own.
    return ChangeRecovery(endpoint, reply_lost)


def reply_lost(exc: BaseException) -> bool:
    """Return whether libvirt lost the connection after a request may have been sent.

    A request goes on running in the daemon without its caller. libvirt's own errors, and a refused
    connection, are definite: nothing is still running.
    """
    seen: set[int] = set()
    error: BaseException | None = exc
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, libvirt.libvirtError) and (
            error.get_error_domain() == libvirt.VIR_FROM_RPC
            and not (error.get_error_message() or "").startswith("Failed to connect socket")
        ):
            return True
        error = error.__cause__ or error.__context__
    return False
