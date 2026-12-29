"""Guard: the ownership test map names only tests that ordinary CI runs (#3945).

The map in ``docs/development/ownership-recovery.md`` leads from the cases of #3933 to the tests.
Whether a test proves what the map says is a question for a reviewer.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_MAP = _ROOT / "docs" / "development" / "ownership-recovery.md"
_NAMED = re.compile(r"`([\w/]+\.py::test_\w+(?:\[[^\]`]+\])?)`")


def _named() -> set[str]:
    """Return the tests of the map as paths from the root of the repository."""
    text = _MAP.read_text().split("## Which test covers which case\n")[1].split("\n## ")[0]
    names: set[str] = set(_NAMED.findall(text))
    assert len(names) == len(set(re.findall(r"`([^`]*::[^`]*)`", text))), "a name is malformed"
    return {
        f"tests/{name}" if "/" in name else f"tests/integration/ownership/{name}" for name in names
    }


def _markers() -> str:
    match = re.search(r"^_TEST_MARKERS := '(.+)'$", (_ROOT / "justfile").read_text(), re.MULTILINE)
    assert match is not None, "the justfile no longer says which tests are ordinary ones"
    return match[1]


def test_ordinary_ci_runs_every_test_of_the_ownership_map() -> None:
    named = _named()
    assert named, "the map names no test"
    collected = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
        + [
            "-m",
            f"({_markers()}) and not skip and not skipif and not xfail",
            *sorted({name.split("::")[0] for name in named}),
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert collected.returncode == 0, collected.stdout[-2000:] + collected.stderr[-2000:]
    cases = set(collected.stdout.splitlines())
    known = cases | {case.split("[")[0] for case in cases}
    assert named <= known, f"not an ordinary test: {sorted(named - known)}"
