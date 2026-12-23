"""Disposable-Postgres fixtures for the db tests (ADR-0015, ADR-0401, ADR-0419).

`postgres_url` yields a per-worker database on a backend shared for the whole run.
It first honors `KDIVE_TEST_PG_URL` (a running server, e.g. `just compose-up`); with
no override it lazily starts one shared testcontainer coordinated across xdist
workers (`tests/support/xdist_backend`). Each worker owns a
`kdive_test_<worker>_<token>` database; `pg_conn` empties `public` per test — used
only by the migration-runner tests in this directory that deliberately build partial
or staged schema states. Every other db-backed test uses `migrated_url` instead: it
migrates its own per-worker database exactly once (`_migrated_db`, session-scoped)
and resets state per test by truncating every application table and restoring a
snapshot of its post-migration rows (ADR-0419) — far cheaper than replaying all
migrations per test — and is kept on a separate database so `pg_conn`'s
drop+recreate can never invalidate the "already migrated" assumption `migrated_url`
relies on. When Docker is unreachable the fixture skips, unless
`KDIVE_REQUIRE_DOCKER=1`, which re-raises so a broken runner cannot mask the suite.
On a *persistent* override backend, crashed runs leave `kdive_test_*` databases that
must be swept periodically (ADR-0401 residual). On the container path a killed run
strands the container itself; the next run to start one reaps it, keyed to a lock the
owning run holds while alive, so a concurrent suite's container is never taken
(ADR-0551, #1910).
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
import pytest
from psycopg import sql

from kdive.db import migrate
from tests.support import xdist_backend

# Pinned to the manifest-list digest so a re-tag of `postgres:17` on Docker Hub cannot
# silently change what the schema-test gate asserts (ADR-0505 shape, #1921).
# To update: `docker pull postgres:17` and replace the digest with the new one.
_POSTGRES_IMAGE = (
    "postgres:17@sha256:0d938e975177bef9f1f61f3f9dbcf2e0aa0a139568f66d3415ed8892eb97f6ac"  # noqa: E501  # 17
)
_POSTGRES_DATA_DIR = "/var/lib/postgresql/data"


def _start_postgres(labels: Mapping[str, str]) -> tuple[str, str]:
    """Start one shared Postgres testcontainer; return (server_url, container_id)."""
    from testcontainers.community.postgres import PostgresContainer
    from testcontainers.core.config import testcontainers_config

    # Ryuk stays disabled: its reap is keyed to the creating process, and this container is
    # deliberately shared across xdist workers (ADR-0401). Crash coverage comes instead from
    # `labels`, which let the next run reap this container if we are killed (ADR-0551) —
    # and from sweeping any container a previous run left behind, before starting ours.
    testcontainers_config.ryuk_disabled = True
    xdist_backend.sweep_stale_backend_containers()
    container = (
        PostgresContainer(_POSTGRES_IMAGE)
        .with_command(f"postgres -c max_connections={xdist_backend.postgres_max_connections()}")
        # The data has no value after the run, so it lives in memory: on a slow disk every
        # commit otherwise waits for it and starves the cluster-global role lock (#3854).
        .with_tmpfs_mount(_POSTGRES_DATA_DIR, "rw")
        .with_kwargs(labels=dict(labels))
    )
    container.start()
    return container.get_connection_url(driver=None), container.get_wrapped_container().id


def _stop_postgres(container_id: str) -> None:
    import docker.errors
    from testcontainers.core.docker_client import DockerClient

    with suppress(docker.errors.NotFound):  # already reaped — nothing to stop
        # `v=True` is load-bearing for any container without the tmpfs mount over the data
        # directory: postgres:17 declares VOLUME /var/lib/postgresql/data, so such a container
        # gets an anonymous volume, and removing it without `v` leaves that volume dangling —
        # one per run, holding the whole run's per-worker databases (measured up to 2.4 GB).
        # The fixture's own container mounts tmpfs there and creates no volume.
        DockerClient().client.containers.get(container_id).remove(force=True, v=True)


def _server_url_without_db(url: str) -> str:
    """Strip any database path so we can connect to the server to CREATE DATABASE."""
    return xdist_backend.with_database_name(url, "postgres")


@contextmanager
def _cluster_global_role_lock(
    postgres_url: str,
    *,
    timeout_ms: int = 60_000,
    _on_connect: Callable[[int], None] | None = None,
) -> Generator[None]:
    """Serialize test operations that can mutate cluster-global runtime roles."""
    if timeout_ms <= 0:
        raise ValueError("cluster-global role lock timeout_ms must be greater than zero")

    admin_url = _server_url_without_db(postgres_url)
    conn = psycopg.connect(admin_url, autocommit=True)
    try:
        if _on_connect is not None:
            _on_connect(conn.info.backend_pid)
        conn.execute(
            "SELECT set_config('statement_timeout', %s, false)",
            (f"{timeout_ms}ms",),
        )
        try:
            conn.execute(
                "SELECT pg_advisory_lock(%s, %s)",
                (migrate._LOCK_CLASS_MIGRATION, migrate._LOCK_OBJID),
            )
        except psycopg.errors.QueryCanceled as exc:
            conn.execute("SELECT set_config('statement_timeout', '0', false)")
            blockers = [
                str(row[0])
                for row in conn.execute(
                    """
                    SELECT pid
                    FROM pg_catalog.pg_locks
                    WHERE locktype = 'advisory'
                      AND database = (SELECT oid FROM pg_catalog.pg_database
                                      WHERE datname = current_database())
                      AND classid = %s
                      AND objid = %s
                      AND objsubid = 2
                      AND granted
                    ORDER BY pid
                    """,
                    (migrate._LOCK_CLASS_MIGRATION, migrate._LOCK_OBJID),
                ).fetchall()
            ]
            visible = ", ".join(blockers) if blockers else "none visible"
            raise RuntimeError(
                "cluster-global runtime-role test lock timed out after "
                f"{timeout_ms} milliseconds of PostgreSQL server elapsed time "
                "(per acquisition); protected operation did not start; "
                f"maintenance database=postgres, key=({migrate._LOCK_CLASS_MIGRATION}, "
                f"{migrate._LOCK_OBJID}), visible blocking backend PIDs={visible}; "
                "stop the stuck test worker or let it exit, then rerun"
            ) from exc
        yield
    finally:
        conn.close()


def _worker_db_name() -> str:
    """A fresh per-worker, run-unique database name."""
    return f"kdive_test_{xdist_backend.xdist_worker_id()}_{xdist_backend.worker_namespace_token()}"


def _postgres_connection_note(server_url: str, root: Path) -> str:
    """Project owned mapping evidence without retaining raw diagnostic values."""
    history = "unknown"
    comparison = "unavailable"
    try:
        state = json.loads((root / "kdive-pg.json").read_text())
        if _server_url_without_db(state["url"]) != _server_url_without_db(server_url):
            raise ValueError("unowned server")
        cid = state["container_id"]
        if (
            not isinstance(cid, str)
            or len(cid) != 64
            or any(c not in "0123456789abcdef" for c in cid)
        ):
            raise ValueError("unknown identity")
        history = "passed at acquisition"
        import docker

        client = docker.from_env()
        try:
            container = client.containers.get(cid)
            if container.id != cid:
                raise ValueError("identity mismatch")
            bindings = container.ports.get("5432/tcp")
            if not bindings:
                comparison = "missing"
            else:
                port = urlsplit(server_url).port or 5432
                raw_ports = [binding["HostPort"] for binding in bindings]
                if any(
                    not isinstance(p, str)
                    or not p.isascii()
                    or not p.isdecimal()
                    or not 0 < int(p) < 65536
                    for p in raw_ports
                ):
                    raise ValueError("invalid mapping")
                ports = [int(p) for p in raw_ports]
                comparison = "match" if port in ports else "mismatch"
        finally:
            client.close()
    except Exception:  # noqa: BLE001 - collection must preserve the connection exception
        comparison = "unavailable"
    try:
        host = urlsplit(server_url).hostname
        host_class = {
            "localhost": "loopback",
            "127.0.0.1": "loopback",
            "::1": "loopback",
            "host.docker.internal": "docker gateway",
        }.get(host, "other")
    except ValueError:
        host_class = "unknown"
    return (
        f"PostgreSQL fixture: internal readiness={history} (historical only); "
        f"external worker connection=failed; selected host class={host_class}; "
        f"published port comparison={comparison}; mapping does not prove reachability"
    )


def _provision_worker_db(
    server_url: str, dbname: str | None = None, *, owned_root: Path | None = None
) -> tuple[str, str]:
    """Create a database on `server_url`; return (worker_url, dbname).

    `dbname` defaults to a fresh `_worker_db_name()`; a test may pass an explicit name
    to exercise the same-name `DROP DATABASE IF EXISTS … FORCE` reclaim path.
    Only fixtures holding the shared container supply `owned_root`; direct and
    external-override callers leave it absent and receive no container diagnostic.
    """
    dbname = dbname or _worker_db_name()
    ident = sql.Identifier(dbname)
    admin = _server_url_without_db(server_url)
    try:
        connection = psycopg.connect(admin, autocommit=True)
    except psycopg.OperationalError as exc:
        if owned_root is not None:
            exc.add_note(_postgres_connection_note(server_url, owned_root))
        raise
    with connection as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(ident))
        conn.execute(sql.SQL("CREATE DATABASE {}").format(ident))
    return xdist_backend.with_database_name(server_url, dbname), dbname


def _drop_worker_db(server_url: str, dbname: str) -> None:
    admin = _server_url_without_db(server_url)
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(dbname))
        )


@contextmanager
def _acquire_pg_server(
    tmp_path_factory: pytest.TempPathFactory, *, require_docker: bool
) -> Generator[str]:
    """Yield the shared server URL: the override if set, else a shared container.

    Extracted from the fixture so the override / require-docker / skip decisions are
    directly testable (the tests monkeypatch `_start_postgres`).
    """
    override = os.environ.get("KDIVE_TEST_PG_URL")
    if override:
        yield override
        return

    try:
        import testcontainers.community.postgres  # noqa: F401
    except ImportError as exc:  # pragma: no cover - dev dep always present
        if require_docker:
            raise
        pytest.skip(f"testcontainers not installed: {exc}")

    root = xdist_backend.per_run_root(tmp_path_factory)
    with xdist_backend.shared_container_or_skip(
        root, "pg", start=_start_postgres, stop=_stop_postgres, require_docker=require_docker
    ) as server_url:
        yield server_url


@pytest.fixture(scope="session")
def postgres_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    require_docker = os.environ.get("KDIVE_REQUIRE_DOCKER") == "1"
    with _acquire_pg_server(tmp_path_factory, require_docker=require_docker) as server:
        worker_url, dbname = _provision_worker_db(
            server,
            owned_root=(
                None
                if os.environ.get("KDIVE_TEST_PG_URL")
                else xdist_backend.per_run_root(tmp_path_factory)
            ),
        )
        try:
            yield worker_url
        finally:
            _drop_worker_db(server, dbname)


@pytest.fixture
def pg_conn(postgres_url: str) -> Iterator[psycopg.Connection]:
    with (
        _cluster_global_role_lock(postgres_url),
        psycopg.connect(postgres_url, autocommit=True) as conn,
    ):
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        yield conn


def _application_tables(conn: psycopg.Connection) -> list[str]:
    """Base tables in ``public``, excluding the migration runner's own bookkeeping."""
    return [
        row[0]
        for row in conn.execute(
            """
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
              AND table_name != 'schema_migrations'
            ORDER BY table_name
            """
        ).fetchall()
    ]


