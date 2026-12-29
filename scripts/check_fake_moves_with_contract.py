#!/usr/bin/env python3
"""Fail when a provider contract or job ownership change leaves the reference fake behind.

A change to the provider contract (``providers/core/runtime.py``, ``providers/ports/``) must
also change the reference fake (``providers/fault_inject/``) or a provider-neutral contract
suite (``tests/providers/contract/``), or carry a commit trailer that says why not. A change to
the code that claims, finishes, recovers or repairs job work (``OWNERSHIP``) has the same choice,
and may change the ownership tests (``tests/integration/ownership/``) instead. The trailer:

    Fake-impact: none -- <reason>

The check also reports, without failing, commits that change recovery-shaped code in a real
provider (retry, cleanup, recovery, restore, adopt, tombstone) while touching neither the
shared caller (``jobs/``, ``reconciler/``, ``domain/capacity/state.py``) nor the fake. Those
are candidates for a backend gap patched inside one provider (#3917).

It fails on a shallow clone, whose missing history would hide commits. CI passes
``--require-commits``, so that a wrong base cannot pass by selecting nothing.

Usage: check_fake_moves_with_contract.py [BASE_REF] [--require-commits]   (default: origin/main)
"""

from __future__ import annotations

import argparse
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
# Code that decides who holds a job, or acts on a job, its System or its leftovers once that work
# is judged over. Two handlers are here, runs/install.py and systems.py, which also publishes System
# results and discharges teardown cleanup. The others are uncovered until their finishing code is
# converted (#3940). Payloads, telemetry, enqueueing and object-store retention are left out.
OWNERSHIP = (
    "src/kdive/jobs/queue.py",
    "src/kdive/jobs/worker.py",
    "src/kdive/jobs/capture_spool.py",
    "src/kdive/jobs/capture_operations/recovery.py",
    "src/kdive/jobs/capture_operations/supervisor.py",
    "src/kdive/jobs/capture_operations/storage/publication.py",
    "src/kdive/jobs/capture_operations/storage/repository.py",
    "src/kdive/jobs/handlers/runs/install.py",
    "src/kdive/jobs/handlers/systems.py",
    "src/kdive/reconciler/repairs/",
    "src/kdive/services/effects.py",
    "src/kdive/reconciler/cleanup/provider_resources/capture_reaping.py",
    "src/kdive/reconciler/cleanup/provider_resources/dump_volume_reaping.py",
    "src/kdive/reconciler/cleanup/provider_resources/provider_domain_reaping.py",
)
# Repairs that take over no job work. A new file under repairs/ is covered until listed here.
NOT_OWNERSHIP = (
    "src/kdive/reconciler/repairs/__init__.py",
    "src/kdive/reconciler/repairs/console_rotation.py",
)
OWNERSHIP_TESTS = ("tests/integration/ownership/",)
REAL = (
    "src/kdive/providers/local_libvirt/",
    "src/kdive/providers/remote_libvirt/",
)
SHARED_CALLER = (
    "src/kdive/jobs/",
    "src/kdive/reconciler/",
    "src/kdive/domain/capacity/state.py",
)
TRAILER = re.compile(r"^Fake-impact:[ \t]*none[ \t]*(--|—|-)[ \t]*[^\s-]", re.MULTILINE)
RECOVERY_WORDS = re.compile(r"retry|recover|cleanup|clean up|restore|adopt|tombstone|reap", re.I)


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def _touches(paths: list[str], prefixes: tuple[str, ...]) -> bool:
    return any(path.startswith(prefixes) for path in paths)


def _left_behind(paths: list[str]) -> str | None:
    """Name the kind of change that left the fake behind, or return None."""
    if _touches(paths, REFERENCE):
        return None
    if _touches(paths, CONTRACT):
        return "provider contract"
    ownership = [path for path in paths if path not in NOT_OWNERSHIP]
    if _touches(ownership, OWNERSHIP) and not _touches(paths, OWNERSHIP_TESTS):
        return "job ownership"
    return None


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Check that the fake moves with the contract.")
    parser.add_argument("base", nargs="?", default="origin/main")
    parser.add_argument("--require-commits", action="store_true")
    args = parser.parse_args(argv[1:])
    if _git("rev-parse", "--is-shallow-repository").strip() == "true":
        print("fake-guard: shallow clone; run 'git fetch --unshallow' first", file=sys.stderr)
        return 1
    commits = _git("rev-list", "--no-merges", f"{args.base}..HEAD").split()
    print(f"fake-guard: checking {len(commits)} commit(s) in {args.base}..HEAD")
    if args.require_commits and not commits:
        print("fake-guard: found no commits to check; pass the right base", file=sys.stderr)
        return 1
    failures: list[str] = []
    notices: list[str] = []
    for sha in commits:
        paths = _git("show", "--no-renames", "--name-only", "--format=", sha).split()
        message = _git("show", "-s", "--format=%B", sha)
        subject = message.splitlines()[0] if message else sha
        short = sha[:9]
        kind = _left_behind(paths)
        if kind is not None and not TRAILER.search(message):
            failures.append(f"{short} ({kind}) {subject}")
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
            "These commits change the provider contract or job ownership code without changing "
            "the fault-inject fake or a contract suite. Move the fake with them (for job "
            "ownership, tests/integration/ownership/ also counts), or add a trailer "
            "'Fake-impact: none -- <reason>':",
            file=sys.stderr,
        )
        for line in failures:
            print(f"  {line}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
