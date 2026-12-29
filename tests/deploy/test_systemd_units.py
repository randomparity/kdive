"""Structural checks on the shipped systemd units.

`systemd-analyze verify` needs systemd and is environment-gated; these unit-file
assertions run everywhere and lock in the backend-retry contract (ADR-0114 §4).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from kdive.mcp.tools.debug.operations.runtime import _SHUTDOWN_S
from kdive.processes.lifecycle.systemd.systemd_worker_lifecycle import (
    _REQUEST_SECONDS,
    _STOP_SECONDS,
)
from kdive.providers.local_libvirt.settings import LIBVIRT_BOOT_WINDOW_S

SYSTEM = Path(__file__).resolve().parents[2] / "deploy" / "systemd" / "system"
SERVICES = ("kdive-server", "kdive-worker", "kdive-reconciler")
LIVE_WORKER = SYSTEM / "kdive-live-worker@.service"
LIVE_SOCKET = SYSTEM / "kdive-live-worker-lifecycle.socket"
LIVE_SERVICE = SYSTEM / "kdive-live-worker-lifecycle@.service"
AUTHORITY_SERVICE = SYSTEM / "kdive-external-boot-authority.service"


@pytest.mark.parametrize("name", SERVICES)
def test_system_unit_has_retry_contract(name: str) -> None:
    text = (SYSTEM / f"{name}.service").read_text()
    assert "Restart=on-failure" in text
    assert "RestartSec=" in text
    assert "After=network-online.target" in text
    assert "EnvironmentFile=" in text
    assert "User=kdive" in text


@pytest.mark.parametrize("name", SERVICES)
def test_system_unit_exec_matches_process(name: str) -> None:
    text = (SYSTEM / f"{name}.service").read_text()
    process = name.removeprefix("kdive-")
    assert f"-m kdive {process}" in text


def test_live_worker_unit_pins_retained_slot_contract() -> None:
    text = LIVE_WORKER.read_text(encoding="utf-8")
    expected = (
        "User=kdive-worker-%i",
        "SupplementaryGroups=kdive-live-libvirt",
        "EnvironmentFile=/var/lib/kdive/live-workers/slots/%i/worker.env",
        "LoadCredential=worker-incarnation:"
        "/var/lib/kdive/live-workers/slots/%i/worker-incarnation.credential",
        "ExecStart=/usr/local/libexec/kdive-live-worker-gate %i",
        "Restart=no",
        "KillMode=control-group",
        "ExitType=cgroup",
        "RemainAfterExit=yes",
    )
    for directive in expected:
        assert directive in text
    assert "\nUMask=" not in text


def test_live_worker_start_limit_fits_the_lifecycle_request_deadline() -> None:
    # One start request can stop the old fleet, wait for one gate that never reports ready,
    # and roll the new fleet back. All of it must fit the request deadline.
    lines = LIVE_WORKER.read_text(encoding="utf-8").splitlines()
    limits = [line.partition("=")[2] for line in lines if line.startswith("TimeoutStartSec=")]
    assert len(limits) == 1
    assert int(limits[0]) + 2 * _STOP_SECONDS < _REQUEST_SECONDS


@pytest.mark.parametrize(
    "unit",
    (
        LIVE_WORKER,
        SYSTEM / "kdive-worker.service",
        SYSTEM.parent / "user" / "kdive-worker.service",
    ),
    ids=("live", "system", "user"),
)
def test_worker_stop_limit_is_finite_and_outlasts_the_default_boot_window(unit: Path) -> None:
    # #3996: a stop must not kill a provision that is waiting for its first boot.
    lines = unit.read_text(encoding="utf-8").splitlines()
    limits = [line.partition("=")[2] for line in lines if line.startswith("TimeoutStopSec=")]
    window = LIBVIRT_BOOT_WINDOW_S.default
    assert window is not None
    assert len(limits) == 1
    assert int(limits[0]) > int(window)  # plain seconds, so never "infinity"


@pytest.mark.parametrize(
    "unit", ("system/kdive-server", "system/kdive-live-server", "user/kdive-server")
)
def test_a_server_has_time_to_end_its_debug_sessions(unit: str) -> None:
    lines = (SYSTEM.parent / f"{unit}.service").read_text(encoding="utf-8").splitlines()
    assert "KillMode=mixed" in lines  # systemd would otherwise end gdb at the same time
    (limit,) = [line.partition("=")[2] for line in lines if line.startswith("TimeoutStopSec=")]
    assert int(limit) >= _SHUTDOWN_S + 20  # for the requests before and the records after


def test_live_lifecycle_socket_accepts_two_root_control_connections() -> None:
    text = LIVE_SOCKET.read_text(encoding="utf-8")
    for directive in (
        "ListenStream=/run/kdive/live-worker-lifecycle.sock",
        "SocketUser=root",
        "SocketGroup=kdive-live-control",
        "SocketMode=0660",
        "Accept=yes",
        "MaxConnections=2",
    ):
        assert directive in text


def test_live_lifecycle_service_uses_only_installed_root_witness() -> None:
    text = LIVE_SERVICE.read_text(encoding="utf-8")
    expected = (
        "User=root",
        "Group=root",
        "EnvironmentFile=/etc/kdive/live-worker-lifecycle.conf",
        "LoadCredential=witness-dsn:/etc/kdive/credentials/live-worker-witness.dsn",
        "StandardInput=socket",
        "StandardOutput=socket",
        "ExecStart=/usr/local/libexec/kdive-live-worker-lifecycle",
    )
    for directive in expected:
        assert directive in text
    assert text.count("ExecStart=") == 1


def test_external_boot_authority_unit_is_isolated_and_supervised() -> None:
    text = AUTHORITY_SERVICE.read_text(encoding="utf-8")
    for directive in (
        "Type=notify",
        "NotifyAccess=main",
        "After=systemd-tmpfiles-setup.service",
        "Wants=systemd-tmpfiles-setup.service",
        "User=kdive-provider-authority",
        "Group=kdive-provider-authority",
        "EnvironmentFile=/etc/kdive/provider-authority.env",
        "LoadCredential=database-dsn:/etc/kdive/credentials/provider-authority/database-dsn",
        "LoadCredential=service-credential:/etc/kdive/credentials/provider-authority/service-credential",
        "LoadCredential=server-certificate:/etc/kdive/credentials/provider-authority/server-certificate",
        "LoadCredential=server-ca:/etc/kdive/credentials/provider-authority/server-ca",
        "LoadCredential=worker-client-ca:/etc/kdive/credentials/provider-authority/worker-client-ca",
        "LoadCredential=health-client-certificate:/etc/kdive/credentials/provider-authority/health-client-certificate",
        "LoadCredential=health-client-key:/etc/kdive/credentials/provider-authority/health-client-key",
        "ExecStart=/opt/kdive-provider-authority/.venv/bin/python "
        "-m kdive external-boot-authority-host",
        "Restart=on-failure",
        "RestartSec=5s",
        "WatchdogSec=90s",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        "PrivateDevices=yes",
        "RestrictAddressFamilies=AF_UNIX",
        "ReadWritePaths=/var/lib/kdive/provider-authority/journal",
        "ReadWritePaths=/run/kdive/provider-authority/request",
    ):
        assert directive in text
    assert "service-credential:" in text
    assert "remote-module-preparations" not in text
    assert "sentinel" not in text


def _directives(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line and not line.startswith("#")]


def test_service_runs_are_recorded_by_the_witness_and_the_unit_itself() -> None:
    drop_in = _directives(SYSTEM / "kdive-service-run.conf")
    witness_socket = _directives(SYSTEM / "kdive-service-witness.socket")
    path = "/run/kdive/service-witness.sock"
    assert f"ListenStream={path}" in witness_socket
    assert f"Environment=KDIVE_SERVICE_RUN_SOCKET={path}" in drop_in
    # Only these units hold the group, so no local account can take up the connections.
    assert {"SocketGroup=kdive-service-run", "SocketMode=0660"} <= set(witness_socket)
    assert "SupplementaryGroups=kdive-service-run" in drop_in
    assert {"StartLimitIntervalSec=0", "RestartSteps=4", "RestartMaxDelaySec=30"} <= set(drop_in)
    assert "EnvironmentFile=-/etc/kdive/%N.env" in drop_in  # each service has its own login
    # Without "+": this command needs no root.
    assert "ExecStopPost=-/usr/local/libexec/kdive-service-run-end" in drop_in


@pytest.mark.parametrize("service", ["server", "reconciler"])
def test_the_live_units_run_the_launch_file_as_the_operator(service: str) -> None:
    unit = _directives(SYSTEM / f"kdive-live-{service}.service")
    launch = f"/run/kdive/live-stack/{service}"
    assert {
        "User=@OPERATOR@",
        "Type=exec",  # a start fails when the program cannot be run
        f"ExecStart=/bin/bash {launch}",
        f"AssertPathExists={launch}",
        "Restart=on-failure",
        "RestartSec=5",
    } <= set(unit)
    # The launch file is gone after a reboot, so a start at boot could only fail.
    assert "[Install]" not in unit


def test_the_polkit_rule_names_two_units_and_three_actions() -> None:
    """The hosted lifecycle proof asks a real polkit; this pins what the rule lists."""
    rule = (SYSTEM.parent / "polkit/50-kdive-live-stack.rules").read_text(encoding="utf-8")
    lists = [re.findall(r'"([^"]+)"', found) for found in re.findall(r"\[(.*?)\]", rule)]
    assert lists == [
        ["kdive-live-server.service", "kdive-live-reconciler.service"],
        ["start", "stop", "restart"],
    ]
    assert re.findall(r'== "([^"]+)"', rule) == ["org.freedesktop.systemd1.manage-units"]
    assert re.findall(r'isInGroup\("([^"]+)"\)', rule) == ["kdive-live-control"]
    assert rule.count("polkit.Result.YES") == 1
    assert "||" not in rule


def test_the_service_witness_takes_nothing_from_an_environment_file() -> None:
    unit = _directives(SYSTEM / "kdive-service-witness@.service")
    assert not [line for line in unit if line.startswith(("Environment", "PassEnvironment"))]
    assert {
        "User=root",
        "StandardInput=socket",
        "StandardOutput=journal",
        "ExecStart=/usr/local/libexec/kdive-service-witness",
        "StateDirectory=kdive-service-witness",
        "StateDirectoryMode=0700",
        "RuntimeMaxSec=60",
        "NoNewPrivileges=yes",
        "CapabilityBoundingSet=",
        # "yes" would close /root, and the database client then cannot use TLS.
        "ProtectHome=tmpfs",
    } <= set(unit)
