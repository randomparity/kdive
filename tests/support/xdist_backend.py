"""Cross-process coordination for one shared backend container per test run.

Under pytest-xdist each worker is a separate process, so a ``scope="session"``
container fixture would start one container per worker. This helper lets all of a
run's workers share a single container: the per-run temp root holds a
``fcntl.flock`` guard and a refcounted JSON state file, so the first worker starts
the container and the last to leave stops it by id. See ADR-0401.

The refcount only reaps when a run unwinds. A run killed outright — SIGKILL, OOM, a
cancelled CI or agent run — never decrements, so its container used to survive forever
(#1910). Every holder therefore also keeps a **shared** ``flock`` on a per-run
witness file for its whole reference lifetime. Every container carries the witness
path and the UUID stored in it. The kernel drops the lock however the process died, so a
later run can tell a crashed run's container (lock free) from a concurrently-running
suite's (lock held) and reap only the former. See ADR-0551.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import time
import uuid
import warnings
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import pytest

_POOL_MAX_SIZE = 10  # kdive.db.pool.create_pool default
_HEADROOM = 2
_CONNECTIONS_FLOOR = 500

# The `org.testcontainers` namespace is reserved by testcontainers' own `create_labels`,
# which raises on any label under it, so these live in a private `kdive.` namespace.
BACKEND_LABEL = "kdive.test-backend"
LIVENESS_LABEL = "kdive.test-backend-witness"
OWNER_LABEL = "kdive.test-backend-owner"
_RUNNER_WITNESS_ROOT = Path("/home/tester/backend-witnesses")
_runner_configured = False
_OWNER_ID = re.compile(r"[a-f0-9]{32}")
_SWEEP_LOCK_PATH = Path(f"/tmp/kdive-test-backend-sweep-{os.geteuid()}.lock")
_REMOVAL_WAIT_S = 5.0
_REMOVAL_POLL_S = 0.05
_REMOVAL_IN_PROGRESS = re.compile(
    r"removal of container (?P<container_id>\S+?)\s+is already in progress"
)


def xdist_worker_id() -> str:
    """The xdist worker id (``gw0`` …) or ``master`` under a non-xdist run."""
    return os.environ.get("PYTEST_XDIST_WORKER", "master")


def xdist_worker_count() -> int:
    """Number of xdist workers this run scheduled (1 when not under xdist)."""
    raw = os.environ.get("PYTEST_XDIST_WORKER_COUNT", "").strip()
    return int(raw) if raw else 1


def postgres_max_connections() -> int:
    """``max_connections`` sized for every worker's pool, with a fixed floor."""
    return max(_CONNECTIONS_FLOOR, xdist_worker_count() * _POOL_MAX_SIZE * _HEADROOM)


def worker_namespace_token() -> str:
    """A fresh globally-unique token for one worker's database/bucket name."""
    return uuid.uuid4().hex[:12]


