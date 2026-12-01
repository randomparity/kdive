"""Finite process fixtures for the local debug SSH capture boundary."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.shared.bounded_ssh import run_bounded_ssh
from kdive.providers.shared.ssh_connect_retry import classify_ssh_failure


def child(code: str, *args: str) -> list[str]:
    return [sys.executable, "-c", code, *args]


def test_exact_combined_limit_returns_separate_streams_and_accepts_stdin() -> None:
    proc = run_bounded_ssh(
        child("import sys; print(sys.stdin.read(), end=''); print('!', end='', file=sys.stderr)"),
        timeout=5,
        max_output_bytes=4,
        input_bytes=b"abc",
    )
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"abc", b"!")


@pytest.mark.parametrize(("stdout", "stderr"), [("1234", ""), ("", "1234"), ("12", "34")])
def test_extra_byte_discards_output_and_reaps_child(
    tmp_path: Path, stdout: str, stderr: str
) -> None:
    pidfile = tmp_path / "child.pid"
    cmd = child(
        "import os, sys, time; from pathlib import Path; "
        "Path(sys.argv[1]).write_text(str(os.getpid())); "
        "os.write(1, sys.argv[2].encode()); os.write(2, sys.argv[3].encode()); time.sleep(10); "
        "Path(sys.argv[1]).with_suffix('.finished').touch()",
        str(pidfile),
        stdout,
        stderr,
    )
    with pytest.raises(CategorizedError) as info:
        run_bounded_ssh(cmd, timeout=5, max_output_bytes=3)
    assert info.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert info.value.details == {"reason": "helper_output_too_large", "max_output_bytes": 3}
    assert not pidfile.with_suffix(".finished").exists()
    with pytest.raises(ChildProcessError):
        os.waitpid(int(pidfile.read_text()), os.WNOHANG)


def test_early_stdin_close_preserves_exit_and_retry_diagnostic() -> None:
    proc = run_bounded_ssh(
        child("import os; os.close(0); os.write(2, b'Connection refused'); os._exit(255)"),
        timeout=5,
        max_output_bytes=64,
        input_bytes=b"x" * (256 * 1024),
    )
    assert proc.returncode == 255
    assert classify_ssh_failure(proc.returncode, proc.stderr) == "connection_refused"


def test_deadline_includes_wait_after_output_pipes_close(tmp_path: Path) -> None:
    pidfile = tmp_path / "closed.pid"
    finished = tmp_path / "finished"
    cmd = child(
        "import os, sys, time; from pathlib import Path; os.close(1); os.close(2); "
        "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(10); Path(sys.argv[2]).touch()",
        str(pidfile),
        str(finished),
    )
    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded_ssh(cmd, timeout=2, max_output_bytes=4)
    assert not finished.exists()
    with pytest.raises(ChildProcessError):
        os.waitpid(int(pidfile.read_text()), os.WNOHANG)
