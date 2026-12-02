"""The live script driver must witness the original guest before owned teardown."""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from kdive.domain.errors import ErrorCategory
from kdive.mcp.responses import ToolResponse
from tests.integration import test_live_stack as driver
from tests.integration.live_stack.baseline_observation import parse_observation
from tests.integration.live_stack.fixture.baseline_observer import debug_state, pinned_release

_RELEASE = "7.0.1"


def test_debug_file_states(tmp_path: Path) -> None:
    assert debug_state(tmp_path, _RELEASE) is None
    target = tmp_path / f"usr/lib/debug/lib/modules/{_RELEASE}/vmlinux"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old")
    assert debug_state(tmp_path, _RELEASE) == {
        "size": 3,
        "sha256": hashlib.sha256(b"old").hexdigest(),
    }
    target.unlink()
    target.symlink_to(tmp_path / "missing")
    with pytest.raises(OSError):
        debug_state(tmp_path, _RELEASE)
    target.unlink()
    target.mkdir()
    with pytest.raises((ValueError, OSError)):
        debug_state(tmp_path, _RELEASE)


def test_fedora_alias_absent_present_and_removed(tmp_path: Path) -> None:
    debug = tmp_path / "usr/lib/debug"
    lib = debug / "usr/lib"
    lib.mkdir(parents=True)
    (debug / "lib").symlink_to("usr/lib")
    assert debug_state(tmp_path, _RELEASE) is None
    file = lib / "modules" / _RELEASE / "vmlinux"
    file.parent.mkdir(parents=True)
    file.write_bytes(b"uploaded")
    assert debug_state(tmp_path, _RELEASE) == {
        "size": 8,
        "sha256": hashlib.sha256(b"uploaded").hexdigest(),
    }
    file.unlink()
    assert debug_state(tmp_path, _RELEASE) is None


@pytest.mark.parametrize("target", ["other", "../lib", "/usr/lib/debug/usr/lib", "./usr/lib"])
def test_debug_lib_rejects_other_aliases(tmp_path: Path, target: str) -> None:
    debug = tmp_path / "usr/lib/debug"
    (debug / "usr/lib").mkdir(parents=True)
    (debug / "lib").symlink_to(target)
    with pytest.raises((OSError, ValueError)):
        debug_state(tmp_path, _RELEASE)


@pytest.mark.parametrize("component", ["usr", "lib", "modules", _RELEASE, "vmlinux"])
def test_fedora_alias_refuses_indirect_links(tmp_path: Path, component: str) -> None:
    debug = tmp_path / "usr/lib/debug"
    debug.mkdir(parents=True)
    (debug / "lib").symlink_to("usr/lib")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    path = debug
    for part in ("usr", "lib", "modules", _RELEASE, "vmlinux"):
        path /= part
        if part == component:
            path.symlink_to(outside)
            break
        path.mkdir()
    with pytest.raises((OSError, ValueError)):
        debug_state(tmp_path, _RELEASE)


@pytest.mark.parametrize("directory", [".", "usr", "usr/lib"])
def test_fedora_alias_requires_protected_directories(tmp_path: Path, directory: str) -> None:
    debug = tmp_path / "usr/lib/debug"
    (debug / "usr/lib").mkdir(parents=True)
    (debug / "lib").symlink_to("usr/lib")
    (debug / directory).chmod(0o775)
    with pytest.raises(ValueError, match="untrusted"):
        debug_state(tmp_path, _RELEASE)


def test_fedora_alias_with_missing_target_is_an_error(tmp_path: Path) -> None:
    debug = tmp_path / "usr/lib/debug"
    (debug / "usr").mkdir(parents=True)
    (debug / "lib").symlink_to("usr/lib")
    with pytest.raises((OSError, ValueError)):
        debug_state(tmp_path, _RELEASE)


@pytest.mark.parametrize("raw", [b"../escaped\n", b"wrong\nrelease\n", b"7", b"x" * 65 + b"\n"])
def test_release_pin_refuses_malformed(tmp_path: Path, raw: bytes) -> None:
    pin = tmp_path / "pin"
    pin.write_bytes(raw)
    with pytest.raises(ValueError):
        pinned_release(pin)


