"""Exercise the SeaweedFS builder's module resolution retry policy."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "deploy/seaweedfs/download-modules.sh"
_RESET = (
    'weed/sink.go:8:2: example.com/module@v1.0.0: read "https://proxy.golang.org/'
    'example.com/module/@v/v1.0.0.zip": stream error: stream ID 259; '
    "INTERNAL_ERROR; received from peer"
)
_CHECKSUM = "verifying example.com/other@v1.0.0: checksum mismatch"
_SUCCESS_DIAGNOSTIC = "go: downloading example.com/final v1.0.0"


@pytest.mark.parametrize(
    ("failures", "diagnostic", "status", "delays"),
    [
        (0, "", 0, ()),
        (1, _RESET, 0, (2,)),
        (3, _RESET, 17, (2, 4)),
        (3, _CHECKSUM, 17, ()),
        (3, f"{_RESET}\n{_CHECKSUM}", 17, ()),
        (3, "", 17, ()),
    ],
    ids=["success", "recovers", "exhausted", "checksum", "mixed-failure", "unknown"],
)
def test_module_resolution_retry(
    tmp_path: Path, failures: int, diagnostic: str, status: int, delays: tuple[int, ...]
) -> None:
    go = tmp_path / "go"
    go.write_text(
        """#!/bin/sh
printf 'go %s\n' "$*" >> "$TRACE"
if [ "$(grep -c '^go ' "$TRACE")" -le "$GO_FAILURES" ]; then
  printf 'go: downloading example.com/module v1.0.0\n%s\n' "$GO_DIAGNOSTIC" >&2
  exit 17
fi
printf '%s\n' "$GO_SUCCESS_DIAGNOSTIC" >&2
"""
    )
    sleep = tmp_path / "sleep"
    sleep.write_text("""#!/bin/sh
printf 'sleep %s\n' "$*" >> "$TRACE"
""")
    go.chmod(0o755)
    sleep.chmod(0o755)
    trace = tmp_path / "trace"
    result = subprocess.run(
        ["sh", str(_SCRIPT)],
        env=os.environ
        | {
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "TRACE": str(trace),
            "GO_FAILURES": str(failures),
            "GO_DIAGNOSTIC": diagnostic,
            "GO_SUCCESS_DIAGNOSTIC": _SUCCESS_DIAGNOSTIC,
        },
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == status, result.stderr
    expected = ["go list -deps ./weed"]
    for delay in delays:
        expected.extend((f"sleep {delay}", "go list -deps ./weed"))
    assert trace.read_text().splitlines() == expected
    if status == 0:
        assert _SUCCESS_DIAGNOSTIC in result.stderr
    if diagnostic:
        assert diagnostic in result.stderr
