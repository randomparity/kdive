"""Unit tests for native authority carrier inputs; these are not native evidence."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.log import JsonFormatter
from kdive.mcp.responses import ToolResponse
from tests.db.external_boot_authority_support import _RoleDsns
from tests.jobs.handlers.external_boot.seeding import seed_case
from tests.jobs.handlers.external_boot.vehicle import build_vehicle
from tests.live_vm import installed_local_authority_support as carrier
from tests.live_vm.installed_local_authority_support import (
    CONFIG_ENV,
    NativeAuthorityConfig,
    NormalOperationJobs,
    OwnedResource,
    ResourceLedger,
    RunningJobClaim,
    arm_fault_barrier,
    assert_root_release_completion,
    drive_normal_operations,
    hide_authority_journal_lane,
    load_config,
    provision_authority_fixture,
    release_fault_barrier,
    remove_authority_fixture,
    require_authority_artifact_confinement,
    require_deployed_revision,
    require_evidence_read_access,
    require_fault_barrier,
    require_installed_authority_routes,
    require_journal_inventory_refusal,
    restart_authority_after_fault,
    restore_after_journal_inventory_refusal,
    restore_authority_journal_lane,
    wait_for_fault_barrier,
)


def _document(tmp_path: Path) -> Path:
    path = tmp_path / "carrier.json"
    path.write_text(
        json.dumps(
            {
                "installed_revision": "1" * 40,
                "system_id": str(uuid4()),
                "project": "kdive-2151-project",
                "ownership_prefix": "kdive-2151-" + "1" * 12 + "-" + "2" * 8,
                "authority_service": "kdive-external-boot-authority.service",
                "barrier_socket": "/run/kdive/provider-authority/proof-control/control.sock",
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def test_absent_trigger_is_the_only_skip_state() -> None:
    assert load_config({}) is None


def test_complete_owner_only_config_loads(tmp_path: Path) -> None:
    path = _document(tmp_path)
    config = load_config({CONFIG_ENV: str(path)})
    assert config is not None
    assert config.ownership_prefix.startswith("kdive-2151-")


def test_set_trigger_with_unsafe_or_partial_config_fails(tmp_path: Path) -> None:
    path = _document(tmp_path)
    path.chmod(0o644)
    with pytest.raises(ValueError, match="unsafe metadata"):
        load_config({CONFIG_ENV: str(path)})
    path.chmod(0o600)
    value = json.loads(path.read_text(encoding="utf-8"))
    del value["system_id"]
    path.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(ValueError):
        load_config({CONFIG_ENV: str(path)})


def test_ledger_rejects_unowned_and_cleans_exact_reverse_order() -> None:
    prefix = "kdive-2151-" + "1" * 12 + "-" + "2" * 8
    ledger = ResourceLedger(prefix)
    domain = OwnedResource(kind="domain", identity=f"{prefix}-domain")
    volume = OwnedResource(kind="volume", identity=f"{prefix}-volume")
    ledger.record(domain)
    ledger.record(volume)
    with pytest.raises(ValueError, match="outside"):
        ledger.record(OwnedResource(kind="domain", identity="unrelated-domain"))
    removed: list[OwnedResource] = []
    ledger.cleanup(removed.append)
    assert removed == [volume, domain]


def test_ledger_scopes_authority_fixture_entries_to_the_configured_system() -> None:
    prefix = "kdive-2151-" + "1" * 12 + "-" + "2" * 8
    system_id = uuid4()
    ledger = ResourceLedger(prefix, fixture_system=system_id)
    owned = OwnedResource(kind="authority-fixture", identity=f"kdive-{system_id}")
    ledger.record(owned)
    with pytest.raises(ValueError, match="outside"):
        ledger.record(OwnedResource(kind="authority-fixture", identity=f"kdive-{uuid4()}"))
    with pytest.raises(ValueError, match="outside"):
        ResourceLedger(prefix).record(owned)
    assert ledger.resources == (owned,)


def test_missing_fault_barrier_fails_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
        barrier_socket=Path("/run/kdive/provider-authority/proof-control/control.sock"),
    )

    def refuse(*_argv: str) -> str:
        raise subprocess.CalledProcessError(1, "proof socket metadata")

    monkeypatch.setattr(carrier, "_output", refuse)
    with pytest.raises(RuntimeError, match="no deterministic provider-effect barrier"):
        require_fault_barrier(config)


def test_fault_barrier_metadata_is_checked_by_root_not_the_denied_control_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
        barrier_socket=Path("/run/kdive/provider-authority/proof-control/control.sock"),
    )
    calls: list[tuple[str, ...]] = []

    def denied_stat(*_args: object, **_kwargs: object) -> object:
        raise PermissionError("private authority directory")

    def output(*argv: str) -> str:
        calls.append(argv)
        return ""

    monkeypatch.setattr(Path, "stat", denied_stat)
    monkeypatch.setattr(carrier, "_output", output)
    assert require_fault_barrier(config) == config.barrier_socket
    assert len(calls) == 1
    assert calls[0][:4] == ("sudo", "-n", "/usr/bin/python3", "-c")


def test_fault_barrier_client_arms_and_releases_only_the_configured_system(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    socket_path = tmp_path / "control.sock"
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
        barrier_socket=Path("/run/kdive/provider-authority/proof-control/control.sock"),
    )
    requests: list[dict[str, str]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        requests.append(json.loads(cast(bytes, kwargs["input"])))
        response = (
            b'{"state":"armed"}' if requests[-1]["action"] == "arm" else b'{"state":"released"}'
        )
        return subprocess.CompletedProcess(argv, 0, response, b"")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(carrier, "require_fault_barrier", lambda _config: socket_path)
    run_id = str(uuid4())
    arm_fault_barrier(config, run_id, "activate", "after-provider")
    release_fault_barrier(config)

    assert requests == [
        {
            "action": "arm",
            "system_id": str(config.system_id),
            "run_id": run_id,
            "operation": "activate",
            "checkpoint": "after-provider",
        },
        {"action": "release"},
    ]


def test_fault_barrier_config_refuses_caller_selected_destination(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="fixed authority proof socket"):
        NativeAuthorityConfig(
            installed_revision="1" * 40,
            system_id=uuid4(),
            project="kdive-2151-project",
            ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
            authority_service="kdive-external-boot-authority.service",
            barrier_socket=tmp_path / "caller-selected.sock",
        )


def test_fault_barrier_waits_for_reached_state_then_restarts_only_configured_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    responses = iter(({"state": "armed"}, {"state": "reached"}))
    commands: list[tuple[str, ...]] = []

    monkeypatch.setattr(carrier, "fault_barrier_request", lambda *_args: next(responses))
    monkeypatch.setattr(carrier.time, "sleep", lambda _seconds: None)
    wait_for_fault_barrier(config)

    def output(*argv: str) -> str:
        commands.append(argv)
        return "active" if argv[:2] == ("systemctl", "is-active") else ""

    monkeypatch.setattr(carrier, "_output", output)
    restart_authority_after_fault(config)
    assert commands == [
        ("sudo", "-n", "systemctl", "restart", config.authority_service),
        ("systemctl", "is-active", config.authority_service),
    ]


def test_journal_loss_helper_moves_only_the_configured_lane_and_restores_exact_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    requests: list[dict[str, str]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert argv[:4] == ["sudo", "-n", "/usr/bin/python3", "-c"]
        request = json.loads(cast(bytes, kwargs["input"]))
        requests.append(request)
        response = (
            {"device": "1", "inode": "2", "size": "3", "digest": "sha256:" + "a" * 64}
            if request["action"] == "hide"
            else {"state": "restored"}
        )
        return subprocess.CompletedProcess(argv, 0, json.dumps(response).encode(), b"")

    monkeypatch.setattr(subprocess, "run", run)
    lane = hide_authority_journal_lane(config)
    restore_authority_journal_lane(config, lane)

    assert requests == [
        {"action": "hide", "system_id": str(config.system_id)},
        {
            "action": "restore",
            "system_id": str(config.system_id),
            "device": "1",
            "inode": "2",
            "size": "3",
            "digest": "sha256:" + "a" * 64,
        },
    ]


def test_journal_lane_hold_is_outside_the_inventoried_journal_root() -> None:
    """The startup refusal must be caused by the absent lane, not an unknown hold file."""
    assert 'hold_root = "/var/lib/kdive/provider-authority"' in carrier._JOURNAL_LANE_CLIENT
    assert "dst_dir_fd=hold_fd" in carrier._JOURNAL_LANE_CLIENT
    assert "src_dir_fd=hold_fd, dst_dir_fd=root_fd" in carrier._JOURNAL_LANE_CLIENT
    assert "os.fsync(root_fd)\n        os.fsync(hold_fd)" in carrier._JOURNAL_LANE_CLIENT


def test_journal_loss_helper_refuses_an_unverified_or_unrestored_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(argv, 0, b'{"device":"1","inode":"2"}', b"")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(AssertionError, match="journal lane proof is malformed"):
        hide_authority_journal_lane(config)


def test_journal_refusal_requires_the_inventory_mismatch_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 1, b"", b"other failure"),
    )
    monkeypatch.setattr(carrier, "_output", lambda *_argv: "other-failure")

    with pytest.raises(AssertionError, match="inventory-mismatch"):
        require_journal_inventory_refusal(config)


def test_journal_restoration_stops_a_failed_authority_before_restoring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    proof = carrier.JournalLaneProof("1", "2", "3", "sha256:" + "a" * 64)
    events: list[str] = []

    monkeypatch.setattr(
        carrier, "require_journal_inventory_refusal", lambda _config: events.append("refused")
    )
    monkeypatch.setattr(
        carrier, "stop_authority_after_inventory_refusal", lambda _config: events.append("stopped")
    )

    def restore(_config: NativeAuthorityConfig, _proof: carrier.JournalLaneProof) -> None:
        assert events == ["refused", "stopped"], "restore raced the failed authority"
        events.append("restored")

    def restart(_config: NativeAuthorityConfig) -> None:
        assert events == ["refused", "stopped", "restored"], "restart preceded restoration"
        events.append("restarted")

    monkeypatch.setattr(
        carrier,
        "restore_authority_journal_lane",
        restore,
    )
    monkeypatch.setattr(
        carrier,
        "restart_authority_after_fault",
        restart,
    )

    restore_after_journal_inventory_refusal(config, proof)

    assert events == ["refused", "stopped", "restored", "restarted"]


def test_normal_driver_uses_public_tools_and_drains_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del tmp_path
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    calls: list[tuple[str, dict[str, object]]] = []
    drained: list[tuple[str, str]] = []

    class Client:
        async def call_tool(self, name: str, **args: object) -> ToolResponse:
            calls.append((name, args))
            ids = {
                "investigations.open": "11111111-1111-1111-1111-111111111111",
                "runs.create": "22222222-2222-2222-2222-222222222222",
                "runs.install": "33333333-3333-3333-3333-333333333333",
                "runs.boot": "44444444-4444-4444-4444-444444444444",
                "runs.release_external_boot": "55555555-5555-5555-5555-555555555555",
            }
            return ToolResponse.success(ids[name], "running")

    async def uploaded(_client: object, *, run_id: str, **_kwargs: object) -> None:
        calls.append(("upload-build", {"run_id": run_id}))

    async def drained_job(
        _client: object, phase_name: str, job_id: str, **_kwargs: object
    ) -> ToolResponse:
        drained.append((phase_name, job_id))
        return ToolResponse.success(job_id, "succeeded")

    monkeypatch.setattr(
        "tests.live_vm.installed_local_authority_support.build_and_upload_kernel", uploaded
    )
    monkeypatch.setattr("tests.live_vm.installed_local_authority_support.drain_job", drained_job)
    ledger = ResourceLedger(config.ownership_prefix)
    result = asyncio.run(
        drive_normal_operations(cast(Any, Client()), config, ledger, guest_arch="x86_64")
    )

    assert result == NormalOperationJobs(
        investigation_id="11111111-1111-1111-1111-111111111111",
        run_id="22222222-2222-2222-2222-222222222222",
        activate_job_id="44444444-4444-4444-4444-444444444444",
        release_job_id="55555555-5555-5555-5555-555555555555",
    )
    assert [name for name, _ in calls] == [
        "investigations.open",
        "runs.create",
        "upload-build",
        "runs.install",
        "runs.boot",
        "runs.release_external_boot",
    ]
    assert [phase for phase, _ in drained] == ["install", "activate", "release"]
    assert [resource.kind for resource in ledger.resources] == ["investigation", "run"]


@pytest.mark.parametrize("guest_arch", ["x86_64", "ppc64le"])
def test_normal_driver_uploads_a_kernel_for_the_recorded_guest_arch(
    guest_arch: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The Run's build profile and the uploaded kernel tar must name the same arch: a ppc64le
    # Run given an x86_64 tar looks for arch/x86/boot/bzImage and cannot pass (#2767).
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    profiles: list[object] = []
    uploads: list[dict[str, object]] = []

    class Client:
        async def call_tool(self, name: str, **args: object) -> ToolResponse:
            if name == "runs.create":
                profiles.append(args["build_profile"])
            return ToolResponse.success("11111111-1111-1111-1111-111111111111", "running")

    async def uploaded(_client: object, **kwargs: object) -> None:
        uploads.append(kwargs)

    async def drained_job(_client: object, _phase: str, job_id: str, **_: object) -> ToolResponse:
        return ToolResponse.success(job_id, "succeeded")

    monkeypatch.setattr(
        "tests.live_vm.installed_local_authority_support.build_and_upload_kernel", uploaded
    )
    monkeypatch.setattr("tests.live_vm.installed_local_authority_support.drain_job", drained_job)
    ledger = ResourceLedger(config.ownership_prefix)
    asyncio.run(drive_normal_operations(cast(Any, Client()), config, ledger, guest_arch=guest_arch))

    assert profiles == [{"schema_version": 1, "arch": guest_arch}]
    assert [upload["arch"] for upload in uploads] == [guest_arch]


@pytest.mark.parametrize("with_initrd", [False, True])
def test_activation_forwards_the_initrd_request_to_the_upload(
    with_initrd: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Remote external boot refuses a build without an initrd (#3323), so the caller chooses it.
    uploads: list[dict[str, object]] = []

    class Client:
        async def call_tool(self, name: str, **args: object) -> ToolResponse:
            del name, args
            return ToolResponse.success("11111111-1111-1111-1111-111111111111", "running")

    async def uploaded(_client: object, **kwargs: object) -> None:
        uploads.append(kwargs)

    async def drained_job(_client: object, _phase: str, job_id: str, **_: object) -> ToolResponse:
        return ToolResponse.success(job_id, "succeeded")

    monkeypatch.setattr(carrier, "build_and_upload_kernel", uploaded)
    monkeypatch.setattr(carrier, "drain_job", drained_job)
    prefix = "kdive-2151-" + "1" * 12 + "-" + "2" * 8
    asyncio.run(
        carrier.start_external_boot_activation(
            cast(Any, Client()),
            ResourceLedger(prefix),
            project="kdive-2151-project",
            system_id=str(uuid4()),
            label=prefix,
            require_kdump=False,
            guest_arch="x86_64",
            with_initrd=with_initrd,
        )
    )

    assert [upload["with_initrd"] for upload in uploads] == [with_initrd]


def test_normal_driver_waits_out_a_system_job_before_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A console_rotate queued during the boot can still hold the System when the boot job
    # succeeds; the release conflict names it for jobs.wait, and release is then retried.
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    releases: list[str] = []
    drained: list[tuple[str, str]] = []
    holder = "66666666-6666-6666-6666-666666666666"

    class Client:
        async def call_tool(self, name: str, **args: object) -> ToolResponse:
            del args
            if name == "runs.release_external_boot":
                releases.append(name)
                if len(releases) == 1:
                    return ToolResponse.failure(
                        "22222222-2222-2222-2222-222222222222",
                        ErrorCategory.CONFLICT,
                        detail="a queued or running job holds this System",
                        suggested_next_actions=["jobs.wait"],
                        data={"reason": "system_job_active", "job_ids": [holder]},
                    )
                return ToolResponse.success("55555555-5555-5555-5555-555555555555", "running")
            return ToolResponse.success("11111111-1111-1111-1111-111111111111", "running")

    async def uploaded(_client: object, **_kwargs: object) -> None:
        return None

    async def drained_job(
        _client: object, phase_name: str, job_id: str, **_kwargs: object
    ) -> ToolResponse:
        drained.append((phase_name, job_id))
        return ToolResponse.success(job_id, "succeeded")

    monkeypatch.setattr(
        "tests.live_vm.installed_local_authority_support.build_and_upload_kernel", uploaded
    )
    monkeypatch.setattr("tests.live_vm.installed_local_authority_support.drain_job", drained_job)
    ledger = ResourceLedger(config.ownership_prefix)
    result = asyncio.run(
        drive_normal_operations(cast(Any, Client()), config, ledger, guest_arch="x86_64")
    )

    assert len(releases) == 2
    assert ("release", holder) in drained
    assert result.release_job_id == "55555555-5555-5555-5555-555555555555"


def test_deployed_revision_uses_the_actual_active_fixed_worker_slot() -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    seen: list[str] = []

    def fetch(url: str) -> dict[str, object]:
        seen.append(url)
        return {"commit": config.installed_revision}

    require_deployed_revision(
        config,
        "http://127.0.0.1:8000/mcp",
        "kdive-live-worker@2.service loaded active running KDIVE retained live worker slot 2",
        fetch=fetch,
        resolve=lambda commit: commit,
    )

    assert seen == ["http://127.0.0.1:9464/readyz", "http://127.0.0.1:9470/readyz"]


@pytest.mark.parametrize(
    ("target", "reported", "message"),
    [
        ("server", None, "deployed server revision"),
        ("worker", {"commit": "2" * 40}, "deployed worker slot 1 revision"),
    ],
)
def test_deployed_revision_rejects_unknown_or_mismatched_build(
    target: str,
    reported: dict[str, object] | None,
    message: str,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )

    def fetch(url: str) -> dict[str, object] | None:
        if target == "server" or url.endswith(":9465/readyz"):
            return reported
        return {"commit": config.installed_revision}

    with pytest.raises(AssertionError, match=message):
        require_deployed_revision(
            config,
            "http://127.0.0.1:8000/mcp",
            "kdive-live-worker@1.service loaded active running KDIVE retained live worker slot 1",
            fetch=fetch,
            resolve=lambda commit: commit,
        )


def test_deployed_revision_resolves_the_actual_checkout_abbreviation() -> None:
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    config = NativeAuthorityConfig(
        installed_revision=head,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )

    require_deployed_revision(
        config,
        "http://127.0.0.1:8000/mcp",
        "kdive-live-worker@1.service loaded active running KDIVE retained live worker slot 1",
        fetch=lambda _url: {"commit": head[:12]},
    )


def test_installed_route_preflight_requires_exact_active_worker_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    calls: list[tuple[str, ...]] = []

    def output(*argv: str) -> str:
        calls.append(argv)
        return "route-ok"

    monkeypatch.setattr(carrier, "_output", output)
    require_installed_authority_routes(
        config,
        "kdive-live-worker@2.service loaded active running KDIVE retained live worker slot 2",
    )

    assert calls[0][:4] == ("sudo", "-n", "/usr/bin/python3", "-c")
    assert calls[0][-1] == "2"
    assert 'source_root = Path("/opt/kdive")' in carrier._INSTALLED_ROUTE_PREFLIGHT
    assert 'python = source_root / ".venv/bin/python"' in carrier._INSTALLED_ROUTE_PREFLIGHT
    assert "resolved_python = python.resolve(strict=True)" in carrier._INSTALLED_ROUTE_PREFLIGHT
    assert "entry.stat().st_uid != owner_uid" in carrier._INSTALLED_ROUTE_PREFLIGHT


def test_installed_route_preflight_rejects_an_unexpected_root_helper_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    monkeypatch.setattr(carrier, "_output", lambda *_argv: "other")

    with pytest.raises(AssertionError, match="route preflight"):
        require_installed_authority_routes(
            config,
            "kdive-live-worker@1.service loaded active running KDIVE retained live worker slot 1",
        )


def test_exact_worker_hold_requires_retained_invocation_and_pidfd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claim = RunningJobClaim(
        "local-systemd:kdive-live-worker@2.service:" + "a" * 32,
        1,
        datetime.now(UTC),
        datetime.now(UTC),
    )
    seen: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        carrier,
        "_output",
        lambda *argv: (
            seen.append(argv) or json.dumps({"state": "stopped", "invocation_id": "b" * 32})
        ),
    )

    assert carrier.set_exact_worker_hold(claim, "stop") == "b" * 32

    assert seen[0][-2:] == (claim.worker_id, "stop")
    assert 'state.get("phase") != "started"' in carrier._WORKER_HOLD_CLIENT
    assert 'fields["InvocationID"] != state["invocation_id"]' in carrier._WORKER_HOLD_CLIENT
    assert "metadata.st_uid != 0" in carrier._WORKER_HOLD_CLIENT
    assert "stat.S_IMODE(metadata.st_mode) != 0o600" in carrier._WORKER_HOLD_CLIENT
    assert "rechecked != fields" in carrier._WORKER_HOLD_CLIENT
    assert "signal.pidfd_send_signal" in carrier._WORKER_HOLD_CLIENT


def test_stale_provider_proof_accepts_only_derived_subjects_and_installed_sender(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "argv", ["stale-provider-client"])
    with pytest.raises(SystemExit, match="invalid stale-provider proof subject"):
        exec(compile(carrier._STALE_PROVIDER_CLIENT, "<stale-provider-client>", "exec"), {})


def test_stale_provider_embedded_client_executes_complete_valid_setup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import kdive.config as config_registry
    import kdive.jobs.assembly as sender_module
    import kdive.providers.external_boot_authority.journal as journal_module
    import kdive.providers.external_boot_authority.local_client as local_module
    import kdive.providers.external_boot_authority.protocol as protocol_module
    import kdive.security.secrets.secrets as secrets_module
    import kdive.worker_lifecycle.worker_incarnation as incarnation_module

    system_id, run_id, authority_id, job_id = (str(uuid4()) for _ in range(4))
    invocation_id = "b" * 32
    worker = "local-systemd:kdive-live-worker@2.service:" + "a" * 32
    loaded: list[dict[str, str]] = []
    resolved: list[str] = []
    sent: list[tuple[protocol_module.AuthorityMutationRequestV1, float]] = []
    document = "\n".join(
        (
            "KDIVE_DATABASE_URL=postgresql://worker",
            "KDIVE_SECRETS_ROOT=/secrets",
            "KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_INSTANCE=authority-1",  # pragma: allowlist secret
            "KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_REQUEST_SOCKET=/run/authority.sock",
            "KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_SERVER_CA_REF=ca.pem",
            "KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_CLIENT_CERT_REF=cert.pem",
            "KDIVE_WORKER_EXTERNAL_BOOT_AUTHORITY_CLIENT_KEY_REF=key.pem",
            "UNRELATED_CALLER_VALUE=ignored",
        )
    ).encode()
    record = protocol_module.JournalRecordV1(
        sequence=1,
        previous_digest=protocol_module.GENESIS_DIGEST,
        phase=protocol_module.JournalPhase.MUTATION_STARTED,
        authority_id=UUID(authority_id),
        generation=1,
        system_id=UUID(system_id),
        run_id=UUID(run_id),
        activation_id=uuid4(),
        plan_identity="sha256:" + "1" * 64,
        purpose="activate",
        provider_kind="local-libvirt",
        authority_instance="authority-1",
        operation_identity="operation-1",
        operation_digest="sha256:" + "2" * 64,
        operation=protocol_module.AuthorityOperation.ACTIVATE,
        attempt_id=uuid4(),
        expected_source_identity="source",
        intended_target_identity="target",
        recovery_objects=(),
    )

    class FakeJournal:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def load(self) -> tuple[object, ...]:
            return (record,)

        def close(self) -> None:
            return None

    class Backend:
        def resolve(self, ref: str) -> str:
            resolved.append(ref)
            return "material"

    binding = SimpleNamespace(
        server_ca_ref="ca.pem",  # pragma: allowlist secret
        client_cert_ref="cert.pem",
        client_key_ref="key.pem",  # pragma: allowlist secret
    )

    class Sender:
        async def execute_mutation(
            self, request: protocol_module.AuthorityMutationRequestV1, *, deadline: float
        ) -> None:
            sent.append((request, deadline))
            raise CategorizedError(
                "authority: superseded", category=ErrorCategory.INFRASTRUCTURE_FAILURE
            )

    def sender_factory(
        backend: Backend, borrow: Callable[[], SecretStr], *, binding: object
    ) -> Sender:
        assert borrow().get_secret_value() == "actual-projected-credential"
        assert binding is not None
        for ref in ("cert.pem", "key.pem", "ca.pem"):
            backend.resolve(ref)
        return Sender()

    monkeypatch.setattr(
        sys, "argv", ["client", system_id, run_id, worker, invocation_id, authority_id, "1", job_id]
    )
    isolated_environment: dict[str, str] = {}
    monkeypatch.setattr(carrier.os, "environ", isolated_environment)
    monkeypatch.setattr(carrier.os, "open", lambda *_args, **_kwargs: 10)
    monkeypatch.setattr(
        carrier.os,
        "fstat",
        lambda _fd: SimpleNamespace(st_mode=0o100600, st_uid=0, st_nlink=1, st_size=len(document)),
    )
    monkeypatch.setattr(carrier.os, "read", lambda _fd, _size: document)
    monkeypatch.setattr(carrier.os, "close", lambda _fd: None)
    projected_env = (
        b"CREDENTIALS_DIRECTORY="  # pragma: allowlist secret
        b"/run/credentials/live-worker\0"  # pragma: allowlist secret
    )
    monkeypatch.setattr(Path, "read_bytes", lambda self: projected_env)
    monkeypatch.setattr(carrier.pwd, "getpwnam", lambda _name: SimpleNamespace(pw_uid=991))
    monkeypatch.setattr(
        carrier.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            [], 0, f"MainPID=123\nInvocationID={invocation_id}\n", ""
        ),
    )
    monkeypatch.setattr(config_registry, "load", lambda env=None: loaded.append(dict(env or {})))
    monkeypatch.setattr(journal_module, "FileAuthorityJournal", FakeJournal)
    monkeypatch.setattr(local_module, "local_authority_binding", lambda: binding)
    monkeypatch.setattr(secrets_module, "secret_backend_from_env", lambda **_kwargs: Backend())
    monkeypatch.setattr(
        incarnation_module,
        "worker_incarnation_credential",
        lambda path: (
            SecretStr("actual-projected-credential")
            if path == Path("/run/credentials/live-worker/worker-incarnation")
            else pytest.fail("wrong credential projection")
        ),
    )
    monkeypatch.setattr(sender_module, "local_authority_sender_factory", sender_factory)

    exec(compile(carrier._STALE_PROVIDER_CLIENT, "<stale-provider-client>", "exec"), {})

    assert loaded and "UNRELATED_CALLER_VALUE" not in loaded[0]
    assert resolved == ["cert.pem", "key.pem", "ca.pem"]
    assert len(sent) == 1
    assert sent[0][0] == protocol_module.AuthorityMutationRequestV1(
        authority_id=record.authority_id,
        generation=record.generation,
        system_id=record.system_id,
        activation_id=record.activation_id,
        run_id=record.run_id,
        plan_identity=record.plan_identity,
        purpose=record.purpose,
        provider_kind=record.provider_kind,
        authority_instance=record.authority_instance,
        operation_identity=record.operation_identity,
        operation_digest=record.operation_digest,
        operation=record.operation,
        attempt_id=record.attempt_id,
        expected_source_identity=record.expected_source_identity or "",
        intended_target_identity=record.intended_target_identity or "",
        recovery_objects=record.recovery_objects,
    )
    assert isolated_environment == loaded[0]
    assert capsys.readouterr().out == "superseded\n"


def test_stale_commit_wait_requires_exact_invocation_and_job_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = str(uuid4())

    def journal_entry(message: str, *, logger: str = "kdive.jobs.worker") -> str:
        record = logging.LogRecord(logger, logging.WARNING, "", 0, message, (), None)
        return json.dumps({"MESSAGE": JsonFormatter().format(record)}) + "\n"

    responses = iter(
        (
            subprocess.CompletedProcess(
                [],
                0,
                journal_entry(f"external boot job {uuid4()} was reclaimed; result dropped"),
                "",
            ),
            subprocess.CompletedProcess(
                [],
                0,
                journal_entry(f"external boot job {job_id} was reclaimed; result dropped"),
                "",
            ),
        )
    )
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return next(responses)

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(carrier.asyncio, "sleep", no_sleep)
    asyncio.run(carrier.wait_for_stale_worker_commit_observed(job_id, "a" * 32))

    assert len(calls) == 2
    assert calls[0][-1] == "_SYSTEMD_INVOCATION_ID=" + "a" * 32


def test_identity_probe_limits_mutation_to_exact_authority_sentinels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unit coverage mocks subprocesses; only the marked native carrier enforces uid ACLs."""
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    calls: list[tuple[list[str], list[dict[str, str]]]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        entries = json.loads(cast(str, kwargs["input"]))
        calls.append((argv, entries))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    require_authority_artifact_confinement(
        config,
        "kdive-live-worker@2.service loaded active running KDIVE retained live worker slot 2",
    )

    assert [call[0][:4] for call in calls[:2]] == [
        ["sudo", "-n", "-u", "kdive-provider-authority"],
        ["sudo", "-n", "-u", "kdive-worker-2"],
    ]
    assert calls[2][0][:2] == ["/usr/bin/python3", "-c"]
    assert calls[3][0][:4] == ["sudo", "-n", "-u", "kdive-provider-authority"]
    for _argv, entries in calls:
        assert {entry["artifact"] for entry in entries} == {
            f"/var/lib/kdive/provider-authority/rootfs/{config.system_id}-overlay.qcow2",
            f"/var/lib/kdive/provider-authority/console/{config.system_id}.log",
        }
        for entry in entries:
            assert config.ownership_prefix in entry["sentinel"]
            assert config.ownership_prefix in entry["replacement"]


def test_identity_probe_fails_when_a_subordinate_identity_can_bypass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    calls = 0

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(
            argv, 1 if calls == 2 else 0, "", "opened private artifact"
        )

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(AssertionError, match="kdive-worker-1 bypass probe failed"):
        require_authority_artifact_confinement(
            config,
            "kdive-live-worker@1.service loaded active running KDIVE retained live worker slot 1",
        )
    assert calls == 3  # authority creates and removes only its two exact sentinel names.


def test_native_carrier_checks_deployed_builds_before_fixture_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    fixture_called = False

    def output(*argv: str) -> str:
        if argv[:3] == ("sudo", "-n", "cat"):
            return config.installed_revision
        if argv[:2] == ("systemctl", "is-active"):
            return "active"
        return "kdive-live-worker@1.service loaded active running KDIVE retained live worker slot 1"

    async def provision(*_args: object) -> None:
        nonlocal fixture_called
        fixture_called = True

    def reject_before_mutation(*_args: object) -> None:
        raise AssertionError("deployed worker slot 1 revision 'unknown' does not match")

    monkeypatch.setattr(carrier, "load_config", lambda: config)
    monkeypatch.setattr(carrier, "_output", output)
    monkeypatch.setattr(carrier, "require_issuer", lambda: "issuer")
    monkeypatch.setattr(carrier, "require_stack", lambda: "http://127.0.0.1:8000/mcp")
    monkeypatch.setattr(carrier, "require_deployed_revision", reject_before_mutation)
    monkeypatch.setattr(carrier, "provision_authority_fixture", provision)

    with pytest.raises(AssertionError, match="deployed worker slot 1 revision"):
        carrier.run_installed_local_authority_normal_operations()
    assert not fixture_called


def test_native_carrier_probes_identities_after_fixture_before_public_mcp_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    events: list[str] = []

    def output(*argv: str) -> str:
        if argv[:3] == ("sudo", "-n", "cat"):
            return config.installed_revision
        if argv[:2] == ("systemctl", "is-active"):
            return "active"
        return "kdive-live-worker@1.service loaded active running KDIVE retained live worker slot 1"

    async def provision(*_args: object) -> None:
        events.append("fixture")

    def probe(_config: NativeAuthorityConfig, workers: str) -> None:
        assert "kdive-live-worker@1.service" in workers
        events.append("identity-probe")

    class StopBeforeMcpClient:
        @staticmethod
        def over_http(_base_url: str, _token: str) -> object:
            assert events == ["fixture", "identity-probe"]
            raise RuntimeError("stop before public MCP mutation")

    monkeypatch.setattr(carrier, "load_config", lambda: config)
    monkeypatch.setattr(carrier, "_output", output)
    monkeypatch.setattr(carrier, "require_issuer", lambda: "issuer")
    monkeypatch.setattr(carrier, "require_stack", lambda: "http://127.0.0.1:8000/mcp")
    monkeypatch.setattr(carrier, "require_deployed_revision", lambda *_args: None)
    monkeypatch.setattr(carrier, "require_installed_authority_routes", lambda *_args: None)
    monkeypatch.setattr(carrier, "provision_authority_fixture", provision)
    monkeypatch.setattr(carrier, "require_authority_artifact_confinement", probe)
    monkeypatch.setattr(carrier, "LiveStackClient", StopBeforeMcpClient)
    monkeypatch.setattr(carrier, "mint_role_token", lambda *_args, **_kwargs: "token")
    monkeypatch.setattr(
        carrier, "remove_authority_fixture", lambda *_args: events.append("remove-fixture")
    )
    monkeypatch.setenv("KDIVE_DATABASE_URL", "postgresql://fixture")

    with pytest.raises(RuntimeError, match="stop before public MCP mutation"):
        carrier.run_installed_local_authority_normal_operations()
    assert events == ["fixture", "identity-probe", "remove-fixture"]


def test_interrupted_proof_still_removes_the_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    removed: list[object] = []

    async def interrupted() -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(carrier, "remove_authority_fixture", lambda *args: removed.append(args))
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(
            carrier._run_then_remove_fixture(cast(Any, None), cast(Any, None), interrupted())
        )
    assert len(removed) == 1


def test_fixture_cleanup_failure_is_reported_with_the_proof_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    ledger = ResourceLedger(config.ownership_prefix, fixture_system=config.system_id)

    async def failed_proof() -> None:
        raise AssertionError("proof failed")

    def failed_removal(*_args: object) -> None:
        raise RuntimeError("remove failed")

    monkeypatch.setattr(carrier, "remove_authority_fixture", failed_removal)
    with pytest.raises(ExceptionGroup) as raised:
        asyncio.run(carrier._run_then_remove_fixture(config, ledger, failed_proof()))

    assert [str(error) for error in raised.value.exceptions] == ["proof failed", "remove failed"]


def test_native_route_preflight_fails_before_fixture_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    fixture_called = False

    def output(*argv: str) -> str:
        if argv[:3] == ("sudo", "-n", "cat"):
            return config.installed_revision
        if argv[:2] == ("systemctl", "is-active"):
            return "active"
        return "kdive-live-worker@1.service loaded active running KDIVE retained live worker slot 1"

    async def provision(*_args: object) -> None:
        nonlocal fixture_called
        fixture_called = True

    def reject_route(*_args: object) -> None:
        raise RuntimeError("installed server authority route is incomplete")

    monkeypatch.setattr(carrier, "load_config", lambda: config)
    monkeypatch.setattr(carrier, "_output", output)
    monkeypatch.setattr(carrier, "require_issuer", lambda: "issuer")
    monkeypatch.setattr(carrier, "require_stack", lambda: "http://127.0.0.1:8000/mcp")
    monkeypatch.setattr(carrier, "require_deployed_revision", lambda *_args: None)
    monkeypatch.setattr(carrier, "require_installed_authority_routes", reject_route)
    monkeypatch.setattr(carrier, "provision_authority_fixture", provision)

    with pytest.raises(RuntimeError, match="authority route is incomplete"):
        carrier.run_installed_local_authority_normal_operations()
    assert not fixture_called


@pytest.mark.parametrize("proof_fails", [False, True])
@pytest.mark.parametrize("restart_recovery", [False, True])
def test_native_carriers_supply_the_required_cleanup_summary(
    monkeypatch: pytest.MonkeyPatch, restart_recovery: bool, proof_fails: bool
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    investigation_id = f"{config.ownership_prefix}-investigation"
    run_id = str(uuid4())
    cleanup_calls: list[tuple[str, dict[str, object]]] = []
    armed: list[tuple[NativeAuthorityConfig, str, str, str]] = []

    class Client:
        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def call_tool(self, name: str, **kwargs: object) -> ToolResponse:
            cleanup_calls.append((name, kwargs))
            return ToolResponse.success(investigation_id, "closed")

    def remove_fixture(_config: NativeAuthorityConfig, ledger: ResourceLedger) -> None:
        assert ledger.fixture_system == config.system_id
        cleanup_calls.append(("remove-fixture", {}))

    class ClientFactory:
        @staticmethod
        def over_http(_base_url: str, _token: str) -> Client:
            return Client()

    async def provision(*_args: object) -> None:
        return None

    async def completed(_db_url: str, _operations: NormalOperationJobs) -> None:
        if proof_fails:
            raise AssertionError("root release completion is missing")

    async def normal(
        _client: object, _config: NativeAuthorityConfig, ledger: ResourceLedger, *, guest_arch: str
    ) -> NormalOperationJobs:
        ledger.record(OwnedResource(kind="investigation", identity=investigation_id))
        return NormalOperationJobs(investigation_id, run_id, str(uuid4()), str(uuid4()))

    async def activation(
        _client: object,
        ledger: ResourceLedger,
        **_kwargs: object,
    ) -> carrier.ActivationJob:
        ledger.record(OwnedResource(kind="investigation", identity=investigation_id))
        before_activate = cast(Callable[[str], None], _kwargs["before_activate"])
        before_activate(run_id)
        return carrier.ActivationJob(investigation_id, run_id, str(uuid4()))

    async def success(*_args: object, **_kwargs: object) -> ToolResponse:
        return ToolResponse.success(str(uuid4()), "succeeded")

    monkeypatch.setattr(carrier, "load_config", lambda: config)
    monkeypatch.setattr(
        carrier,
        "_output",
        lambda *argv: (
            config.installed_revision
            if argv[:3] == ("sudo", "-n", "cat")
            else (
                "active"
                if argv[:2] == ("systemctl", "is-active")
                else "kdive-live-worker@1.service loaded active running KDIVE slot 1"
            )
        ),
    )
    monkeypatch.setattr(carrier, "require_issuer", lambda: "issuer")
    monkeypatch.setattr(carrier, "require_stack", lambda: "http://127.0.0.1:8000/mcp")
    monkeypatch.setattr(carrier, "require_deployed_revision", lambda *_args: None)
    monkeypatch.setattr(carrier, "require_installed_authority_routes", lambda *_args: None)
    monkeypatch.setattr(carrier, "mint_role_token", lambda *_args, **_kwargs: "token")
    monkeypatch.setattr(carrier, "provision_authority_fixture", provision)
    monkeypatch.setattr(carrier, "require_authority_artifact_confinement", lambda *_args: None)
    monkeypatch.setattr(carrier, "LiveStackClient", ClientFactory)
    monkeypatch.setattr(carrier, "assert_root_release_completion", completed)
    monkeypatch.setattr(carrier, "drive_normal_operations", normal)
    monkeypatch.setattr(carrier, "require_fault_barrier", lambda *_args: None)
    monkeypatch.setattr(
        carrier,
        "arm_fault_barrier",
        lambda *args: armed.append(cast(tuple[NativeAuthorityConfig, str, str, str], args)),
    )
    monkeypatch.setattr(carrier, "start_external_boot_activation", activation)
    monkeypatch.setattr(carrier, "wait_for_fault_barrier", lambda *_args: None)
    monkeypatch.setattr(carrier, "restart_authority_after_fault", lambda *_args: None)
    monkeypatch.setattr(carrier, "drain_job", success)
    monkeypatch.setattr(carrier, "scalar", success)
    monkeypatch.setattr(carrier, "remove_authority_fixture", remove_fixture)
    monkeypatch.setenv("KDIVE_DATABASE_URL", "postgresql://fixture")

    run = (
        carrier.run_installed_local_authority_restart_recovery
        if restart_recovery
        else carrier.run_installed_local_authority_normal_operations
    )
    if proof_fails:
        with pytest.raises(AssertionError, match="root release completion is missing"):
            run()
    else:
        run()

    assert cleanup_calls == [
        (
            "investigations.close",
            {
                "investigation_id": investigation_id,
                "summary": "Native authority proof cleanup",
            },
        ),
        ("remove-fixture", {}),
    ]
    assert armed == ([(config, run_id, "activate", "after-provider")] if restart_recovery else [])


async def _completed_root_release(migrated_url: str) -> NormalOperationJobs:
    """Seed one exact, completed root release with its derived cleanup evidence."""
    vehicle = build_vehicle()
    activate_job_id = uuid4()
    root_authority_id = uuid4()
    digest = "sha256:" + "a" * 64
    cleanup_identity = "sha256:" + "b" * 64
    cleanup_digest = "sha256:" + "c" * 64
    absent_digest = "sha256:" + "d" * 64
    journal_digest = "sha256:" + "e" * 64
    async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
        case = await seed_case(
            conn,
            vehicle,
            purpose="release",
            operation="release",
            activation_state="recovered",
            attempt_state="recovered",
            with_release=True,
        )
        activate_marker = case.marker | {
            "purpose": "activate",
            "operation": "activate",
            "operation_identity": f"activate-{uuid4()}",
        }
        await conn.execute(
            "INSERT INTO jobs (id, kind, payload, state, attempt, max_attempts, worker_id, "
            "authorizing, dedup_key) VALUES (%s, 'boot', %s, 'succeeded', 1, 3, %s, %s, %s)",
            (
                activate_job_id,
                Jsonb(
                    {"run_id": str(vehicle.run_id), "external_boot_authority_v1": activate_marker}
                ),
                case.worker_incarnation,
                Jsonb({"principal": "p", "agent_session": None, "project": "proj"}),
                f"activate-{activate_job_id}",
            ),
        )
        await conn.execute("UPDATE jobs SET state = 'succeeded' WHERE id = %s", (case.job_id,))
        await conn.execute(
            "UPDATE external_boot_activations SET cleanup_complete = true, cleanup_evidence = %s "
            "WHERE id = %s",
            (
                Jsonb(
                    {
                        "schema": "external-boot-cleanup-evidence-v1",
                        "activation_id": str(vehicle.activation_id),
                        "system_id": str(vehicle.system_id),
                        "release_identity": digest,
                        "mode": "ordinary",
                        "completed_at": "2026-09-06T00:00:00Z",
                    }
                ),
                vehicle.activation_id,
            ),
        )
        await conn.execute(
            "INSERT INTO external_boot_authorities "
            "(id, system_id, allocation_id, activation_id, run_id, plan_identity, job_id, "
            "job_attempt, purpose, provider_kind, authority_instance, worker_incarnation, "
            "operation, operation_identity, operation_digest, generation, state, "
            "acknowledged_at, retired_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, 1, 'release', 'local-libvirt', "
            "'authority-vehicle', %s, 'release', 'release-root', %s, 1, 'retired', now(), now())",
            (
                root_authority_id,
                vehicle.system_id,
                case.allocation_id,
                vehicle.activation_id,
                vehicle.run_id,
                vehicle.plan_identity,
                case.job_id,
                case.worker_incarnation,
                digest,
            ),
        )
        await conn.execute(
            "INSERT INTO external_boot_authority_journal_heads "
            "(authority_instance, system_id, sequence, digest, phase, authority_id, generation, "
            "operation_identity, head_record) VALUES (%s, %s, 9, %s, 'terminal', %s, 1, %s, %s)",
            (
                "authority-vehicle",
                vehicle.system_id,
                journal_digest,
                root_authority_id,
                cleanup_identity,
                Jsonb(
                    {
                        "operation": "cleanup",
                        "operation_identity": cleanup_identity,
                        "operation_digest": cleanup_digest,
                        "observation": {"category": "absent", "composite_state": absent_digest},
                    }
                ),
            ),
        )
        await conn.execute(
            "INSERT INTO external_boot_release_cleanup_receipts "
            "(root_authority_id, job_id, job_attempt, activation_id, system_id, run_id, "
            "plan_identity, operation_identity, operation_digest, journal_sequence, "
            "journal_digest, "
            "observed_absent_digest, consumed, consumed_at) "
            "VALUES (%s, %s, 1, %s, %s, %s, %s, %s, %s, 9, %s, %s, true, now())",
            (
                root_authority_id,
                case.job_id,
                vehicle.activation_id,
                vehicle.system_id,
                vehicle.run_id,
                vehicle.plan_identity,
                cleanup_identity,
                cleanup_digest,
                journal_digest,
                absent_digest,
            ),
        )
    return NormalOperationJobs(
        investigation_id=str(case.investigation_id),
        run_id=str(vehicle.run_id),
        activate_job_id=str(activate_job_id),
        release_job_id=str(case.job_id),
    )


def test_completed_root_release_requires_exact_terminal_derived_evidence(migrated_url: str) -> None:
    operations = asyncio.run(_completed_root_release(migrated_url))
    asyncio.run(assert_root_release_completion(migrated_url, operations))


@pytest.mark.parametrize("fault", ["failed", "pending", "mismatched-journal"])
def test_completed_root_release_rejects_incomplete_or_mismatched_proof(
    migrated_url: str, fault: str
) -> None:
    async def run() -> None:
        operations = await _completed_root_release(migrated_url)
        async with await psycopg.AsyncConnection.connect(migrated_url, autocommit=True) as conn:
            if fault == "failed":
                await conn.execute(
                    "UPDATE jobs SET state = 'failed' WHERE id = %s",
                    (operations.activate_job_id,),
                )
            elif fault == "pending":
                await conn.execute(
                    "UPDATE jobs SET state = 'running' WHERE id = %s",
                    (operations.release_job_id,),
                )
            else:
                await conn.execute(
                    "UPDATE external_boot_authority_journal_heads SET digest = %s",
                    ("sha256:" + "f" * 64,),
                )
        with pytest.raises(AssertionError, match="root release completion"):
            await assert_root_release_completion(migrated_url, operations)

    asyncio.run(run())


def test_evidence_read_preflight_accepts_the_migration_owner_dsn(migrated_url: str) -> None:
    asyncio.run(require_evidence_read_access(migrated_url))


def test_evidence_read_preflight_names_the_private_table_and_required_role(
    authority_role_dsns: _RoleDsns,
) -> None:
    server_dsn = authority_role_dsns("kdive_server")
    with pytest.raises(PermissionError) as raised:
        asyncio.run(require_evidence_read_access(server_dsn))
    message = str(raised.value)
    denied = set(message.split("cannot SELECT ", 1)[1].split(";", 1)[0].split(", "))
    assert "external_boot_release_cleanup_receipts" in denied
    assert denied.isdisjoint({"systems", "jobs", "external_boot_activations"})
    assert repr(conninfo_to_dict(server_dsn)["user"]) in message
    assert 'KDIVE_DATABASE_URL="$KDIVE_HARNESS_DATABASE_URL"' in message
    assert "role-bootstrap" in message
    assert "migration-owner" not in message


def test_evidence_read_preflight_covers_every_table_the_carrier_sql_reads() -> None:
    source = Path(carrier.__file__).read_text(encoding="utf-8")
    read = set(re.findall(r"\b(?:FROM|JOIN) ([a-z_]+)\b", source)) - {"unnest"}
    assert read == set(carrier._CARRIER_READ_TABLES)


def test_fixture_provisioning_stops_before_the_script_when_the_dsn_cannot_read_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )

    async def denied(_dsn: str) -> None:
        raise PermissionError("cannot SELECT external_boot_release_cleanup_receipts")

    def run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise AssertionError("the fixture script ran after a failed evidence preflight")

    monkeypatch.setattr(carrier, "require_evidence_read_access", denied)
    monkeypatch.setattr(subprocess, "run", run)
    ledger = ResourceLedger(config.ownership_prefix, fixture_system=config.system_id)
    with pytest.raises(PermissionError, match="external_boot_release_cleanup_receipts"):
        asyncio.run(provision_authority_fixture("postgresql://fixture", config, ledger))
    assert ledger.resources == ()


async def _evidence_readable(_dsn: str) -> None:
    return None


@pytest.mark.parametrize("reported", [True, False])
def test_fixture_provisioning_passes_only_durable_profile_to_exact_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reported: bool
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )

    class Cursor:
        async def __aenter__(self) -> Cursor:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def execute(self, query: str, params: object) -> None:
            assert "WHERE id = %s AND project = %s" in query
            assert params == (config.system_id, config.project)

        async def fetchone(self) -> tuple[dict[str, object]]:
            return ({"schema_version": 1},)

    class Connection:
        async def __aenter__(self) -> Connection:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        def cursor(self) -> Cursor:
            return Cursor()

    async def connect(_dsn: str) -> Connection:
        return Connection()

    seen: dict[str, object] = {}
    created = [f"/private/{config.system_id}-overlay.qcow2", f"kdive-{config.system_id}"]
    stdout = "provider log line\n" + (json.dumps({"created": created}) if reported else "")

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.update(argv=argv, kwargs=kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    monkeypatch.setattr(carrier, "require_evidence_read_access", _evidence_readable)
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", connect)
    monkeypatch.setattr(subprocess, "run", run)
    ledger = ResourceLedger(config.ownership_prefix, fixture_system=config.system_id)
    if not reported:
        with pytest.raises(RuntimeError, match="did not report its created names"):
            asyncio.run(provision_authority_fixture("postgresql://fixture", config, ledger))
        assert ledger.resources == ()
        return
    asyncio.run(provision_authority_fixture("postgresql://fixture", config, ledger))
    argv = cast(list[str], seen["argv"])
    assert argv[:3] == ["sudo", "-n", "/opt/kdive-provider-authority/.venv/bin/python"]
    assert argv[-1] == str(config.system_id)
    kwargs = cast(dict[str, object], seen["kwargs"])
    assert json.loads(cast(str, kwargs["input"])) == {"schema_version": 1}
    assert ledger.resources == tuple(
        OwnedResource(kind="authority-fixture", identity=name) for name in created
    )


def test_fixture_verification_uses_the_explicit_read_only_script_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
        fixture_mode="verify-existing",
    )

    class Cursor:
        async def __aenter__(self) -> Cursor:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def execute(self, _query: str, _params: object) -> None:
            return None

        async def fetchone(self) -> tuple[dict[str, object]]:
            return ({"schema_version": 1},)

    class Connection:
        async def __aenter__(self) -> Connection:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        def cursor(self) -> Cursor:
            return Cursor()

    async def connect(_dsn: str) -> Connection:
        return Connection()

    seen: dict[str, object] = {}

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.update(argv=argv, kwargs=kwargs)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(carrier, "require_evidence_read_access", _evidence_readable)
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", connect)
    monkeypatch.setattr(subprocess, "run", run)
    ledger = ResourceLedger(config.ownership_prefix, fixture_system=config.system_id)
    asyncio.run(provision_authority_fixture("postgresql://fixture", config, ledger))

    assert cast(list[str], seen["argv"])[-2:] == ["--verify-existing", str(config.system_id)]
    assert ledger.resources == ()