@pytest.mark.parametrize(
    "defect",
    [
        "none",
        "ordinary",
        "bytes",
        "kernel",
        "job",
        "observer",
        "target-bytes",
        "target-release",
        "drgn",
    ],
)
def test_named_driver_observes_before_install_and_after_restore(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, defect: str
) -> None:
    """Keep real driver sequencing, observation parsing, file reads, and release admission."""
    events: list[str] = []
    release_file = tmp_path / "include/config/kernel.release"
    release_file.parent.mkdir(parents=True)
    release_file.write_text(_RELEASE)
    debug = tmp_path / "usr/lib/debug"
    debug.mkdir(parents=True)
    (debug / "lib").symlink_to("usr/lib")
    path = debug / "usr/lib/modules" / _RELEASE / "vmlinux"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"prior")
    monkeypatch.setenv("KDIVE_KERNEL_SRC", str(tmp_path))
    monkeypatch.setattr(driver, "_spine_preflight", lambda: (None, "", ""))
    monkeypatch.setattr(driver, "require_native_guest_arch", lambda: "ppc64le")
    monkeypatch.setattr(driver, "_token", lambda *a, **k: "")
    monkeypatch.setattr(driver, "_live_script_provision_profile", lambda arch: {})
    monkeypatch.setattr(driver, "seed_metering", AsyncMock())
    monkeypatch.setattr(driver, "await_system_state", AsyncMock())

    async def upload(op, *, evidence_dir, **kwargs):
        evidence_dir.mkdir()
        (evidence_dir / "upload.json").write_text(
            json.dumps(
                {
                    "artifacts": [
                        {
                            "name": "vmlinux",
                            "size_bytes": 8,
                            "sha256": base64.b64encode(
                                hashlib.sha256(b"uploaded").digest()
                            ).decode(),
                        }
                    ]
                }
            )
        )

    monkeypatch.setattr(driver, "build_and_upload_kernel", upload)

    class Fixture:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def read(self, op, system_id, *, arch, upload_release):
            events.append("observe")
            assert system_id == "owned-system"
            after = "drain:runs.release_external_boot" in events
            target = "runs.install" in events and not after
            if after and defect == "observer":
                raise OSError("fixture observation unavailable")
            return parse_observation(
                json.dumps(
                    {
                        "release": _RELEASE
                        if target and defect != "target-release"
                        else "baseline",
                        "machine": arch,
                        "upload_release": upload_release,
                        "kernel_notes_sha256": ("b" if after and defect == "kernel" else "a") * 64,
                        "debug_file": debug_state(tmp_path, upload_release),
                    }
                ).encode(),
                arch=arch,
                upload_release=upload_release,
            )

        async def call_tool(self, name, **kwargs):
            events.append(name)
            if name == "jobs.wait":
                job = kwargs["job_id"]
                events.append(f"drain:{job}")
                if job == "runs.release_external_boot":
                    if defect == "job":
                        return ToolResponse(
                            object_id=job, status="failed", error_category="infrastructure_failure"
                        )
                    if defect != "bytes":
                        path.write_bytes(b"prior")
                return ToolResponse.success(job, "succeeded")
            if name == "systems.provision":
                return ToolResponse.success("provision", "ok", data={"system_id": "owned-system"})
            if name == "introspect.script":
                if kwargs["script"] == driver._OVERSIZE_SCRIPT:
                    return ToolResponse.failure("", ErrorCategory.CONFIGURATION_ERROR)
                assert kwargs["script"] == driver._PROOF_SCRIPT
                release = "bad" if defect == "drgn" else _RELEASE
                return ToolResponse.success(
                    "",
                    "ok",
                    data={
                        "output": f"DRGN_LIVE_PROOF release={release} init_comm=swapper ntasks=2",
                        "truncated": False,
                    },
                )
            if name == "runs.install":
                path.write_bytes(b"bad" if defect == "target-bytes" else b"uploaded")
            return ToolResponse.success(name, "ok")

    fixture = Fixture()
    monkeypatch.setattr(driver.BaselineObserver, "configured", lambda: fixture)
    monkeypatch.setattr(driver.LiveStackClient, "over_http", lambda *_: fixture)

    with (
        nullcontext()
        if defect in {"none", "ordinary"}
        else pytest.raises(
            driver.SpinePhaseError,
            match={
                "bytes": "restored guest differs",
                "kernel": "restored guest differs",
                "job": "job failed",
                "observer": "fixture observation unavailable",
                "target-bytes": "guest debug file differs",
                "target-release": "guest did not boot",
                "drgn": "unexpected drgn task walk",
            }[defect],
        )
    ):
        driver.test_spine_live_script_over_the_wire(with_observer=defect != "ordinary")
    if defect == "ordinary":
        assert "observe" not in events and "runs.release_external_boot" not in events
        assert events.count("introspect.script") == 2
        assert events[-3:] == ["debug.end_session", "systems.teardown", "allocations.release"]
        return
    before = events.index("observe")
    assert before < events.index("runs.install") < events.index("drain:runs.boot")
    if defect in {"target-bytes", "target-release", "drgn"}:
        assert "runs.release_external_boot" not in events
        assert events[-2:] == ["systems.teardown", "allocations.release"]
        return
    assert events.count("introspect.script") == 2
    assert events.index("debug.end_session") < events.index("runs.release_external_boot")
    after_release = events[events.index("drain:runs.release_external_boot") + 1 :]
    assert after_release == ([] if defect == "job" else ["observe"]) + [
        "systems.teardown",
        "allocations.release",
    ]


