"""The start script waits, with a limit, until the hosts take work (#3941, ADR-0903)."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

import psycopg
import pytest

SCRIPT = Path(__file__).parents[2] / "scripts/live-stack/wait-for-hosts.py"


def _wait(url: str, timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--timeout", str(timeout)],
        env=os.environ | {"KDIVE_RECONCILER_DATABASE_URL": url},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _add(url: str, kind: str, block: str | None, *, cordoned: bool = False) -> None:
    with psycopg.connect(url) as conn:
        conn.execute(
            "INSERT INTO resources (kind, name, pool, cost_class, status, host_uri, "
            "accepted_host_id, host_block, cordoned) VALUES (%s, 'host', 'p', 'c', 'available', "
            "'test://x', gen_random_uuid(), %s, %s)",
            (kind, block, cordoned),
        )


@pytest.mark.parametrize(
    ("kind", "block", "code"),
    [
        ("local-libvirt", None, 0),
        ("byo-host", "not_read", 0),
        ("local-libvirt", "not_read", 1),
        ("local-libvirt", "missing", 1),
    ],
)
def test_the_result_says_if_every_host_takes_work(
    migrated_url: str, kind: str, block: str | None, code: int
) -> None:
    _add(migrated_url, kind, block)
    done = _wait(migrated_url, 0)
    assert done.returncode == code, done.stderr
    assert (f"is closed: {block}" in done.stderr) == bool(code)


def test_a_cordoned_host_is_not_waited_for(migrated_url: str) -> None:
    _add(migrated_url, "local-libvirt", "not_read", cordoned=True)
    assert _wait(migrated_url, 0).returncode == 0


def test_no_registered_host_is_not_success(migrated_url: str) -> None:
    done = _wait(migrated_url, 0)
    assert (done.returncode, done.stderr) == (1, "no host is registered\n")


def test_it_ends_when_the_id_was_read(migrated_url: str) -> None:
    _add(migrated_url, "local-libvirt", "not_read")

    def read() -> None:
        with psycopg.connect(migrated_url) as conn:
            conn.execute("UPDATE resources SET host_block = NULL")

    timer = threading.Timer(3, read)
    timer.start()
    try:
        assert _wait(migrated_url, 50).returncode == 0
    finally:
        timer.join()
