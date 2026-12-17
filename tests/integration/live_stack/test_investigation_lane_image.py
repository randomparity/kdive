"""The investigation tool cells' session System boots the host architecture's lane image (#3860)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from typing import cast

import pytest

from kdive.mcp.dev_harness import OidcIssuer
from scripts.coverage_campaign.evidence import Outcome
from tests.integration import test_investigation_tool_cells_live as investigation_cells
from tests.integration.live_stack import tool_cells
from tests.integration.live_stack.scenario import ScenarioStop


class _ImageChosen(Exception):  # noqa: N818 - stops the System before it touches a stack
    """Raised by the fake ``acquire_image`` once it holds the image name."""


def _session_system() -> None:
    issuer = cast(OidcIssuer, object())
    asyncio.run(investigation_cells._session_system("http://stack.invalid", issuer, "db"))


@pytest.fixture(autouse=True)
def _no_cached_systems() -> Iterator[None]:
    investigation_cells._SYSTEMS.clear()
    yield
    investigation_cells._SYSTEMS.clear()


@pytest.mark.parametrize(
    "host_arch,image_name",
    [("x86_64", "fedora-kdive-ready-44"), ("ppc64le", "fedora-kdive-ready-44-ppc64le")],
)
def test_session_system_acquires_the_lane_image_of_the_host(
    monkeypatch: pytest.MonkeyPatch, host_arch: str, image_name: str
) -> None:
    acquired: list[tuple[str, str]] = []

    @asynccontextmanager
    async def over_http(_url: str, _token: str) -> AsyncGenerator[object]:
        yield object()

    async def acquire(_op: object, name: str, arch: str) -> None:
        acquired.append((name, arch))
        raise _ImageChosen

    monkeypatch.setattr(tool_cells.platform, "machine", lambda: host_arch)
    monkeypatch.setenv("KDIVE_PROJECT", "cov-project")
    monkeypatch.setattr(investigation_cells.LiveStackClient, "over_http", over_http)
    monkeypatch.setattr(investigation_cells, "HttpCaller", lambda *_args: object())
    monkeypatch.setattr(investigation_cells, "_operator_token", lambda *_args: "token")
    monkeypatch.setattr(investigation_cells, "acquire_image", acquire)

    with pytest.raises(_ImageChosen):
        _session_system()

    assert acquired == [(image_name, host_arch)]


def test_session_system_is_blocked_on_a_host_without_a_lane_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tool_cells.platform, "machine", lambda: "aarch64")

    with pytest.raises(ScenarioStop, match="no lane image for aarch64") as stop:
        _session_system()

    assert stop.value.outcome is Outcome.BLOCKED
