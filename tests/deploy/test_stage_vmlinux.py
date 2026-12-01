"""Exercise the file and retry contract shared by the remote guest kernel installers."""

import errno
import runpy
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

HELPERS = Path(__file__).resolve().parents[2] / "deploy/remote-libvirt-guest-helpers"
STAGER = HELPERS / "kdive_stage_vmlinux.py"
HEADROOM = 512 * 1024 * 1024


def stage(tmp_path: Path, url: str, size: int) -> int:
    return runpy.run_path(str(STAGER))["stage"](tmp_path / "release", url, size)


def test_stages_and_replaces_at_exact_capacity(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "input"
    source.write_bytes(b"first")
    monkeypatch.setattr("os.statvfs", lambda _: SimpleNamespace(f_bavail=HEADROOM + 5, f_frsize=1))
    assert stage(tmp_path, source.as_uri(), 5) == 0
    source.write_bytes(b"again")
    assert stage(tmp_path, source.as_uri(), 5) == 0
    final = tmp_path / "release/vmlinux"
    assert final.read_bytes() == b"again"
    assert final.stat().st_mode & 0o777 == 0o644
    assert list(final.parent.iterdir()) == [final]


def test_insufficient_space_fails_before_fetch(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr("os.statvfs", lambda _: SimpleNamespace(f_bavail=HEADROOM + 4, f_frsize=1))
    assert stage(tmp_path, (tmp_path / "absent").as_uri(), 5) == 1
    diagnostic = capsys.readouterr().err
    assert str(HEADROOM + 4) in diagnostic and str(HEADROOM) in diagnostic
    assert "5 bytes" in diagnostic and "enlarge" in diagnostic
    assert list((tmp_path / "release").iterdir()) == []


@pytest.mark.parametrize("provide_short_file", [True, False])
def test_failed_transfer_preserves_previous_file(tmp_path: Path, provide_short_file: bool) -> None:
    source = tmp_path / "source"
    if provide_short_file:
        source.write_bytes(b"short")
    target = tmp_path / "release/vmlinux"
    target.parent.mkdir()
    target.write_bytes(b"previous")
    assert stage(tmp_path, source.as_uri(), 9) == 75
    assert target.read_bytes() == b"previous"
    assert list(target.parent.iterdir()) == [target]


def test_writeback_failure_preserves_previous_file(tmp_path: Path, monkeypatch, capsys) -> None:
    source = tmp_path / "upload"
    source.write_bytes(b"replacement")
    target = tmp_path / "release/vmlinux"
    target.parent.mkdir()
    target.write_bytes(b"previous")
    main = runpy.run_path(str(STAGER))["main"]
    monkeypatch.setitem(main.__globals__, "DEBUG_MODULES", tmp_path)

    def writeback_failure(fd: int) -> None:
        raise OSError(errno.EIO, "writeback failure")

    monkeypatch.setattr("os.fsync", writeback_failure)
    assert main(["release", source.as_uri(), str(source.stat().st_size)]) == 1
    assert "writeback failure" in capsys.readouterr().err
    assert target.read_bytes() == b"previous"
    assert list(target.parent.iterdir()) == [target]


def test_curl_write_error_is_permanent(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: SimpleNamespace(returncode=23))
    assert stage(tmp_path, "private-capability", 10) == 1
    err = capsys.readouterr().err
    assert "write" in err and "private-capability" not in err
    assert list((tmp_path / "release").iterdir()) == []


@pytest.mark.parametrize("family", ["", "debian", "suse"])
def test_baked_installer_requires_the_size_with_the_url(family: str) -> None:
    result = subprocess.run(
        [
            "/bin/bash",
            str(HELPERS / family / "kdive-install-kernel"),
            "install",
            "--url",
            "file:///absent",
            "--cmdline",
            "console=hvc0",
            "--method",
            "gdbstub",
            "--debuginfo-url",
            "secret-debug-url",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "both debuginfo arguments" in result.stderr
    assert "secret-debug-url" not in result.stderr
