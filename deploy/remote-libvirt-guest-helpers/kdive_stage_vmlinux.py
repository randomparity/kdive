"""Place one uploaded DWARF image on the filesystem searched by guest drgn."""

import os
import re
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

# Same measured guest budget as the local install path (#3125).
HEADROOM = 512 * 1024 * 1024
DEBUG_MODULES = Path("/usr/lib/debug/lib/modules")


def fail(message, status=1):
    print("kdive-install-kernel: " + message, file=sys.stderr)
    return status


def stage(directory, url, size):
    directory.mkdir(mode=0o755, parents=True, exist_ok=True)
    stats = os.statvfs(directory)
    free = stats.f_bavail * stats.f_frsize
    if free < size + HEADROOM:
        return fail(
            f"vmlinux needs {size} bytes plus {HEADROOM} bytes of headroom; "
            f"{free} bytes available at {directory}; enlarge the root disk or use smaller DWARF"
        )

    with tempfile.NamedTemporaryFile(dir=directory, prefix=".vmlinux-", delete=False) as partial:
        try:
            result = subprocess.run(
                [
                    "curl",
                    "-fsSL",
                    "--retry",
                    "3",
                    "--max-filesize",
                    str(size),
                    "-o",
                    partial.name,
                    "--",
                    url,
                ],
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if result.returncode == 23:
                return fail("could not write vmlinux; check guest disk space and permissions")
            if result.returncode:
                return fail(f"vmlinux download failed (curl exit {result.returncode})", 75)
            fd = partial.fileno()
            if os.fstat(fd).st_size != size:
                return fail("vmlinux download did not match the expected object size", 75)
            os.fchmod(fd, 0o644)
            os.fsync(fd)
            partial.close()
            os.replace(partial.name, directory / "vmlinux")
        finally:
            with suppress(FileNotFoundError):
                os.unlink(partial.name)
    return 0


def main(args):
    if len(args) != 3:
        return fail("vmlinux staging requires a release, URL and byte count")
    release, url, raw_size = args
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", release):
        return fail("invalid kernel module release for vmlinux staging")
    if not url or not re.fullmatch(r"[1-9][0-9]{0,18}", raw_size):
        return fail("vmlinux staging requires a nonempty URL and positive object size")
    try:
        return stage(DEBUG_MODULES / release, url, int(raw_size))
    except OSError as exc:
        return fail(f"could not stage vmlinux: {exc.strerror}; check guest tools and filesystem")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
