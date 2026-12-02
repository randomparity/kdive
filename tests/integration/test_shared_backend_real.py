"""Real-container proof that shared_container starts exactly one backend and stops it
by id (AC1 real, AC6b). Skips without Docker; hard-fails under KDIVE_REQUIRE_DOCKER."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import psycopg
import pytest

from tests.db import conftest as db_conftest
from tests.support import xdist_backend


def test_one_real_container_for_two_holders(tmp_path: Path) -> None:
    xdist_backend.skip_without_docker()
    starts: list[str] = []

    def counting_start(labels: Mapping[str, str]) -> tuple[str, str]:
        url, cid = db_conftest._start_postgres(labels)
        starts.append(cid)
        return url, cid

    def acquire():
        return xdist_backend.shared_container(
            tmp_path,
            "pg-real",
            witness_root=xdist_backend.backend_witness_root(tmp_path),
            start=counting_start,
            stop=db_conftest._stop_postgres,
        )

    with acquire() as url_a, acquire() as url_b:
        assert url_a == url_b
        assert len(starts) == 1  # one real container for two concurrent holders
        max_conn = xdist_backend.postgres_max_connections()
        admin = xdist_backend.with_database_name(url_a, "postgres")
        with psycopg.connect(admin, autocommit=True) as conn:
            row = conn.execute("SHOW max_connections").fetchone()
            assert row is not None
            assert int(row[0]) >= max_conn  # AC6b: server sized for the worker count

    # after the last release the container is gone
    import docker.errors
    from testcontainers.core.docker_client import DockerClient

    with pytest.raises(docker.errors.NotFound):
        DockerClient().client.containers.get(starts[0])
