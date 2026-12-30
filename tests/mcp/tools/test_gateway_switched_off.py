"""``tools.invoke`` refuses a switched-off feature like the direct tool does (ADR-0883)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.server.auth.providers.jwt import JWTVerifier

from kdive.mcp import auth
from kdive.mcp.assembly.app import build_app
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.integration.conftest import open_pool
from tests.mcp._seed import seed_crashed_system, seed_run_on_system
from tests.mcp.conftest import AUDIENCE, ISSUER, make_keypair
from tests.mcp.lifecycle.runs_support import set_system_arch

_CLAIMS = {"sub": "u", "projects": ["proj"], "roles": {"proj": "operator"}}


@pytest.mark.parametrize("arch", ["x86_64", "ppc64le"])
def test_the_gateway_refuses_like_the_direct_tools(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch, arch: str
) -> None:
    monkeypatch.setattr(auth, "get_access_token", lambda: SimpleNamespace(claims=_CLAIMS))

    async def _run() -> dict[str, dict[str, Any]]:
        async with open_pool(migrated_url) as pool:
            system_id = await seed_crashed_system(pool)
            run_id = await seed_run_on_system(pool, system_id, debuginfo_ref=None, build_id=None)
            await set_system_arch(pool, system_id, arch)
            app = build_app(
                pool,
                verifier=JWTVerifier(
                    public_key=make_keypair().public_key, issuer=ISSUER, audience=AUDIENCE
                ),
                secret_registry=SecretRegistry(),
            )

            async def invoke(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
                result = await app.call_tool("tools.invoke", {"name": name, "arguments": arguments})
                assert result.structured_content is not None
                return result.structured_content

            host_dump = await invoke("vmcore.fetch", {"run_id": run_id, "method": "host_dump"})
            async with pool.connection() as conn:
                await conn.execute("UPDATE systems SET state = 'ready' WHERE id = %s", (system_id,))
            return {
                "host_dump": host_dump,
                "snapshot": await invoke("systems.snapshot", {"system_id": system_id, "name": "a"}),
                "device": await invoke(
                    "systems.plug_device", {"system_id": system_id, "kind": "nic"}
                ),
                "traffic": await invoke("control.capture_traffic", {"run_id": run_id}),
            }

    responses = asyncio.run(_run())

    assert responses.pop("traffic")["data"]["reason"] == "capability_unsupported"
    for name, response in responses.items():
        if arch == "x86_64":
            assert response["status"] in {"queued", "running"}, (name, response)
        else:
            assert response["data"]["reason"] == "capability_unsupported", (name, response)
