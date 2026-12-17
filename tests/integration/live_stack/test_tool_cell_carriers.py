"""The live tool-cell carriers select, route and skip their remote cells (#3846).

The carriers are collected test modules, which no test may import
(``tests/test_test_module_dependencies.py``), so this collects them in a subprocess and reads
their source.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_INTEGRATION = _ROOT / "tests" / "integration"
_SYSTEM = "test_system_tool_cells_live.py"
_BREAKGLASS = "test_breakglass_tool_cells_live.py"
# No live stack: tests/conftest.py probes KDIVE_STACK_BASE_URL at session start.
_ENV = {k: v for k, v in os.environ.items() if k != "KDIVE_STACK_BASE_URL"} | {"PYTEST_ADDOPTS": ""}


def _remote_ids(carrier: str) -> list[str]:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-m",
            "live_stack",
            "-p",
            "no:cacheprovider",
            str(_INTEGRATION / carrier),
        ],
        cwd=_ROOT,
        env=_ENV,
        capture_output=True,
        text=True,
        check=True,
    )
    return [line for line in result.stdout.splitlines() if "/remote-libvirt/" in line]


def _function(carrier: str, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    path = _INTEGRATION / carrier
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return next(
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    )


def _branch(body: list[ast.stmt], test: str) -> tuple[int, ast.If]:
    return next(
        (index, node)
        for index, node in enumerate(body)
        if isinstance(node, ast.If) and ast.unparse(node.test) == test
    )


def _calls(node: ast.AST) -> set[str]:
    return {ast.unparse(call.func) for call in ast.walk(node) if isinstance(call, ast.Call)}


@pytest.mark.parametrize(
    ("carrier", "tool", "total"),
    [(_SYSTEM, "faultinject.", 120), (_BREAKGLASS, "ops.recover_stranded_activation", 32)],
)
def test_a_carrier_collects_the_remote_cells_of_both_architectures(
    carrier: str, tool: str, total: int
) -> None:
    ids = [i for i in _remote_ids(carrier) if f"[tool/{tool}" in i]
    assert len(ids) == total
    assert len([i for i in ids if "/ppc64le/" in i]) == total // 2


@pytest.mark.parametrize(
    ("carrier", "test", "remote"),
    [
        (_BREAKGLASS, "test_breakglass_tool_cell", "_REMOTE"),
        (_SYSTEM, "test_system_tool_cell", "'remote-libvirt'"),
    ],
)
def test_a_remote_cell_skips_a_foreign_provider_before_it_runs(
    carrier: str, test: str, remote: str
) -> None:
    _docstring, guard, run = _function(carrier, test).body
    assert isinstance(guard, ast.If) and not guard.orelse
    assert ast.unparse(guard.test) == f"cell.provider == {remote}"
    assert [ast.unparse(node) for node in guard.body] == ["skip_foreign_provider(cell)"]
    assert ast.unparse(run) == "run_tool_cell(cell, _scenario)"


def test_the_system_carrier_routes_an_unsupported_cell_to_its_refusal() -> None:
    body = _function(_SYSTEM, "_scenario").body
    unsupported, refusal = _branch(body, "run.cell.kind == 'unsupported'")
    functional, _node = _branch(body, "run.cell.kind == 'functional'")
    assert unsupported < functional
    assert "_refused" in _calls(refusal)


def test_the_breakglass_carrier_blocks_a_remote_stranded_cell_first() -> None:
    body = _function(_BREAKGLASS, "_scenario").body
    _index, functional = _branch(body, "run.cell.kind == 'functional'")
    assert "stranded_activation.require_local" in _calls(functional.body[0])
