"""The remote script that adds a key, run by a real shell on a directory of its own (#3941)."""

from __future__ import annotations

import contextlib
import shutil
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from kdive.jobs.handlers.connectivity.ssh_authorize import _REMOTE_SCRIPT

_KEY = "ssh-ed25519 AAAAnew agent@host"
_OTHERS = ["ssh-ed25519 AAAAbootstrap kdive", "# a comment", "ssh-rsa AAAAadmin admin@host"]
# Kill the shell without warning before command number STEP.
_CUT = """trap 'n=$((n + 1)); [ "$n" != "$STEP" ] || kill -9 $$' DEBUG\n"""


@dataclass(frozen=True)
class Guest:
    home: Path

    @property
    def file(self) -> Path:
        return self.home / ".ssh" / "authorized_keys"

    def start(
        self, key: str | None, *, shell: str = "sh", cut_at: int = 0
    ) -> subprocess.Popen[str]:
        """Start the script; without a key, its connection is lost before the whole line arrived."""
        script = _REMOTE_SCRIPT.replace("/root", str(self.home))
        if cut_at:
            script = _CUT + script
        run = subprocess.Popen(
            [shell, "-c", script],
            env={"PATH": f"{self.home}/bin:/usr/bin:/bin", "STEP": str(cut_at), "n": "0"},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert run.stdin is not None
        # A script that is cut off early can be gone before it reads the key.
        with contextlib.suppress(BrokenPipeError) if cut_at else contextlib.nullcontext():
            run.stdin.write(_KEY[:-4] if key is None else f"{key}\n")
            run.stdin.close()
        run.stdin = None
        return run

    def add(self, key: str | None = _KEY, *, shell: str = "sh", cut_at: int = 0) -> int:
        run = self.start(key, shell=shell, cut_at=cut_at)
        _out, error = run.communicate(timeout=30)
        assert _KEY not in error
        return run.returncode

    def lines(self) -> list[str]:
        return self.file.read_text().splitlines()

    def left_over(self) -> list[str]:
        known = {"authorized_keys", ".kdive-authz.lock"}
        return [path.name for path in self.file.parent.iterdir() if path.name not in known]


@pytest.fixture
def guest(tmp_path: Path) -> Guest:
    return Guest(tmp_path)


@pytest.fixture
def used(guest: Guest) -> Guest:
    """A guest that already has other keys, in a file with a mode of its own."""
    guest.file.parent.mkdir(mode=0o700)
    guest.file.write_text("\n".join([*_OTHERS, ""]))
    guest.file.chmod(0o640)
    return guest


@pytest.mark.parametrize("shell", ["sh", "bash", "dash"])
def test_a_key_is_added_once_and_the_others_stay(used: Guest, shell: str) -> None:
    if shutil.which(shell) is None:
        pytest.skip(f"{shell} is not installed")
    assert [used.add(shell=shell) for _ in range(3)] == [0, 0, 0]
    assert used.lines() == [*_OTHERS, _KEY]
    assert used.file.stat().st_mode & 0o777 == 0o640
    assert used.left_over() == []


def test_the_first_key_makes_a_private_file(guest: Guest) -> None:
    assert guest.add() == 0
    assert guest.lines() == [_KEY]
    assert guest.file.stat().st_mode & 0o777 == 0o600
    assert guest.file.parent.stat().st_mode & 0o777 == 0o700


def test_a_last_line_without_an_end_is_not_joined_to_the_key(used: Guest) -> None:
    used.file.write_text("\n".join(_OTHERS))
    assert used.add() == 0
    assert used.lines() == [*_OTHERS, _KEY]


def test_a_key_that_only_contains_the_new_one_is_another_key(used: Guest) -> None:
    used.file.write_text(f'command="true" {_KEY}\n{_KEY}-2\n')
    assert used.add() == 0
    assert used.lines() == [f'command="true" {_KEY}', f"{_KEY}-2", _KEY]


def test_a_file_that_is_a_link_stays_one(used: Guest) -> None:
    target = used.home / "keys"
    used.file.rename(target)
    used.file.symlink_to(target)
    assert used.add() == 0
    assert used.file.is_symlink()
    assert target.read_text().splitlines() == [*_OTHERS, _KEY]


def test_a_key_that_did_not_arrive_whole_is_not_added(used: Guest) -> None:
    assert used.add(None) != 0
    assert used.lines() == _OTHERS


def test_a_script_that_is_cut_off_anywhere_leaves_a_usable_file(tmp_path: Path) -> None:
    """After each command the file has every other key, and the repeat adds the key once."""
    outcomes = set()
    for step in range(1, 60):
        guest = Guest(tmp_path / str(step))
        guest.file.parent.mkdir(parents=True)
        guest.file.write_text("\n".join(_OTHERS))  # the script must also end the last line
        ended = guest.add(shell="bash", cut_at=step)
        if ended == 0:
            break
        assert ended == -signal.SIGKILL
        assert guest.lines() in ([*_OTHERS], [*_OTHERS, _KEY]), f"cut off before command {step}"
        outcomes.add(len(guest.lines()))
        assert guest.add() == 0
        assert guest.lines() == [*_OTHERS, _KEY]
        assert guest.left_over() == []
    else:
        pytest.fail("the script was never left to finish")
    assert step > 12, "the script was not cut off at each of its commands"
    assert outcomes == {len(_OTHERS), len(_OTHERS) + 1}, "no cut fell on each side of the change"


def test_scripts_at_the_same_time_lose_no_key(used: Guest) -> None:
    keys = [f"ssh-ed25519 AAAA{number} agent" for number in range(8)]
    runs = [used.start(key) for key in [*keys, *keys]]
    for run in runs:
        run.communicate(timeout=30)
        assert run.returncode == 0
    assert used.lines()[:3] == _OTHERS
    assert sorted(used.lines()[3:]) == keys


def test_a_key_that_cannot_be_read_back_is_a_failure(used: Guest) -> None:
    """The guest reports success for the replacement but keeps the old file."""
    fake = used.home / "bin" / "mv"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    assert used.add() == 1
    assert used.lines() == _OTHERS
