"""The KDIVE host ID: how it is derived and how a read is judged (ADR-0903)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from uuid import UUID

import libvirt
import pytest

from kdive.providers.infra.reaping import HostIdProblem
from kdive.providers.shared import host_id
from kdive.providers.shared.host_id import (
    HOST_ID_POOL,
    host_id_of,
    host_id_of_this_machine,
    read_host_id,
)
from tests.support.host_id import FakePool, HostIdPools

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "operations" / "host-id.sh"
_MACHINE = UUID("0123456789abcdef0123456789abcdef")


def test_the_id_of_a_known_machine() -> None:
    derived = host_id_of(_MACHINE)
    assert derived == UUID("bd67582f-dd28-466f-92f0-72ee426c2c54")
    assert derived.version == 4


@pytest.mark.skipif(shutil.which("systemd-id128") is None, reason="systemd-id128 is not installed")
def test_the_script_and_the_reader_derive_the_same_id() -> None:
    found = re.search(r"^application_id=(\S+)$", _SCRIPT.read_text(), re.MULTILINE)
    assert found is not None
    application = found.group(1)
    assert UUID(application) == host_id._APPLICATION_ID
    shown = subprocess.run(
        ["systemd-id128", "machine-id", f"--app-specific={application}", "--uuid"],
        capture_output=True,
        text=True,
        check=False,
    )
    if shown.returncode:
        pytest.skip("this machine has no usable machine ID")
    assert UUID(shown.stdout.strip()) == host_id_of_this_machine()


@pytest.mark.parametrize("text", [None, "", "uninitialized\n"])
def test_a_machine_without_a_machine_id_has_no_id(tmp_path: Path, text: str | None) -> None:
    path = tmp_path / "machine-id"
    if text is not None:
        path.write_text(text)
    assert host_id_of_this_machine(path) is None


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (host_id_of(_MACHINE), host_id_of(_MACHINE)),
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
    conn = HostIdPools(host_id_of(_MACHINE))
    gone = HostIdPools(libvirt.VIR_ERR_NO_STORAGE_POOL)
    monkeypatch.setattr(
        FakePool, "UUIDString", lambda _self: gone.storagePoolLookupByName("x").UUIDString()
    )
    assert read_host_id(conn, "host-a") is HostIdProblem.MISSING
