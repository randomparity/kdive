"""The fake-guard check, run over real commits (#3917, #3987)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import scripts.check_fake_moves_with_contract as guard
from tests.scripts.kernel_fixture_support import git

_ROOT = Path(__file__).resolve().parents[2]
_QUEUE = "src/kdive/jobs/queue.py"
_PORT = "src/kdive/providers/ports/lifecycle.py"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "fixture")
    git(tmp_path, "config", "user.email", "fixture@example.invalid")
    _commit(tmp_path, [_QUEUE])
    git(tmp_path, "tag", "base")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _commit(repo: Path, paths: list[str], message: str = "fix: change") -> None:
    for path in paths:
        file = repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text((file.read_text() if file.exists() else "") + "line\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", message)


def _check() -> int:
    return guard.main(["check", "base"])


@pytest.mark.parametrize(
    "path",
    [
        _QUEUE,
        "src/kdive/jobs/worker.py",
        "src/kdive/jobs/capture_operations/recovery.py",
        "src/kdive/jobs/capture_operations/supervisor.py",
        "src/kdive/jobs/capture_operations/storage/publication.py",
        "src/kdive/jobs/capture_operations/storage/repository.py",
        "src/kdive/jobs/handlers/runs/install.py",
        "src/kdive/jobs/handlers/systems.py",
        "src/kdive/reconciler/repairs/jobs.py",
        "src/kdive/reconciler/repairs/debug_sessions.py",
        "src/kdive/reconciler/repairs/a_new_repair.py",
        "src/kdive/reconciler/cleanup/provider_resources/provider_domain_reaping.py",
    ],
)
def test_ownership_change_without_fake_proof_fails(
    repo: Path, capsys: pytest.CaptureFixture[str], path: str
) -> None:
    _commit(repo, [path, "tests/jobs/test_worker.py"], "fix: change ownership")

    assert _check() == 1
    assert "(job ownership) fix: change ownership" in capsys.readouterr().err


@pytest.mark.parametrize(
    "proof",
    [
        "src/kdive/providers/fault_inject/work.py",
        "tests/providers/contract/test_work_status_contract.py",
        "tests/integration/ownership/test_recovery.py",
    ],
)
def test_ownership_change_with_fake_proof_passes(repo: Path, proof: str) -> None:
    _commit(repo, [_QUEUE, proof])

    assert _check() == 0


def test_trailer_needs_a_reason(repo: Path) -> None:
    _commit(repo, [_QUEUE], "fix: change\n\nFake-impact: none -- log text only")
    assert _check() == 0

    _commit(repo, [_QUEUE], "fix: change\n\nFake-impact: none --\nRefs: #1")
    assert _check() == 1


def test_proof_in_another_commit_does_not_count(repo: Path) -> None:
    _commit(repo, [_QUEUE])
    _commit(repo, ["tests/integration/ownership/test_recovery.py"])

    assert _check() == 1


def test_moving_ownership_code_to_an_uncovered_path_fails(repo: Path) -> None:
    git(repo, "mv", _QUEUE, "src/kdive/jobs/claims.py")
    git(repo, "commit", "-qm", "refactor: move")

    assert _check() == 1


def test_ownership_tests_do_not_excuse_a_contract_change(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _commit(repo, [_PORT, "tests/integration/ownership/test_recovery.py"])

    assert _check() == 1
    assert "(provider contract)" in capsys.readouterr().err


@pytest.mark.parametrize(
    "path",
    [
        "src/kdive/jobs/payloads.py",
        "src/kdive/jobs/worker_telemetry.py",
        "src/kdive/jobs/handlers/devices.py",
        "src/kdive/reconciler/loop_telemetry.py",
        "src/kdive/reconciler/repairs/console_rotation.py",
        "src/kdive/reconciler/cleanup/uploads/uploads.py",
    ],
)
def test_unrelated_job_and_reconciler_changes_pass(repo: Path, path: str) -> None:
    _commit(repo, [path])

    assert _check() == 0


def test_no_commits_fails_only_where_commits_are_required(repo: Path) -> None:
    assert _check() == 0
    assert guard.main(["check", "base", "--require-commits"]) == 1


def test_merge_ref_checks_the_branch_commits(repo: Path) -> None:
    """HEAD in a pull request run is a merge of the branch into the base."""
    git(repo, "switch", "-qc", "branch")
    _commit(repo, [_QUEUE], "fix: change ownership")
    git(repo, "switch", "-q", "--detach", "base")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge ref", "branch")

    assert guard.main(["check", "base", "--require-commits"]) == 1


def test_shallow_merge_ref_fails(
    repo: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit(repo, ["README.md"])
    clone = tmp_path_factory.mktemp("clone") / "shallow"
    git(repo, "clone", "-q", "--depth=1", f"file://{repo}", str(clone))
    monkeypatch.chdir(clone)

    assert guard.main(["check", "HEAD"]) == 1


def test_ci_checks_pull_requests_with_full_history() -> None:
    steps = yaml.safe_load((_ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["checks"][
        "steps"
    ]
    runs = [step.get("run", "") for step in steps]
    (guarded,) = [i for i, run in enumerate(runs) if "just fake-guard" in run]
    assert steps[0]["with"]["fetch-depth"] == 0
    assert not any("--depth" in run for run in runs[:guarded]), "history was cut before the guard"
    assert steps[guarded]["if"] == "github.event_name == 'pull_request'"
    assert steps[guarded]["env"] == {"HEAD_SHA": "${{ github.event.pull_request.head.sha }}"}
    assert runs[guarded].splitlines() == [
        'test "$(git rev-parse HEAD^2)" = "$HEAD_SHA"',
        "just fake-guard HEAD^1 --require-commits",
    ]


def test_every_covered_path_exists() -> None:
    paths = guard.CONTRACT + guard.REFERENCE + guard.OWNERSHIP + guard.OWNERSHIP_TESTS
    missing = [path for path in paths + guard.NOT_OWNERSHIP if not (_ROOT / path).exists()]
    assert not missing, "a renamed path is no longer checked"