def _fixture_ledger(config: NativeAuthorityConfig) -> tuple[ResourceLedger, list[str]]:
    ledger = ResourceLedger(config.ownership_prefix, fixture_system=config.system_id)
    names = [f"/private/{config.system_id}-overlay.qcow2", f"kdive-{config.system_id}"]
    ledger.record(OwnedResource(kind="investigation", identity=str(uuid4())))
    for name in names:
        ledger.record(OwnedResource(kind="authority-fixture", identity=name))
    return ledger, names


def test_remove_authority_fixture_calls_exact_remove_in_reverse_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    ledger, names = _fixture_ledger(config)
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    remove_authority_fixture(config, ledger)

    script = str(
        Path(carrier.__file__).resolve().parents[2]
        / "scripts/live-vm/provision-authority-fixture.py"
    )
    assert calls == [
        [
            "sudo",
            "-n",
            "/opt/kdive-provider-authority/.venv/bin/python",
            script,
            "--remove",
            str(config.system_id),
            name,
        ]
        for name in reversed(names)
    ]


def test_remove_authority_fixture_stops_after_a_failed_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = NativeAuthorityConfig(
        installed_revision="1" * 40,
        system_id=uuid4(),
        project="kdive-2151-project",
        ownership_prefix="kdive-2151-" + "1" * 12 + "-" + "2" * 8,
        authority_service="kdive-external-boot-authority.service",
    )
    ledger, _names = _fixture_ledger(config)
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "libvirt: operation failed")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ExceptionGroup) as raised:
        remove_authority_fixture(config, ledger)

    assert [argv[-1] for argv in calls] == [f"kdive-{config.system_id}"]
    causes = [str(error.__cause__) for error in raised.value.exceptions]
    assert len(causes) == 2
    assert "libvirt: operation failed" in causes[0]
    assert "stopped after an earlier failure" in causes[1]