@pytest.mark.parametrize(
    "update",
    [
        {"release": ""},
        {"machine": "x86_64"},
        {"upload_release": "other"},
        {"kernel_notes_sha256": "bad"},
        {"unknown": None},
        {"debug_file": {"size": True, "sha256": "0" * 64}},
        {"debug_file": {"size": 1, "sha256": "bad"}},
    ],
)
def test_reject_incomplete_or_wrong_witness(update: dict[str, object]) -> None:
    facts = {
        "machine": "ppc64le",
        "release": "baseline",
        "upload_release": _RELEASE,
        "kernel_notes_sha256": "a" * 64,
        "debug_file": None,
    }
    with pytest.raises(ValueError):
        parse_observation(
            json.dumps(facts | update).encode(), arch="ppc64le", upload_release=_RELEASE
        )


@pytest.mark.parametrize(
    "key", ["KDIVE_PROOF_OBSERVER_IDENTITY", "KDIVE_PROOF_OBSERVER_HOST_PUBKEY"]
)
def test_partial_observer_configuration_requests_the_proof_and_fails(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    for name in ("KDIVE_PROOF_OBSERVER_IDENTITY", "KDIVE_PROOF_OBSERVER_HOST_PUBKEY"):
        monkeypatch.delenv(name, raising=False)
    assert not driver.BaselineObserver.requested()
    monkeypatch.setenv(key, "")
    assert driver.BaselineObserver.requested()
    with pytest.raises(ValueError, match="set KDIVE_PROOF_OBSERVER_"):
        driver.BaselineObserver.configured()


def test_host_key_symlink_supports_regular_file_and_refuses_fifo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity = tmp_path / "identity"
    identity.touch(mode=0o600)
    target, link = tmp_path / "host.pub", tmp_path / "current.pub"
    target.write_text("ssh-ed25519 " + "A" * 68 + " example")
    link.symlink_to(target)
    monkeypatch.setenv("KDIVE_PROOF_OBSERVER_IDENTITY", str(identity))
    monkeypatch.setenv("KDIVE_PROOF_OBSERVER_HOST_PUBKEY", str(link))
    assert driver.BaselineObserver.configured().host_key == "ssh-ed25519 " + "A" * 68
    target.unlink()
    os.mkfifo(target)
    # A subprocess bounds the regression where opening a FIFO waits for a writer.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from tests.integration.live_stack.baseline_observation import BaselineObserver; "
            "BaselineObserver.configured()",
        ],
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode != 0
    assert b"KDIVE_PROOF_OBSERVER_HOST_PUBKEY needs a regular file" in result.stderr


def test_directory_host_key_releases_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity = tmp_path / "identity"
    identity.touch(mode=0o600)
    monkeypatch.setenv("KDIVE_PROOF_OBSERVER_IDENTITY", str(identity))
    monkeypatch.setenv("KDIVE_PROOF_OBSERVER_HOST_PUBKEY", str(tmp_path))
    descriptor = os.open(tmp_path, os.O_RDONLY)
    monkeypatch.setattr(os, "open", lambda *_: descriptor)
    try:
        with pytest.raises((OSError, ValueError)):
            driver.BaselineObserver.configured()
        with pytest.raises(OSError) as closed:
            os.fstat(descriptor)
        assert closed.value.errno == errno.EBADF
    finally:
        try:
            os.close(descriptor)
        except OSError as error:
            assert error.errno == errno.EBADF
