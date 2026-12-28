"""Get the identity of this start of the server or reconciler from the service witness (#3989)."""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import socket

from pydantic import SecretStr

import kdive.config as config
from kdive.config.core_settings import SERVICE_RUN_SOCKET
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.security.secrets.secret_registry import SecretRegistry

# Longer than the witness needs to connect and to end two earlier runs that are blocked.
_SECONDS = 30.0
_PR_SET_DUMPABLE = 4  # from linux/prctl.h

_log = logging.getLogger(__name__)


async def request_service_run(secret_registry: SecretRegistry) -> SecretStr | None:
    """Have this start recorded and return its secret, or ``None`` where nothing records it.

    Call it before the process starts any other: the secret is handed out only once per start.

    Raises:
        CategorizedError: The start was not recorded. The unit then tries again.
    """
    path = config.get(SERVICE_RUN_SOCKET)
    if path is None:
        _log.info("no service witness is configured; this start has no recorded service run")
        return None
    try:
        _hide_memory()
        reply = await asyncio.to_thread(_ask, path)
        credential = reply.get("credential")
        problem = reply.get("error", "the reply has no credential")
    except (OSError, ValueError) as exc:
        credential, problem = None, f"no usable reply ({type(exc).__name__})"
    if not credential:
        raise CategorizedError(
            f"the service witness did not record this start: {problem}",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={
                "variable": SERVICE_RUN_SOCKET.name,
                "suggest": (
                    "check that Postgres is reachable from this host, then read "
                    "journalctl -u 'kdive-service-witness@*'"
                ),
            },
        )
    secret_registry.register(credential, scope=None)
    return SecretStr(credential)


def _hide_memory() -> None:
    """Keep the secret out of core dumps and from other processes of the same account."""
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "PR_SET_DUMPABLE failed")


def _ask(path: str) -> dict[str, str]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(_SECONDS)
        connection.connect(path)
        connection.sendall(b"start\n")
        with connection.makefile("rb") as lines:
            reply = json.loads(lines.readline(4096))
    if not isinstance(reply, dict):
        raise ValueError("the reply is not an object")
    return reply
