"""Exercise the file and retry contract shared by the remote guest kernel installers."""

import errno
import runpy
import shlex
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

HELPERS = Path(__file__).resolve().parents[2] / "deploy/remote-libvirt-guest-helpers"
STAGER = HELPERS / "kdive_stage_vmlinux.py"
HEADROOM = 512 * 1024 * 1024


def stage(tmp_path: Path, url: str, size: int) -> int:
    return runpy.run_path(str(STAGER))["stage"](
        tmp_path / "release", url, size, time.monotonic() + 60
    )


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
    assert (
        main(["release", source.as_uri(), str(source.stat().st_size), str(time.monotonic() + 60)])
        == 1
    )
    assert "writeback failure" in capsys.readouterr().err
    assert target.read_bytes() == b"previous"
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize("phase", ["before-fetch", "during-fetch", "after-fsync"])
def test_expiry_preserves_prior_install_and_bounds_curl(tmp_path: Path, monkeypatch, capsys, phase):
    monkeypatch.setattr("os.statvfs", lambda _: SimpleNamespace(f_bavail=HEADROOM + 3, f_frsize=1))
    main = runpy.run_path(str(STAGER))["main"]
    clock = [100.0]
    monkeypatch.setitem(main.__globals__, "monotonic", lambda: clock[0])
    monkeypatch.setitem(main.__globals__, "DEBUG_MODULES", tmp_path)
    assert main(["deadline", "30.5"]) == 0
    deadline = capsys.readouterr().out.strip()
    assert float(deadline) == 130.5
    target = tmp_path / "release/vmlinux"
    target.parent.mkdir()
    target.write_bytes(b"prior")
    clock[0] = float(deadline) if phase == "before-fetch" else 120.0

    def fetch(args, *, timeout, **kwargs):
        assert phase != "before-fetch"
        assert timeout == 10.5
        Path(args[args.index("-o") + 1]).write_bytes(b"new")
        if phase == "during-fetch":
            raise subprocess.TimeoutExpired(args, timeout)
        return subprocess.CompletedProcess(args, 0)

    def flush(fd):
        assert phase == "after-fsync"
        clock[0] = float(deadline)

    monkeypatch.setattr("subprocess.run", fetch)
    monkeypatch.setattr("os.fsync", flush)
    assert main(["release", "private-capability", "3", deadline]) == 75
    err = capsys.readouterr().err
    assert "deadline" in err and "private-capability" not in err
    assert list(target.parent.iterdir()) == [target]
    assert target.read_bytes() == b"prior"


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "bad"])
def test_stager_rejects_invalid_deadline_inputs(value: str) -> None:
    main = runpy.run_path(str(STAGER))["main"]
    assert main(["deadline", value]) == 1
    assert main(["release", "private-capability", "3", value]) == 1


def test_curl_write_error_is_permanent(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: SimpleNamespace(returncode=23))
    assert stage(tmp_path, "private-capability", 10) == 1
    err = capsys.readouterr().err
    assert "write" in err and "private-capability" not in err
    assert list((tmp_path / "release").iterdir()) == []


@pytest.mark.parametrize("family", ["", "debian", "suse"])
@pytest.mark.parametrize(
    ("options", "diagnostic"),
    [
        ([], "URL, byte count and install timeout"),
        (["--debuginfo-bytes", "5"], "URL, byte count and install timeout"),
        (["--debuginfo-bytes", "5", "--install-timeout-seconds", "nan"], "positive and finite"),
    ],
)
def test_baked_installer_validates_debug_budget_before_kernel_fetch(
    tmp_path: Path, family: str, options: list[str], diagnostic: str
) -> None:
    helper = tmp_path / "installer"
    helper.write_text(
        (HELPERS / family / "kdive-install-kernel")
        .read_text()
        .replace("/usr/local/sbin/kdive_stage_vmlinux.py", shlex.quote(str(STAGER)))
    )
    result = subprocess.run(
        [
            "/bin/bash",
            str(helper),
            "install",
            "--url",
            "file:///absent",
            "--cmdline",
            "console=hvc0",
            "--method",
            "gdbstub",
            "--debuginfo-url",
            "secret-debug-url",
            *options,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert diagnostic in result.stderr
    assert "secret-debug-url" not in result.stderr
