"""What local-libvirt can prove about a change whose worker lost touch with it (#3940)."""

from __future__ import annotations

import os

import libvirt
import pytest

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.local_libvirt.change_recovery import build_change_recovery, reply_lost


class _Error(libvirt.libvirtError):
    def __init__(self, domain: int, message: str = "end of file while reading data") -> None:
        self.err = (libvirt.VIR_ERR_INTERNAL_ERROR, domain, message, 2, None, None, None, 0, 0)

    def __str__(self) -> str:
        return self.err[2]


@pytest.mark.parametrize(
    ("uri", "endpoint"),
    [
        ("qemu:///system", "qemu:///system"),
        ("qemu+unix:///system", "qemu+unix:///system"),
        (
            "qemu+unix:///session?socket=/run/kdive/libvirt-sock",
            "qemu+unix:///session?socket=/run/kdive/libvirt-sock",
        ),
        ("qemu:///session", f"qemu:///session uid={os.getuid()}"),
    ],
)
def test_a_daemon_on_this_host_is_named(uri: str, endpoint: str) -> None:
    recovery = build_change_recovery(uri)
    assert recovery is not None and recovery.local_endpoint == endpoint


@pytest.mark.parametrize(
    "uri",
    [
        "qemu+ssh://user@host-b/system",
        "qemu+tls://host-b/system",
        "qemu://host-b/system",
        "qemu+tcp:///system",
        "qemu+ssh:///system",
        "",
        "a-configured-alias",
    ],
)
def test_a_daemon_that_may_be_elsewhere_is_not_recoverable(uri: str) -> None:
    assert build_change_recovery(uri) is None


def _wrapped(cause: Exception) -> CategorizedError:
    error = CategorizedError("destroy failed", category=ErrorCategory.INFRASTRUCTURE_FAILURE)
    error.__cause__ = cause
    return error


def test_only_a_broken_connection_loses_the_reply() -> None:
    lost = _Error(libvirt.VIR_FROM_RPC)
    assert reply_lost(lost)
    assert reply_lost(_wrapped(lost)), "the provider wraps libvirt's errors"
    assert reply_lost(_wrapped(_wrapped(lost)))
    refused = _Error(libvirt.VIR_FROM_RPC, "Failed to connect socket to '/run/x': refused")
    assert not reply_lost(refused), "nothing was sent"
    assert not reply_lost(_Error(libvirt.VIR_FROM_QEMU))
    assert not reply_lost(_wrapped(OSError("disk full")))


def test_a_cycle_of_causes_ends() -> None:
    first, second = ValueError("a"), ValueError("b")
    first.__cause__, second.__cause__ = second, first
    assert not reply_lost(first)
