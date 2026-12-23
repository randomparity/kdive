from __future__ import annotations

import inspect
from collections.abc import Generator, Mapping
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from types import SimpleNamespace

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


class _MappingClient:
    def __init__(self, calls: list[str], container: SimpleNamespace, fault: str = "") -> None:
        self.calls, self.container, self.fault = calls, container, fault
        self.containers = self
        calls.append("created")
        if fault == "create":
            raise RuntimeError("private constructor exception")

    def get(self, identity: str) -> SimpleNamespace:
        self.calls.append("inspect " + identity)
        if self.fault == "inspect":
            raise RuntimeError("private diagnostic exception")
        return self.container

    def close(self) -> None:
        self.calls.append("closed")
        if self.fault == "close":
            raise RuntimeError("private close exception")


class _WorkerConnection:
    def __init__(self, calls: list[str], phase: str, error: psycopg.OperationalError) -> None:
        self.calls, self.phase, self.error = calls, phase, error

    def __enter__(self) -> _WorkerConnection:
        if self.phase == "entry":
            raise self.error
        return self

    def __exit__(self, *_args: object) -> None:
        self.calls.append("connection closed")
        if self.phase == "exit":
            raise self.error

    def execute(self, *_args: object) -> None:
        if self.phase == "ddl":
            raise self.error


@pytest.mark.parametrize(
    ("bindings", "expected"),
    [
        ([{"HostPort": "15432"}], "match"),
        ([{"HostPort": "5432"}], "mismatch"),
        (None, "missing"),
        ([{"HostPort": "54_32"}], "unavailable"),
        ([{"HostPort": 5432.8}], "unavailable"),
        ([{"HostPort": True}], "unavailable"),
        ([{"HostPort": "65536"}], "unavailable"),
        ([{}], "unavailable"),
    ],
)
def test_connection_failure_preserves_safe_owned_mapping_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bindings: object, expected: str
) -> None:
    import json

    import docker

    server = (
        "postgresql://private-user:private-password@"  # pragma: allowlist secret
        "host.docker.internal:15432/private-db"
    )
    cid = "a" * 64
    (tmp_path / "kdive-pg.json").write_text(json.dumps({"url": server, "container_id": cid}))
    calls: list[str] = []

    container = SimpleNamespace(id=cid, ports={"5432/tcp": bindings})
    monkeypatch.setattr(docker, "from_env", lambda: _MappingClient(calls, container))
    original = psycopg.OperationalError("original connection failure")

    def fail(*args: object, **kwargs: object) -> None:
        raise original

    monkeypatch.setattr(db_conftest.psycopg, "connect", fail)
    with pytest.raises(psycopg.OperationalError) as caught:
        db_conftest._provision_worker_db(server, "worker", owned_root=tmp_path)
    assert caught.value is original
    note = " ".join(caught.value.__notes__)
    assert "internal readiness=passed at acquisition (historical only)" in note
    assert "external worker connection=failed" in note
    assert "selected host class=docker gateway" in note
    assert f"published port comparison={expected}" in note
    assert calls == ["created", "inspect " + cid, "closed"]
    for private in (
        server,
        "private-user",
        "private-password",
        "private-db",
        cid,
        "5432",
        "15432",
        "host.docker.internal",
    ):
        assert private not in note


