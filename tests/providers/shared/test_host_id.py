"""How a read of the KDIVE host ID is judged (ADR-0903)."""

from __future__ import annotations

from uuid import UUID

import libvirt
import pytest

from kdive.providers.infra.reaping import HostIdProblem
from kdive.providers.shared.host_id import HOST_ID_POOL, read_host_id
from tests.support.host_id import FakePool, HostIdPools

_ID = UUID(int=7)


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (_ID, _ID),
        (libvirt.VIR_ERR_NO_STORAGE_POOL, HostIdProblem.MISSING),
        (libvirt.VIR_ERR_NO_SUPPORT, HostIdProblem.UNREADABLE),
        (libvirt.VIR_ERR_SYSTEM_ERROR, HostIdProblem.UNREADABLE),
        (libvirt.VIR_ERR_NO_CONNECT, HostIdProblem.UNREADABLE),
        (libvirt.VIR_ERR_ACCESS_DENIED, HostIdProblem.UNREADABLE),
    ],
)
def test_only_a_clear_answer_means_missing(
    answer: UUID | int, expected: UUID | HostIdProblem
) -> None:
    conn = HostIdPools(answer)
    assert read_host_id(conn, "host-a") == expected
    assert conn.looked_up == [HOST_ID_POOL]


def test_a_pool_that_vanishes_during_the_read_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = HostIdPools(_ID)
    gone = HostIdPools(libvirt.VIR_ERR_NO_STORAGE_POOL)
    monkeypatch.setattr(
        FakePool, "UUIDString", lambda _self: gone.storagePoolLookupByName("x").UUIDString()
    )
    assert read_host_id(conn, "host-a") is HostIdProblem.MISSING
