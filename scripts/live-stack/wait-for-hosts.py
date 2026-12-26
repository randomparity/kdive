#!/usr/bin/env python3
"""Wait until the reconciler has read the KDIVE host ID of every registered host (ADR-0903).

Exit 0 if every host is open, 1 if one is closed or still unread at the end. Prints each closed
resource with its reason, never the ID.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

import psycopg

_CLOSED = "SELECT id::text, kind, host_block FROM resources ORDER BY id"
_NOT_READ = "not_read"


def closed_hosts(dsn: str) -> list[tuple[str, str, str]] | None:
    """Return each closed resource as (id, kind, reason), or ``None`` if none is registered."""
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(_CLOSED).fetchall()
    return [row for row in rows if row[2] and row[1] != "byo-host"] if rows else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float, default=90, help="seconds to wait at most")
    limit = time.monotonic() + parser.parse_args().timeout
    dsn = os.environ["KDIVE_RECONCILER_DATABASE_URL"]
    while True:
        closed = closed_hosts(dsn)
        unread = closed is None or any(reason == _NOT_READ for _, _, reason in closed)
        if not unread or time.monotonic() >= limit:
            break
        time.sleep(2)
    if closed is None:
        print("no host is registered", file=sys.stderr)
        return 1
    for resource, kind, reason in closed:
        print(f"{kind} resource {resource} is closed: {reason}", file=sys.stderr)
    return 1 if closed else 0


if __name__ == "__main__":
    raise SystemExit(main())
