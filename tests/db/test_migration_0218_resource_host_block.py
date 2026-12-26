"""Migration 0218 opens one row for each KDIVE host ID that was already read (#3941, ADR-0903)."""

from __future__ import annotations

from uuid import UUID

import psycopg
import pytest

from kdive.db import migrate

_ONE, _SHARED, _CORDONED = (UUID(int=n) for n in (1, 2, 3))

# name, kind, host_id, cordoned, age in days
_BEFORE = [
    ("one", "local-libvirt", _ONE, False, 0),
    ("one-that-is-cordoned", "remote-libvirt", _CORDONED, True, 0),
    ("no-id", "remote-libvirt", None, False, 9),
    ("shared-old-cordoned", "remote-libvirt", _SHARED, True, 3),
    ("shared-old", "remote-libvirt", _SHARED, False, 2),
    ("shared-new", "remote-libvirt", _SHARED, False, 1),
    ("no-libvirt", "byo-host", None, False, 0),
]
_AFTER = {
    "one": (_ONE, None),
    "one-that-is-cordoned": (_CORDONED, None),
    "no-id": (None, "not_read"),
    "shared-old-cordoned": (_SHARED, "duplicate"),
    "shared-old": (_SHARED, None),
    "shared-new": (_SHARED, "duplicate"),
    "no-libvirt": (None, "not_read"),  # the domain model never closes this kind
}


def test_existing_rows(pg_conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    every = migrate.discover_migrations()
    before = [migration for migration in every if migration.version < "0218"]
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "discover_migrations", lambda *_: before)
        migrate.apply_migrations(pg_conn)
    for name, kind, host_id, cordoned, age in _BEFORE:
        pg_conn.execute(
            "INSERT INTO resources (kind, name, pool, cost_class, status, host_uri, host_id, "
            "cordoned, created_at) VALUES (%s, %s, 'p', 'c', 'available', %s, %s, %s, "
            "now() - make_interval(days => %s))",
            (kind, name, f"test://{name}", host_id, cordoned, age),
        )

    assert migrate.apply_migrations(pg_conn)[0] == "0218"

    rows = pg_conn.execute("SELECT name, accepted_host_id, host_block FROM resources").fetchall()
    assert {row[0]: row[1:] for row in rows} == _AFTER
    with pytest.raises(psycopg.errors.UniqueViolation), pg_conn.transaction():
        pg_conn.execute("UPDATE resources SET host_block = NULL WHERE name = 'shared-new'")
    with pytest.raises(psycopg.errors.CheckViolation), pg_conn.transaction():
        pg_conn.execute("UPDATE resources SET host_block = NULL WHERE name = 'no-id'")
