# tests/scripts/test_live_stack_env_oidc_image.py
"""Which mock OIDC image scripts/live-stack/env.sh selects.

env.sh is the only place `KDIVE_OIDC_IMAGE` is set (ADR-0358). With it unset, the stack builds
deploy/mock-oidc, which resolves its jars from Maven Central. A GitHub-hosted runner pulls the
published mirror instead, because Maven Central rate-limits the shared runner addresses (HTTP
429) and the hosted live_vm_tcg job failed on it. Every other host keeps the local build.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from tests.host_capabilities import requires_bash

ROOT = Path(__file__).resolve().parents[2]
ENV_SH = ROOT / "scripts" / "live-stack" / "env.sh"
BASH = shutil.which("bash")

pytestmark = requires_bash(3, 2, "live-stack env.sh OIDC image selection")

PUBLISHED = "ghcr.io/randomparity/mock-oauth2-server@sha256:"


def _resolve(env: dict[str, str]) -> str:
    """Source env.sh in a clean environment and report KDIVE_OIDC_IMAGE and its set-ness."""
    assert BASH is not None
    result = subprocess.run(
        [
            BASH,
            "-c",
            'source "$1" >/dev/null 2>&1; '
            'printf "%s|%s|%s" "${KDIVE_OIDC_IMAGE+set}" "${KDIVE_OIDC_IMAGE:-}" '
            '"${kdive_published_oidc_image+leaked}"',
            "bash",
            str(ENV_SH),
        ],
        capture_output=True,
        text=True,
        check=True,
        cwd=ROOT,
        env={"PATH": "/usr/bin:/bin", **env},
    )
    return result.stdout


def test_a_github_hosted_runner_pulls_the_published_image() -> None:
    state, image, leaked = _resolve(
        {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"}
    ).split("|")
    assert state == "set"
    assert image.startswith(PUBLISHED)
    assert leaked == "", "the helper variable must not outlive the sourcing"


@pytest.mark.parametrize(
    "env",
    [
        pytest.param({}, id="developer-host"),
        pytest.param(
            {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "self-hosted"}, id="self-hosted"
        ),
        pytest.param({"RUNNER_ENVIRONMENT": "github-hosted"}, id="not-actions"),
    ],
)
def test_other_hosts_keep_the_local_build(env: dict[str, str]) -> None:
    assert _resolve(env) == "||"


def test_an_explicit_empty_image_still_wins_on_a_hosted_runner() -> None:
    state, image, _ = _resolve(
        {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "KDIVE_OIDC_IMAGE": ""}
    ).split("|")
    assert (state, image) == ("set", "")
