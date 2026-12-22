#!/usr/bin/env python3
"""Fail when a provider contract change leaves the fault-inject reference fake behind.

A change to the provider contract (``providers/core/runtime.py``, ``providers/ports/``) must
also change the reference fake (``providers/fault_inject/``) or a provider-neutral contract
suite (``tests/providers/contract/``), or carry a commit trailer that says why not:

    Fake-impact: none -- <reason>

The check also reports, without failing, commits that change recovery-shaped code in a real
provider (retry, cleanup, recovery, restore, adopt, tombstone) while touching neither the
shared caller (``jobs/``, ``reconciler/``, ``domain/capacity/state.py``) nor the fake. Those
are candidates for a backend gap patched inside one provider (#3917).

Usage: check_fake_moves_with_contract.py [BASE_REF]   (default: origin/main)
"""

from __future__ import annotations

import re
import subprocess
import sys

CONTRACT = (
    "src/kdive/providers/core/runtime.py",
    "src/kdive/providers/ports/",
)
REFERENCE = (
    "src/kdive/providers/fault_inject/",
    "tests/providers/fault_inject/",
    "tests/providers/contract/",
)
REAL = (
    "src/kdive/providers/local_libvirt/",
    "src/kdive/providers/remote_libvirt/",
)
SHARED_CALLER = (
    "src/kdive/jobs/",
    "src/kdive/reconciler/",
    "src/kdive/domain/capacity/state.py",
)
TRAILER = re.compile(r"^Fake-impact:\s*none\s*(--|—|-)\s*\S", re.MULTILINE)
RECOVERY_WORDS = re.compile(r"retry|recover|cleanup|clean up|restore|adopt|tombstone|reap", re.I)


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def _touches(paths: list[str], prefixes: tuple[str, ...]) -> bool:
    return any(path.startswith(prefixes) for path in paths)


def main(argv: list[str]) -> int:
    base = argv[1] if len(argv) > 1 else "origin/main"
    commits = _git("rev-list", "--no-merges", f"{base}..HEAD").split()
    failures: list[str] = []
    notices: list[str] = []
    for sha in commits:
        paths = _git("show", "--name-only", "--format=", sha).split()
        message = _git("show", "-s", "--format=%B", sha)
        subject = message.splitlines()[0] if message else sha
        short = sha[:9]
        if (
            _touches(paths, CONTRACT)
            and not _touches(paths, REFERENCE)
            and not TRAILER.search(message)
        ):
            failures.append(f"{short} {subject}")
        if (
            _touches(paths, REAL)
            and not _touches(paths, SHARED_CALLER + REFERENCE + CONTRACT)
            and RECOVERY_WORDS.search(subject)
        ):
            notices.append(f"{short} {subject}")
    for line in notices:
        print(
            f"notice: provider-only recovery change, check for a backend gap: {line}",
            file=sys.stderr,
        )
    if failures:
        print(
            "These commits change the provider contract without changing the fault-inject "
            "fake or a contract suite. Move the fake with the contract, or add a trailer "
            "'Fake-impact: none -- <reason>':",
            file=sys.stderr,
        )
        for line in failures:
            print(f"  {line}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