def per_run_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The per-run temp root shared across this run's workers.

    Under xdist a worker's basetemp is ``…/pytest-N/popen-gwK``, so ``.parent`` is
    the run-shared ``…/pytest-N``. Under a non-xdist run ``getbasetemp()`` is already
    the per-run ``…/pytest-N`` and ``.parent`` would be the *persistent* per-user
    root, so use ``getbasetemp()`` itself.
    """
    base = Path(tmp_path_factory.getbasetemp())
    return base.parent if os.environ.get("PYTEST_XDIST_WORKER") else base


def with_database_name(url: str, dbname: str) -> str:
    """Return ``url`` with its path component replaced by ``/dbname``."""
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=f"/{dbname}"))


def _probe_docker() -> bool:
    """Ping the Docker daemon once. Every failure mode means "not usable"."""
    try:
        from testcontainers.core.docker_client import DockerClient

        DockerClient().client.ping()
    except Exception:  # noqa: BLE001 - any failure means "not usable"
        return False
    return True


# The session verdict: None until the first probe, then that probe's answer forever.
# Reset only by a test that fabricates a verdict, and only via `monkeypatch` so the real
# one comes back (ADR-0580).
_docker_verdict: bool | None = None


def docker_available() -> bool:
    """Whether this process's Docker daemon answered, probed once and latched (ADR-0580).

    Decides whether a container failure means "Docker is down" (skip) or a real error
    (propagate). The answer is a property of the *session*, not of the instant a given test
    happens to ask: re-pinging per test made a slow ping under suite load indistinguishable
    from an absent daemon, so one test would drop out of a green run and the skip count
    varied between runs on an unchanged tree (#2074).

    Latching cuts both ways on purpose. A daemon that answered at session start keeps
    answering as far as this process is concerned, so a later outage surfaces as a test
    failure rather than a skip; a daemon that was down stays down, so the gated tests skip
    as a set instead of some of them.
    """
    global _docker_verdict
    if _docker_verdict is None:
        _docker_verdict = _probe_docker()
    return _docker_verdict


def skip_without_docker() -> None:
    """Skip the calling test when Docker is unusable, unless ``KDIVE_REQUIRE_DOCKER=1``
    (then the test runs and is allowed to fail loudly on a broken runner).

    The env override answers before the probe and leaves the session verdict undecided, so
    setting it never commits this process to an answer it did not measure.
    """
    if os.environ.get("KDIVE_REQUIRE_DOCKER") == "1":
        return
    if not docker_available():
        pytest.skip("Docker unavailable")


def pytest_configure() -> None:
    """The Linux image explicitly loads this module as a plugin to enable its volume."""
    global _runner_configured
    info = _RUNNER_WITNESS_ROOT.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        or not os.access(_RUNNER_WITNESS_ROOT, os.W_OK | os.X_OK)
    ):
        raise ValueError(
            f"unsafe Linux runner witness directory {_RUNNER_WITNESS_ROOT}; "
            "mount a tester-owned writable directory without group or other write permission"
        )
    _runner_configured = True


def backend_witness_root(private_root: Path) -> Path:
    """Native controllers use private storage regardless of other users' directories."""
    return _RUNNER_WITNESS_ROOT if _runner_configured else private_root


@contextmanager
def _witness_directory(root: Path, *, nonblocking: bool = False) -> Generator[int]:
    """Serialize enrollment with stale probes. No Docker call runs under this lock."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        yield fd
    finally:
        os.close(fd)


def _join_witness(fd: int, path: Path) -> None:
    # The directory lock excludes a sweeper's transient exclusive lock. A conflicting
    # lock here therefore proves another worker holds this generation. Enroll before
    # releasing the directory, so no sweep can observe a gap during the handoff.
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fcntl.flock(fd, fcntl.LOCK_SH)
        return
    raise ValueError(f"abandoned backend witness at {path}; use a fresh run")


@contextmanager
def _hold_witness(
    root: Path, name: str, *, existing: str | None = None
) -> Generator[dict[str, str]]:
    """Create or join a backend's witness while the caller owns the state mutex."""
    root = root.resolve()
    identity = uuid.uuid4().hex if existing is None else Path(existing).stem
    path = root / f"{identity}.alive"
    if existing is not None and (not _OWNER_ID.fullmatch(identity) or existing != str(path)):
        raise ValueError(f"invalid {name} witness path {existing!r}; use a fresh run")
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    flags |= os.O_CREAT | os.O_EXCL | os.O_RDWR if existing is None else os.O_RDONLY
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{name} witness is not a regular file at {path}; use a fresh run")
        token = identity.encode("ascii")
        if existing is None:
            fcntl.flock(fd, fcntl.LOCK_SH)
            if os.write(fd, token) != len(token):
                raise OSError(f"short write initializing {name} witness at {path}; use a fresh run")
        else:
            if os.read(fd, len(token) + 1) != token:
                raise ValueError(f"{name} witness mismatch at {path}; use a fresh run")
            with _witness_directory(root):
                _join_witness(fd, path)
        yield {BACKEND_LABEL: name, LIVENESS_LABEL: str(path), OWNER_LABEL: identity}
    finally:
        os.close(fd)


def is_stale_backend_container(labels: Mapping[str, str]) -> bool:
    """Allow removal only for an unlocked regular file carrying this backend's identity."""
    recorded = labels.get(LIVENESS_LABEL, "")
    owner = labels.get(OWNER_LABEL, "")
    if not _OWNER_ID.fullmatch(owner) or not os.path.isabs(recorded) or "\x00" in recorded:
        return False
    path = Path(recorded)
    if path.name != f"{owner}.alive":
        return False
    try:
        with _witness_directory(path.parent, nonblocking=True) as directory:
            fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return False
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return os.read(fd, len(owner) + 1) == owner.encode("ascii")
            finally:
                os.close(fd)
    except OSError:
        return False


@contextmanager
def _sweep_locked() -> Generator[bool]:
    """Safely try to own the process-external stale-backend sweep."""
    flags = os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
    fd = os.open(_SWEEP_LOCK_PATH, flags, 0o600)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.geteuid():
            raise OSError("stale-backend sweep lock must be a regular file owned by this user")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _removal_is_already_in_progress(exc: Exception, container_id: str) -> bool:
    """Whether ``exc`` is Docker's concurrent-removal conflict for ``container_id``."""
    import docker.errors

    if not isinstance(exc, docker.errors.APIError) or exc.status_code != 409:
        return False
    match = _REMOVAL_IN_PROGRESS.search(exc.explanation or "")
    return match is not None and match.group("container_id") == container_id


def _wait_until_container_absent(
    client: Any,
    container_id: str,
    *,
    timeout_s: float | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> bool:
    """Poll one container id until absent or the monotonic deadline expires."""
    import docker.errors

    timeout_s = _REMOVAL_WAIT_S if timeout_s is None else timeout_s
    clock = time.monotonic if clock is None else clock
    sleep = time.sleep if sleep is None else sleep
    deadline = clock() + timeout_s
    while True:
        try:
            client.containers.get(container_id)
        except docker.errors.NotFound:
            return True
        except Exception:  # noqa: BLE001 - lookup failure preserves the removal warning
            return False
        now = clock()
        if now >= deadline:
            return False
        sleep(min(_REMOVAL_POLL_S, deadline - now))


def _reap_stale_candidates(client: Any, candidates: Sequence[Any]) -> list[str]:
    """Remove stale candidates while preserving per-container best-effort behavior."""
    import docker.errors

    reaped: list[str] = []
    for container in candidates:
        try:
            if not is_stale_backend_container(container.labels):
                continue
            container.remove(force=True, v=True)
        except docker.errors.NotFound:
            continue
        except Exception as exc:  # noqa: BLE001 - keep sweeping the rest
            if _removal_is_already_in_progress(exc, container.id) and _wait_until_container_absent(
                client, container.id
            ):
                continue
            warnings.warn(
                f"shared_container: could not reap stale container {container.id}: {exc}",
                stacklevel=2,
            )
            continue
        reaped.append(container.id)
    return reaped


def sweep_stale_backend_containers(client: Any | None = None) -> list[str]:
    """Remove this repo's backend containers whose owning run is gone; return their ids.

    Best-effort by construction: this runs on the way to starting a container, and a
    Docker hiccup while reaping someone else's leak must not fail the caller's run.
    """
    try:
        with _sweep_locked() as acquired:
            if not acquired:
                return []
            if client is None:
                from testcontainers.core.docker_client import DockerClient

                client = DockerClient().client
            # docker-py inspects every listed id before returning, and re-raises `NotFound`
            # when a container is removed in between unless told not to. That raise lands
            # outside `_reap_stale_candidates`' per-container handler, so a *foreign*
            # container vanishing mid-enumeration would take the whole sweep down to zero
            # ids and leave this run's own leaks behind. The flag is docker-py's documented
            # remedy for exactly this race.
            candidates = client.containers.list(
                all=True, filters={"label": BACKEND_LABEL}, ignore_removed=True
            )
            return _reap_stale_candidates(client, candidates)
    except Exception as exc:  # noqa: BLE001 - any failure means "cannot sweep now"
        warnings.warn(f"shared_container: stale-backend sweep skipped: {exc}", stacklevel=2)
        return []


@contextmanager
def shared_container_or_skip(
    root: Path,
    name: str,
    *,
    start: Callable[[Mapping[str, str]], tuple[str, str]],
    stop: Callable[[str], None],
    require_docker: bool,
) -> Generator[str]:
    """Yield the shared server URL, turning a genuine Docker-down failure into a skip.

    Drives :func:`shared_container` but scopes the skip to *acquisition*: only when
    ``__enter__`` fails **and** this session's latched Docker verdict is "down" (and not
    ``require_docker``) does this skip. A failure while Docker is up (disk full, write
    error) propagates, and any failure in the consuming ``with`` body propagates too (the
    ``yield`` is outside the skip-catch). This is the tricky usage contract of
    ``shared_container``, kept here once rather than re-implemented by each fixture.

    The verdict is the session's, not a fresh ping (ADR-0580), so an outage that begins
    after Docker has already answered reddens the run instead of quietly shrinking it.
    """
    witness_root = backend_witness_root(root)
    manager = shared_container(root, name, start=start, stop=stop, witness_root=witness_root)
    try:
        server_url = manager.__enter__()  # runs the whole flock+read+start+write body
    except Exception as exc:
        if require_docker or docker_available():
            raise
        pytest.skip(f"Docker unavailable for testcontainers: {exc}")
    try:
        yield server_url
    finally:
        manager.__exit__(None, None, None)  # refcount decrement / stop-by-id


@contextmanager
def shared_container(
    root: Path,
    name: str,
    *,
    witness_root: Path | None = None,
    start: Callable[[Mapping[str, str]], tuple[str, str]],
    stop: Callable[[str], None],
) -> Generator[str]:
    """Yield one shared container's server URL, coordinated across xdist workers.

    ``start(labels)`` returns ``(server_url, container_id)`` and must stamp ``labels``
    onto the container it creates, so a later run can reap it if this one is killed
    (ADR-0551); ``stop(container_id)`` stops it. Exactly one container is alive at a
    time: the first holder starts it, later holders reuse the URL, and the holder that
    releases last stops it.
    """
    lock_path = root / f"kdive-{name}.lock"
    state_path = root / f"kdive-{name}.json"

    witness_root = root if witness_root is None else witness_root
    with ExitStack() as lifetime:
        with _locked(lock_path):
            state = _read_state(state_path)
            if state is None:
                labels = lifetime.enter_context(_hold_witness(witness_root, name))
                server_url, cid = start(labels)
                state = {
                    "url": server_url,
                    "container_id": cid,
                    "refcount": 1,
                    "witness": labels[LIVENESS_LABEL],
                }
                try:
                    _write_state(state_path, state)
                except Exception:
                    with suppress(Exception):
                        stop(cid)
                        Path(labels[LIVENESS_LABEL]).unlink()
                    raise
            else:
                witness = state.get("witness")
                if not isinstance(witness, str):
                    raise ValueError(f"missing backend witness in {state_path}; use a fresh run")
                labels = lifetime.enter_context(_hold_witness(witness_root, name, existing=witness))
                state["refcount"] += 1
                server_url = str(state["url"])
                _write_state(state_path, state)

        try:
            yield server_url
        finally:
            # No `return` in this finally: it would swallow a body exception. Guard with
            # an `if state is not None` block instead so any in-flight exception
            # propagates.
            with _locked(lock_path):
                state = _read_state(state_path)
                if state is not None:
                    state["refcount"] -= 1
                    if state["refcount"] <= 0:
                        # Best-effort stop: teardown must never raise — a raise here would
                        # wedge the run and (via a caller's finally: manager.__exit__)
                        # could mask an in-flight body exception. Warn instead of
                        # swallowing silently; always unlink so the next run starts clean
                        # (a failed stop leaks one container; the next run's sweep reaps
                        # it, ADR-0551).
                        try:
                            stop(state["container_id"])
                            Path(labels[LIVENESS_LABEL]).unlink(missing_ok=True)
                        except Exception as exc:  # noqa: BLE001
                            warnings.warn(
                                f"shared_container: stop({state['container_id']}) failed: {exc}",
                                stacklevel=2,
                            )
                        finally:
                            state_path.unlink(missing_ok=True)
                    else:
                        _write_state(state_path, state)


@contextmanager
def _locked(lock_path: Path) -> Generator[None]:
    with open(lock_path, "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _read_state(state_path: Path) -> dict | None:
    try:
        return json.loads(state_path.read_text())
    except FileNotFoundError:
        return None  # legitimately absent → start fresh
    except json.JSONDecodeError:
        # Present but unparseable. Our own writes are atomic (os.replace), so this is
        # never a mid-write of ours — it means external tampering/truncation. Warn
        # (don't silently mask) but still treat as absent so a stray file cannot wedge
        # the whole suite; a genuine live container coexisting with a corrupt file is
        # not producible by this code under the per-run root.
        warnings.warn(
            f"shared_container: corrupt state file {state_path}, starting fresh",
            stacklevel=2,
        )
        return None


def _write_state(state_path: Path, state: dict) -> None:
    # Atomic: write to a temp file in the same dir, then os.replace (never a partial
    # read by another worker under the flock).
    tmp = state_path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, state_path)
