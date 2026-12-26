"""scripts/operations/host-id.sh against a stub virsh that keeps one pool in a file (ADR-0903)."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import pytest

from kdive.providers.shared.host_id import HOST_ID_POOL

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "operations" / "host-id.sh"
_OWN = str(UUID(int=1))
_OTHER = str(UUID(int=2))

# "$STATE" holds the UUID of the one pool; "$STATE.fail" makes every call fail,
# "$STATE.nodefine" only the definition.
_VIRSH = """
[ -e "$STATE.fail" ] && { echo "error: failed to connect" >&2; exit 1; }
echo "$*" >>"$STATE.calls"
case "$*" in
*pool-list*) echo default; [ -e "$STATE" ] && echo kdive-host-id; exit 0 ;;
*pool-uuid*) cat "$STATE" ;;
*pool-undefine*) rm "$STATE" ;;
*pool-define*)
  [ -e "$STATE.nodefine" ] && { echo "error: disk full" >&2; exit 1; }
  [ -e "$STATE" ] && { echo "error: pool already exists with uuid" >&2; exit 1; }
  sed -n 's/.*<uuid>\\(.*\\)<.uuid>.*/\\1/p' >"$STATE" ;;
esac
"""


@dataclass
class Host:
    root: Path

    @property
    def pool(self) -> Path:
        return self.root / "pool"

    def run(self, *args: str, piped: bool = False) -> subprocess.CompletedProcess[str]:
        bash = shutil.which("bash")
        assert bash is not None
        command = [bash, "-s", "--", *args] if piped else [bash, str(SCRIPT), *args]
        return subprocess.run(
            command,
            env={"PATH": f"{self.root / 'bin'}:/usr/bin:/bin", "STATE": str(self.pool)},
            input=SCRIPT.read_text() if piped else None,
            capture_output=True,
            text=True,
            check=False,
        )


@pytest.fixture
def host(tmp_path: Path) -> Host:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("virsh", _VIRSH), ("systemd-id128", f"echo {_OWN}")):
        (bindir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bindir / name).chmod(0o755)
    return Host(tmp_path)


@pytest.mark.parametrize("piped", [False, True])
def test_ensure_creates_the_id_once_and_show_prints_it(host: Host, piped: bool) -> None:
    assert host.run("show").returncode == 1
    created = host.run("ensure", piped=piped)
    assert (created.returncode, created.stdout) == (0, "KDIVE host ID created\n")
    assert host.pool.read_text().strip() == _OWN
    assert host.run("ensure", piped=piped).stdout == "KDIVE host ID present\n"
    assert host.run("show").stdout.strip() == _OWN
    assert host.run("renew").stdout == "KDIVE host ID present\n"


def test_a_copied_id_is_kept_until_renew(host: Host) -> None:
    host.pool.write_text(_OTHER)
    for action in ("ensure", "show"):
        refused = host.run(action)
        assert refused.returncode == 1
        assert "another machine" in refused.stderr and "renew" in refused.stderr
        assert _OTHER not in refused.stdout + refused.stderr
    assert host.pool.read_text() == _OTHER
    assert host.run("renew").returncode == 0
    assert host.pool.read_text().strip() == _OWN


def test_an_interrupted_renew_is_repaired_by_a_second_one(host: Host) -> None:
    host.pool.write_text(_OTHER)
    blocked = Path(f"{host.pool}.nodefine")
    blocked.touch()
    failed = host.run("renew")
    assert failed.returncode == 1
    assert "disk full" in failed.stderr and "run the same command again" in failed.stderr
    assert not host.pool.exists()
    blocked.unlink()
    assert host.run("renew").returncode == 0
    assert host.pool.read_text().strip() == _OWN


@pytest.mark.parametrize("action", ["ensure", "show", "renew"])
def test_an_unreachable_libvirt_is_not_a_missing_id(host: Host, action: str) -> None:
    Path(f"{host.pool}.fail").touch()
    failed = host.run(action)
    assert failed.returncode == 1
    assert "cannot list the storage pools" in failed.stderr
    assert not host.pool.exists()


def test_connect_names_the_libvirt(host: Host) -> None:
    assert "--connect 'test:///x' ensure" in host.run("--connect", "test:///x", "show").stderr
    assert host.run("--connect", "test:///x", "ensure").returncode == 0
    calls = Path(f"{host.pool}.calls").read_text().splitlines()
    assert calls and all(call.startswith("-q -c test:///x ") for call in calls)


@pytest.mark.parametrize(
    "uri",
    ["qemu+ssh://host-b.example/system", "qemu://host-b.example/system", "qemu+tls:///system"],
)
def test_the_libvirt_of_another_machine_is_refused(host: Host, uri: str) -> None:
    refused = host.run("--connect", uri, "renew")
    assert refused.returncode == 1
    assert "not on this machine" in refused.stderr
    assert not Path(f"{host.pool}.calls").exists()


@pytest.mark.parametrize("args", [(), ("other",), ("ensure", "show")])
def test_a_wrong_call_does_nothing(host: Host, args: tuple[str, ...]) -> None:
    assert "usage" in host.run(*args).stderr
    assert not host.pool.exists()


def test_the_script_and_the_reader_use_the_same_pool_name() -> None:
    assert f"pool={HOST_ID_POOL}\n" in SCRIPT.read_text()
