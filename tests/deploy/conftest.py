"""Filesystem boundaries for exercising the baked kernel installers."""

import shlex
from collections.abc import Callable
from pathlib import Path

import pytest

_HELPERS = Path(__file__).resolve().parents[2] / "deploy/remote-libvirt-guest-helpers"


@pytest.fixture
def debug_args(tmp_path: Path) -> Callable[[Path], list[str]]:
    """Wire the real stager to a disposable debug directory and a five-byte upload."""
    stager = tmp_path / "kdive_stage_vmlinux.py"
    stager.write_text(
        (_HELPERS / stager.name)
        .read_text()
        .replace('Path("/usr/lib/debug/lib/modules")', f"Path({str(tmp_path / 'debug')!r})")
    )
    upload = tmp_path / "upload"
    upload.write_bytes(b"DWARF")

    def configure(helper: Path) -> list[str]:
        helper.write_text(
            helper.read_text().replace(
                "/usr/local/sbin/kdive_stage_vmlinux.py", shlex.quote(str(stager))
            )
        )
        return [
            "--debuginfo-url",
            upload.as_uri(),
            "--debuginfo-bytes",
            "5",
            "--install-timeout-seconds",
            "1800",
        ]

    return configure