def _copy_out(conn: psycopg.Connection, table: str) -> bytes:
    buf = bytearray()
    with (
        conn.cursor() as cur,
        cur.copy(
            sql.SQL("COPY {} TO STDOUT (FORMAT binary)").format(sql.Identifier(table))
        ) as copy,
    ):
        for chunk in copy:
            buf += chunk
    return bytes(buf)


def _copy_in(conn: psycopg.Connection, table: str, data: bytes) -> None:
    with (
        conn.cursor() as cur,
        cur.copy(
            sql.SQL("COPY {} FROM STDIN (FORMAT binary)").format(sql.Identifier(table))
        ) as copy,
    ):
        copy.write(data)


@dataclass(frozen=True)
class _MigratedWorkerDb:
    """A once-per-worker migrated database plus a snapshot of its post-migration rows.

    A handful of migrations seed reference data (`system_shapes`, `build_hosts`, …
    via `INSERT INTO` — see ``src/kdive/db/schema/``); a plain ``TRUNCATE`` would
    permanently discard those rows since migrations never re-run after the once-
    per-worker `apply_migrations` call. Capturing every table's exact bytes right
    after migration and replaying them on every reset restores that seed data too,
    without hard-coding which tables happen to carry it (ADR-0419).
    """

    url: str
    snapshot: dict[str, bytes]


