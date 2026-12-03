"""The live script driver must witness the original guest before owned teardown."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.integration.live_stack.baseline_observation import BaselineObserver, parse_observation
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
    assert not BaselineObserver.requested()
    monkeypatch.setenv(key, "")
    assert BaselineObserver.requested()
    with pytest.raises(ValueError, match="set KDIVE_PROOF_OBSERVER_"):
        BaselineObserver.configured()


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
    assert BaselineObserver.configured().host_key == "ssh-ed25519 " + "A" * 68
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
            BaselineObserver.configured()
        with pytest.raises(OSError) as closed:
            os.fstat(descriptor)
        assert closed.value.errno == errno.EBADF
    finally:
        try:
            os.close(descriptor)
        except OSError as error:
            assert error.errno == errno.EBADF
