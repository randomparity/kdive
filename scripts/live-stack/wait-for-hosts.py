#!/usr/bin/env python3
"""Wait until the reconciler has read the KDIVE host ID of every registered host (ADR-0903).

Exit 0 if every host is open, 1 if one is closed or still unread at the end. Prints each closed
resource with its reason, never the ID. A cordoned host takes no work anyway and is not looked at.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

import psycopg
from psycopg.rows import dict_row

from kdive.domain.catalog.resources import HostBlock, Resource


def closed_hosts(dsn: str) -> list[Resource] | None:
    """Return each closed resource, or ``None`` if none is registered."""
    with psycopg.connect(dsn) as conn, conn.cursor(row_factory=dict_row) as cur:
        rows = cur.execute("SELECT * FROM resources ORDER BY id").fetchall()
    hosts = [Resource.model_validate(row) for row in rows]
    return [host for host in hosts if host.closed_by and not host.cordoned] if hosts else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float, default=90, help="seconds to wait at most")
    limit = time.monotonic() + parser.parse_args().timeout
    dsn = os.environ["KDIVE_RECONCILER_DATABASE_URL"]
    while True:
        closed = closed_hosts(dsn)
        unread = closed is None or any(host.closed_by is HostBlock.NOT_READ for host in closed)
        if not unread or time.monotonic() >= limit:
            break
        time.sleep(2)
    if closed is None:
        print("no host is registered", file=sys.stderr)
        return 1
    for host in closed:
        print(f"{host.kind} resource {host.id} is closed: {host.closed_by}", file=sys.stderr)
    return 1 if closed else 0


if __name__ == "__main__":
    raise SystemExit(main())