@pytest.mark.parametrize(
    "condition",
    ["absent", "malformed", "wrong-server", "bad-id", "inspect", "create", "close", "identity"],
)
def test_diagnostic_failure_preserves_original_and_unknown_ownership(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, condition: str
) -> None:
    import json

    import docker

    server = "postgresql://u:p@localhost:5432/test"
    cid = "a" * 64
    state = {"url": server, "container_id": cid}
    if condition == "wrong-server":
        state["url"] = (
            "postgresql://other:secret@"  # pragma: allowlist secret
            "elsewhere:9999/test"
        )
    if condition == "bad-id":
        state["container_id"] = "private-invalid-id"
    if condition != "absent":
        payload = "private malformed payload" if condition == "malformed" else json.dumps(state)
        (tmp_path / "kdive-pg.json").write_text(payload)
    calls: list[str] = []

    container = SimpleNamespace(
        id="b" * 64 if condition == "identity" else cid,
        ports={"5432/tcp": [{"HostPort": "5432"}]},
    )
    monkeypatch.setattr(docker, "from_env", lambda: _MappingClient(calls, container, condition))
    original = psycopg.OperationalError("original failure")

    def fail(*args: object, **kwargs: object) -> None:
        raise original

    monkeypatch.setattr(db_conftest.psycopg, "connect", fail)
    with pytest.raises(psycopg.OperationalError) as caught:
        db_conftest._provision_worker_db(server, "worker", owned_root=tmp_path)
    assert caught.value is original
    note = " ".join(caught.value.__notes__)
    assert "published port comparison=unavailable" in note
    assert "private" not in note and "secret" not in note
    known = condition in {"inspect", "create", "close", "identity"}
    expected_calls: list[str] = []
    if condition == "create":
        expected_calls = ["created"]
    elif known:
        expected_calls = ["created", "inspect " + cid, "closed"]
    assert calls == expected_calls
    assert ("internal readiness=unknown" in note) == (not known)


@pytest.mark.parametrize("phase", ["connect", "entry", "ddl", "exit", "healthy"])
@pytest.mark.parametrize(
    "entry", ["first", "first-inspect", "migrated", "direct", "override", "migrated-override"]
)
def test_worker_connection_diagnostic_boundary_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    phase: str,
    entry: str,
) -> None:
    import docker

    server = "postgresql://u:p@localhost:5432/test"
    cid = "a" * 64
    monkeypatch.delenv("KDIVE_TEST_PG_URL", raising=False)
    _isolate_root(monkeypatch, tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(db_conftest, "_start_postgres", lambda _labels: (server, cid))
    monkeypatch.setattr(db_conftest, "_stop_postgres", lambda identity: calls.append(identity))
    monkeypatch.setattr(db_conftest, "_drop_worker_db", lambda *_args: calls.append("drop"))
    original = psycopg.OperationalError("original")

    def connect(*_args: object, **_kwargs: object) -> _WorkerConnection:
        if phase == "connect":
            raise original
        return _WorkerConnection(calls, phase, original)

    container = SimpleNamespace(id=cid, ports={"5432/tcp": [{"HostPort": "5432"}]})
    fault = "inspect" if entry == "first-inspect" else ""
    monkeypatch.setattr(docker, "from_env", lambda: _MappingClient(calls, container, fault))
    monkeypatch.setattr(db_conftest.psycopg, "connect", connect)
    monkeypatch.setattr(db_conftest, "_cluster_global_role_lock", lambda *_a: nullcontext())
    monkeypatch.setattr(db_conftest.migrate, "apply_migrations", lambda _c: None)
    monkeypatch.setattr(db_conftest, "_application_tables", lambda _c: [])
    if entry in {"override", "migrated-override"}:
        monkeypatch.setenv("KDIVE_TEST_PG_URL", server)

    def run() -> None:
        if entry == "direct":
            db_conftest._provision_worker_db(server, "worker")
        elif entry.startswith("migrated"):
            with db_conftest._acquire_pg_server(tmp_path_factory, require_docker=False):
                fixture = inspect.unwrap(db_conftest._migrated_db)(server, tmp_path_factory)
                next(fixture)
                fixture.close()
        else:
            fixture = inspect.unwrap(db_conftest.postgres_url)(tmp_path_factory)
            next(fixture)
            fixture.close()

    if phase == "healthy":
        run()
    else:
        with pytest.raises(psycopg.OperationalError) as caught:
            run()
        assert caught.value is original
    owned_failure = phase == "connect" and entry in {"first", "first-inspect", "migrated"}
    assert ("created" in calls) == owned_failure
    assert bool(getattr(original, "__notes__", [])) == owned_failure
    assert (cid in calls) == (entry in {"first", "first-inspect", "migrated"})
    assert ("drop" in calls) == (phase == "healthy" and entry != "direct")


def test_invalid_selected_url_has_no_raw_diagnostic_output(tmp_path: Path) -> None:
    note = db_conftest._postgres_connection_note("postgresql://[private-value", tmp_path)
    assert "internal readiness=unknown" in note
    assert "selected host class=unknown" in note
    assert "published port comparison=unavailable" in note
    assert "private-value" not in note
