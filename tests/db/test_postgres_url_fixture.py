from __future__ import annotations

from collections.abc import Generator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path

import psycopg
import pytest

from tests.db import conftest as db_conftest
from tests.support import xdist_backend

_DATA_DIR = db_conftest._POSTGRES_DATA_DIR


def _isolate_root(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Point per_run_root at a private dir so these direct _acquire_pg_server calls do
    not read or perturb the real session container's shared coordination state."""
    monkeypatch.setattr(db_conftest.xdist_backend, "per_run_root", lambda _factory: root)
    monkeypatch.setattr(xdist_backend, "_RUNNER_WITNESS_ROOT", root)


def test_server_url_without_db_strips_path() -> None:
    assert db_conftest._server_url_without_db("postgresql://u:p@h:5432/test") == (
        "postgresql://u:p@h:5432/postgres"
    )


def test_override_is_selected_without_starting_a_container(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    monkeypatch.setenv("KDIVE_TEST_PG_URL", "postgresql://u:p@h:5432/somedb")

    def _boom(_labels: Mapping[str, str]) -> tuple[str, str]:
        raise AssertionError("override path must not start a container")

    monkeypatch.setattr(db_conftest, "_start_postgres", _boom)
    with db_conftest._acquire_pg_server(tmp_path_factory, require_docker=False) as server:
        assert server == "postgresql://u:p@h:5432/somedb"


def test_require_docker_reraises_start_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    monkeypatch.delenv("KDIVE_TEST_PG_URL", raising=False)
    _isolate_root(monkeypatch, tmp_path)

    def _boom(_labels: Mapping[str, str]) -> tuple[str, str]:
        raise RuntimeError("docker down")

    monkeypatch.setattr(db_conftest, "_start_postgres", _boom)
    with (
        pytest.raises(RuntimeError),
        db_conftest._acquire_pg_server(tmp_path_factory, require_docker=True),
    ):
        pass


def test_no_docker_skips_when_not_required(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    monkeypatch.delenv("KDIVE_TEST_PG_URL", raising=False)
    _isolate_root(monkeypatch, tmp_path)

    def _boom(_labels: Mapping[str, str]) -> tuple[str, str]:
        raise RuntimeError("docker down")

    monkeypatch.setattr(db_conftest, "_start_postgres", _boom)
    # simulate Docker genuinely down so start-failure becomes a skip (not a real error)
    monkeypatch.setattr(db_conftest.xdist_backend, "docker_available", lambda: False)
    with (
        pytest.raises(pytest.skip.Exception),
        db_conftest._acquire_pg_server(tmp_path_factory, require_docker=False),
    ):
        pass


def test_real_error_propagates_even_when_not_required(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """A start failure while Docker IS up is a real error, not a masked skip."""
    monkeypatch.delenv("KDIVE_TEST_PG_URL", raising=False)
    _isolate_root(monkeypatch, tmp_path)

    def _boom(_labels: Mapping[str, str]) -> tuple[str, str]:
        raise RuntimeError("disk full writing state")

    monkeypatch.setattr(db_conftest, "_start_postgres", _boom)
    monkeypatch.setattr(db_conftest.xdist_backend, "docker_available", lambda: True)
    with (
        pytest.raises(RuntimeError),
        db_conftest._acquire_pg_server(tmp_path_factory, require_docker=False),
    ):
        pass


def test_provisioning_error_propagates_not_skipped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    monkeypatch.delenv("KDIVE_TEST_PG_URL", raising=False)
    _isolate_root(monkeypatch, tmp_path)
    monkeypatch.setattr(
        db_conftest, "_start_postgres", lambda _labels: ("postgresql://u:p@h:5432/test", "cid")
    )
    monkeypatch.setattr(db_conftest, "_stop_postgres", lambda _cid: None)
    with (
        pytest.raises(ValueError),  # a body error must NOT become pytest.skip
        db_conftest._acquire_pg_server(tmp_path_factory, require_docker=False),
    ):
        raise ValueError("provisioning blew up")


def test_stop_postgres_removes_the_containers_anonymous_volume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`remove` must be called with `v=True`.

    A container whose image declares a VOLUME (postgres:17 declares one at the data
    directory) gets an anonymous volume, and dropping `v` leaks one dangling volume per
    run — invisible to the suite (it stays green) and only noticed when the disk fills.
    Asserted on the call because the leak has no in-process observable; the real-Docker
    proof below covers the end state.
    """
    import testcontainers.core.docker_client as tc_docker

    calls: dict[str, object] = {}

    class _Container:
        def remove(self, **kwargs: object) -> None:
            calls.update(kwargs)

    class _Containers:
        def get(self, container_id: str) -> _Container:
            calls["container_id"] = container_id
            return _Container()

    class _Inner:
        containers = _Containers()

    class _DockerClient:
        client = _Inner()

    monkeypatch.setattr(tc_docker, "DockerClient", _DockerClient)
    db_conftest._stop_postgres("deadbeef")
    assert calls["container_id"] == "deadbeef"
    assert calls["v"] is True, "removal must delete the anonymous data volume"
    assert calls["force"] is True


@contextmanager
def _fixture_postgres(tmp_path: Path) -> Generator[tuple[str, Mapping[str, str]]]:
    """Start the real container the fixture starts, and stop it the way the fixture does.

    The liveness lock is held for the container's whole life: this host runs concurrent
    suites, and an unheld lock is precisely the signal that tells another run's sweep to
    reap the container out from under the caller (ADR-0551, #1910).
    """
    xdist_backend.skip_without_docker()
    with xdist_backend._hold_witness(xdist_backend.backend_witness_root(tmp_path), "pg") as labels:
        _server_url, container_id = db_conftest._start_postgres(labels)
        try:
            yield container_id, labels
        finally:
            db_conftest._stop_postgres(container_id)
            Path(labels[xdist_backend.LIVENESS_LABEL]).unlink()


def test_started_postgres_keeps_its_data_directory_on_tmpfs(tmp_path: Path) -> None:
    """The container `_start_postgres` starts holds its data in memory, not on disk.

    A disk-backed data directory makes every commit wait for the disk, which on a slow
    host starves the cluster-global role lock (#3854). Read off the running container:
    the kernel's own filesystem type for the data directory, so a builder argument that
    never reaches the daemon cannot pass, and no volume under it.
    """
    import docker

    client = docker.from_env()
    with _fixture_postgres(tmp_path) as (container_id, _labels):
        exit_code, output = client.containers.get(container_id).exec_run(
            ["stat", "-f", "-c", "%T", _DATA_DIR]
        )
        volume_mounts = [
            m for m in client.api.inspect_container(container_id)["Mounts"] if m["Type"] == "volume"
        ]

    assert exit_code == 0, output
    assert output.decode().strip() == "tmpfs", f"{_DATA_DIR} is not a tmpfs mount"
    assert not volume_mounts, f"the data directory still sits on a volume: {volume_mounts}"


def test_stop_postgres_leaves_no_dangling_volume_behind(tmp_path: Path) -> None:
    """End-to-end: stop a container that holds an anonymous volume the way the fixture
    stops its own, and assert the volume is gone.

    The fixture container keeps its data on tmpfs, so it creates no anonymous volume and
    cannot show the leak. A second container from the same image, created without the
    mount, does: Docker creates the image's VOLUME at create time, with no start needed.

    The volume is read off *that* container's own mounts rather than by diffing the
    daemon's volume list before and after. Under xdist the other workers are starting
    and stopping their own containers concurrently, so a global diff would attribute
    their volumes to this container and fail for someone else's leak.
    """
    import docker

    client = docker.from_env()
    with _fixture_postgres(tmp_path) as (container_id, labels):
        # The crash reaper is inert unless `with_kwargs(labels=…)` really reaches the
        # daemon, and every unit test in this suite would still pass if it did not
        # (ADR-0551, #1910). Read them back off the running container instead.
        container_labels = client.containers.get(container_id).labels
        assert container_labels[xdist_backend.BACKEND_LABEL] == "pg"
        assert labels.items() <= container_labels.items()
        volume_holder = client.containers.create(db_conftest._POSTGRES_IMAGE)
        try:
            mounts = client.api.inspect_container(volume_holder.id)["Mounts"]
            volumes = {m["Name"] for m in mounts}
        finally:
            db_conftest._stop_postgres(volume_holder.id)

    assert volumes, "the unmounted postgres image is expected to create an anonymous volume"
    surviving = volumes & {v.id for v in client.volumes.list()}
    # Reap before asserting: on a regression this test would otherwise leak a volume
    # per run — the very thing it exists to catch — and the failure output would be
    # buried under the disk growth it caused.
    for name in surviving:
        with suppress(Exception):
            client.volumes.get(name).remove(force=True)
    assert not surviving, f"teardown leaked anonymous volume(s): {surviving}"


def test_provision_and_drop_roundtrip_against_real_server() -> None:
    xdist_backend.skip_without_docker()
    from testcontainers.community.postgres import PostgresContainer

    with PostgresContainer(db_conftest._POSTGRES_IMAGE) as container:
        server = container.get_connection_url(driver=None)  # includes the password
        name = db_conftest._worker_db_name()
        worker_url, dbname = db_conftest._provision_worker_db(server, dbname=name)
        assert dbname == name and f"/{name}" in worker_url and name.startswith("kdive_test_")
        with psycopg.connect(worker_url) as conn:  # database exists and is reachable
            conn.execute("CREATE TABLE marker (id int)")  # leftover to detect reclaim
        # AC4: re-provisioning the SAME name reclaims (DROP … FORCE then CREATE), no error
        again_url, _ = db_conftest._provision_worker_db(server, dbname=name)
        assert again_url == worker_url  # same name reused
        with psycopg.connect(again_url) as conn:
            row = conn.execute("SELECT to_regclass('public.marker')").fetchone()
            assert row is not None and row[0] is None  # dropped and recreated clean
        db_conftest._drop_worker_db(server, name)
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(worker_url, connect_timeout=3)