@pytest.fixture(scope="session")
def _migrated_db(
    postgres_url: str, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[_MigratedWorkerDb]:
    """A second per-worker database, migrated exactly once for the session (ADR-0419).

    Deliberately a *different* database than ``postgres_url``: the migration-runner
    tests in this directory use ``pg_conn`` (built on ``postgres_url``) to drop and
    rebuild partial schema states, which would otherwise invalidate the "already
    migrated" assumption ``migrated_url`` relies on for its fast per-test reset.
    Depending on ``postgres_url`` rather than re-running ``_acquire_pg_server``
    costs nothing extra: it derives the same shared server from ``postgres_url``'s
    own conninfo (stripping its database path), so provisioning this second database
    is one more ``CREATE DATABASE`` plus one migration replay per worker, not a
    second container acquisition. It also nests this fixture's teardown inside
    ``postgres_url``'s, so the shared server is still alive when this database is
    dropped.
    """
    server = _server_url_without_db(postgres_url)
    worker_url, dbname = _provision_worker_db(
        server,
        owned_root=(
            None
            if os.environ.get("KDIVE_TEST_PG_URL")
            else xdist_backend.per_run_root(tmp_path_factory)
        ),
    )
    with (
        _cluster_global_role_lock(postgres_url),
        psycopg.connect(worker_url, autocommit=True) as conn,
    ):
        migrate.apply_migrations(conn)
        snapshot = {table: _copy_out(conn, table) for table in _application_tables(conn)}
    try:
        yield _MigratedWorkerDb(worker_url, snapshot)
    finally:
        _drop_worker_db(server, dbname)


def _reset_to_snapshot(conn: psycopg.Connection, snapshot: dict[str, bytes]) -> None:
    """``TRUNCATE`` every application table, then restore the post-migration snapshot.

    Cheaper than dropping the schema and replaying all migrations: the schema never
    changes between tests, so clearing rows and replaying the one-time seed data is
    enough to isolate one test from the next (ADR-0419).
    """
    if not snapshot:
        return
    names = sql.SQL(", ").join(sql.Identifier(t) for t in snapshot)
    conn.execute(sql.SQL("TRUNCATE {} RESTART IDENTITY CASCADE").format(names))
    for table, data in snapshot.items():
        _copy_in(conn, table, data)


@pytest.fixture
def migrated_url(_migrated_db: _MigratedWorkerDb) -> str:
    """A migrated database, reset to its post-migration state for this test only.

    Migrations run once per worker (``_migrated_db``); each test starts from that
    exact snapshot via `TRUNCATE` + restore, not a full drop+remigrate. Tests that
    need the real migration runner to build up partial/staged schema states use
    ``pg_conn`` directly instead (see the migration-runner tests in this directory).
    """
    with psycopg.connect(_migrated_db.url, autocommit=True) as conn:
        _reset_to_snapshot(conn, _migrated_db.snapshot)
    return _migrated_db.url
