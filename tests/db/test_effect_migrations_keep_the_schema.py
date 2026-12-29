"""Migrations keep the recorded operations and the schema that were there before (#3943)."""

from __future__ import annotations

import re
from typing import Any, LiteralString

import psycopg
import pytest

from kdive.db import migrate

_OPERATIONS: LiteralString = (
    "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'effects_operation_check'"
)
# Functions, constraints, triggers, tables, views, sequences, columns, indexes
# and policies of the schema with their definitions and rights, by kind and name.
_SCHEMA: LiteralString = """
SELECT 'function ' || p.oid::regprocedure, concat_ws(' ', pg_get_functiondef(p.oid), p.proacl)
FROM pg_proc AS p WHERE p.pronamespace = 'public'::regnamespace AND p.prokind = 'f'
UNION ALL
SELECT 'constraint ' || conrelid::regclass || ' ' || conname, pg_get_constraintdef(oid)
FROM pg_constraint WHERE connamespace = 'public'::regnamespace AND conrelid <> 0
UNION ALL
SELECT 'trigger ' || tgrelid::regclass || ' ' || tgname,
       concat_ws(' ', tgenabled, pg_get_triggerdef(oid))
FROM pg_trigger WHERE NOT tgisinternal
UNION ALL
SELECT 'relation ' || oid::regclass, concat_ws(' ', relkind, relowner::regrole, relrowsecurity,
       relforcerowsecurity, relacl, CASE WHEN relkind IN ('v', 'm') THEN pg_get_viewdef(oid) END)
FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p', 'v', 'm', 'S')
UNION ALL
SELECT 'column ' || a.attrelid::regclass || '.' || a.attname, concat_ws(' ',
       format_type(a.atttypid, a.atttypmod), a.attnotnull,
       pg_get_expr(d.adbin, d.adrelid), a.attacl)
FROM pg_attribute AS a JOIN pg_class AS c ON c.oid = a.attrelid
LEFT JOIN pg_attrdef AS d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm')
  AND a.attnum > 0 AND NOT a.attisdropped
UNION ALL
SELECT 'index ' || indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'
UNION ALL
SELECT 'policy ' || tablename || ' ' || policyname,
       concat_ws(' ', permissive, roles, cmd, qual, with_check)
FROM pg_policies WHERE schemaname = 'public'
"""


def _migrate_through(conn: psycopg.Connection[Any], version: str) -> list[str]:
    """Apply the migrations up to ``version``; return those that were new."""
    known = [found for found in migrate.discover_migrations() if found.version <= version]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(migrate, "discover_migrations", lambda *_: known)
        return migrate.apply_migrations(conn)


def _operations(conn: psycopg.Connection[Any]) -> set[str]:
    row = conn.execute(_OPERATIONS).fetchone()
    assert row is not None, "the list of operations is gone"
    return set(re.findall(r"'(\w+)'", row[0]))


def test_no_migration_drops_a_recorded_operation(pg_conn: psycopg.Connection[Any]) -> None:
    # 0218 made the list. Every later state is compared, however a migration changes it.
    _migrate_through(pg_conn, "0218")
    before = _operations(pg_conn)
    for found in migrate.discover_migrations():
        if found.version <= "0218":
            continue
        _migrate_through(pg_conn, found.version)
        after = _operations(pg_conn)
        assert before <= after, f"{found.version} drops {sorted(before - after)}"
        before = after
    assert {"diagnostic_sysrq", "capture_vmcore"} <= before


@pytest.mark.parametrize(
    ("version", "changed", "added"),
    [
        (
            "0229",
            set(),
            {
                "function protect_recorded_vmcores()",
                "trigger vmcore_capture_executions protect_recorded_vmcores",
            },
        ),
        (
            "0231",
            {"function protect_recorded_vmcores()"},
            {
                "column vmcore_capture_executions.raw_sha256",
                "column vmcore_capture_executions.redacted_sha256",
            },
        ),
    ],
)
def test_a_migration_changes_nothing_else(
    pg_conn: psycopg.Connection[Any], version: str, changed: set[str], added: set[str]
) -> None:
    known = [found.version for found in migrate.discover_migrations()]
    _migrate_through(pg_conn, known[known.index(version) - 1])
    before = dict(pg_conn.execute(_SCHEMA).fetchall())
    assert _migrate_through(pg_conn, version) == [version]
    after = dict(pg_conn.execute(_SCHEMA).fetchall())

    assert {name for name in before if after.get(name) != before[name]} == changed
    assert set(after) - set(before) == added


def test_0230_changes_only_the_rules_for_recorded_operations(
    pg_conn: psycopg.Connection[Any],
) -> None:
    _migrate_through(pg_conn, "0229")
    before = dict(pg_conn.execute(_SCHEMA).fetchall())
    assert _migrate_through(pg_conn, "0230") == ["0230"]
    after = dict(pg_conn.execute(_SCHEMA).fetchall())

    assert set(after) == set(before)
    assert {name for name in before if after[name] != before[name]} == {
        "constraint effects effects_operation_check",
        "constraint effects effects_one_owner",
    }


def test_0232_adds_only_the_run_of_a_debug_session(pg_conn: psycopg.Connection[Any]) -> None:
    _migrate_through(pg_conn, "0231")
    before = dict(pg_conn.execute(_SCHEMA).fetchall())
    assert _migrate_through(pg_conn, "0232") == ["0232"]
    after = dict(pg_conn.execute(_SCHEMA).fetchall())

    assert {name: after.get(name) for name in before} == before
    assert set(after) - set(before) == {
        "column debug_sessions.service_run",
        "constraint debug_sessions debug_sessions_service_run_fkey",
        "function own_service_run(bytea)",
        "function service_run_ended(uuid)",
    }