def test_fixture_subprocess_snapshots_authority_uri_and_roots_before_provider_import() -> None:
    """Exercise the script import boundary; this does not provision a native fixture."""
    repository = Path(__file__).resolve().parents[2]
    script = repository / "scripts/live-vm/provision-authority-fixture.py"
    probe = f"""
import importlib.util
import json
import sys
import types
from uuid import UUID

seen = []
libvirt = types.ModuleType('libvirt')
libvirt.open = seen.append
libvirt.libvirtError = RuntimeError
libvirt.VIR_ERR_NO_DOMAIN = 42
sys.modules['libvirt'] = libvirt
spec = importlib.util.spec_from_file_location('fixture_probe', {str(script)!r})
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
provisioner = module.LocalLibvirtProvisioning.from_env()
provisioner._connect()
print(json.dumps({{
    'uri': seen[0],
    'rootfs': module.overlay_path(UUID('11111111-1111-1111-1111-111111111111')),
    'console': str(module.console_log_path(UUID('11111111-1111-1111-1111-111111111111'))),
}}))
"""
    env = os.environ | {
        "KDIVE_LIBVIRT_URI": "qemu:///wrong-before-fixture-import",
        "KDIVE_LIBVIRT_ROOTFS_ROOT": "/tmp/wrong-root-before-fixture-import",
        "KDIVE_LIBVIRT_CONSOLE_ROOT": "/tmp/wrong-console-before-fixture-import",
        "PYTHONPATH": str(repository),
    }
    result = subprocess.run(
        [sys.executable, "-c", probe],
        check=True,
        capture_output=True,
        text=True,
        cwd=repository,
        env=env,
    )

    assert json.loads(result.stdout) == {
        "uri": "qemu+unix:///session?socket=/run/kdive/provider-authority/libvirt/libvirt-sock",
        "rootfs": "/var/lib/kdive/provider-authority/rootfs/"
        "11111111-1111-1111-1111-111111111111-overlay.qcow2",
        "console": "/var/lib/kdive/provider-authority/console/"
        "11111111-1111-1111-1111-111111111111.log",
    }
