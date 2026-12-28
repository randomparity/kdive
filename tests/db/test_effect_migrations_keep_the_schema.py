"""A migration that replaces a shared list or function must keep what is already in it (#3943)."""

from __future__ import annotations

import re
from typing import Any, LiteralString

import psycopg
import pytest

from kdive.db import migrate

_OPERATIONS: LiteralString = (
    "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'effects_operation_check'"
)
# Every function, constraint, trigger and column of the schema, with its definition.
_SCHEMA: LiteralString = """
SELECT 'function ' || p.oid::regprocedure, pg_get_functiondef(p.oid) || coalesce(p.proacl::text, '')
FROM pg_proc AS p WHERE p.pronamespace = 'public'::regnamespace AND p.prokind = 'f'
UNION ALL
SELECT 'constraint ' || conrelid::regclass || ' ' || conname, pg_get_constraintdef(oid)
FROM pg_constraint WHERE connamespace = 'public'::regnamespace AND conrelid <> 0
UNION ALL
SELECT 'trigger ' || tgrelid::regclass || ' ' || tgname, pg_get_triggerdef(oid)
FROM pg_trigger WHERE NOT tgisinternal
UNION ALL
SELECT 'column ' || table_name || '.' || column_name,
       concat_ws(' ', data_type, is_nullable, column_default)
FROM information_schema.columns WHERE table_schema = 'public'
"""


def _migrate_through(conn: psycopg.Connection[Any], version: str) -> list[str]:
    """Apply the migrations up to ``version``; return those that were new."""
    known = [found for found in migrate.discover_migrations() if found.version <= version]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(migrate, "discover_migrations", lambda *_: known)
        return migrate.apply_migrations(conn)


def _operations(conn: psycopg.Connection[Any]) -> set[str]:
    row = conn.execute(_OPERATIONS).fetchone()
    assert row is not None
    return set(re.findall(r"'(\w+)'", row[0]))


def test_no_migration_drops_a_recorded_operation(pg_conn: psycopg.Connection[Any]) -> None:
    replaced = [
        found.version
        for found in migrate.discover_migrations()
        if "ADD CONSTRAINT effects_operation_check"
        in (migrate.SCHEMA_DIR / found.filename).read_text()
    ]
    assert {"0227", "0228"} <= set(replaced)
    before: set[str] = set()
    for version in replaced:
        _migrate_through(pg_conn, version)
        after = _operations(pg_conn)
        assert before < after, f"{version} drops {sorted(before - after)}"
        before = after
    assert {"diagnostic_sysrq", "capture_vmcore"} <= before


def test_0229_changes_nothing_that_was_there(pg_conn: psycopg.Connection[Any]) -> None:
    _migrate_through(pg_conn, "0228")
    before = dict(pg_conn.execute(_SCHEMA).fetchall())
    assert _migrate_through(pg_conn, "0229") == ["0229"]
    after = dict(pg_conn.execute(_SCHEMA).fetchall())

    assert {name: after.get(name) for name in before} == before
    assert set(after) - set(before) == {
        "function protect_recorded_vmcores()",
        "trigger vmcore_capture_executions protect_recorded_vmcores",
    }
