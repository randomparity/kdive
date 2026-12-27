"""The boot handler's verdict on each boot that a test can script on the fake (#3942)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, cast
from uuid import UUID

import pytest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.storage import ArtifactWriteRequest, StoredArtifact
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import JobKind
from kdive.jobs.handlers.runs.boot import boot_handler
from kdive.jobs.payloads import Authorizing, BootPayload
from kdive.profiles.provisioning import ProvisioningProfile
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.fault_inject.composition import build_runtime
from kdive.providers.fault_inject.console import FaultInjectConsole
from kdive.providers.fault_inject.guest import BootScript
from kdive.providers.fault_inject.inventory import FaultInjectInventory
from kdive.providers.fault_inject.lifecycle.provisioning import domain_name
from kdive.providers.fault_inject.profile_policy import FaultInjectProfilePolicy
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.store.objectstore import ObjectStore
from tests.integration.conftest import open_pool
from tests.integration.ownership.resources import seed_system
from tests.mcp._seed import seed_run_on_system
from tests.support.effects import save_install
from tests.support.worker_fence import enqueue_and_claim, run_claimed

_AUTH = Authorizing(principal="user-1", agent_session="s", project="proj")
_PANIC = b"Kernel panic - not syncing: Attempted to kill init!\n"
_EXPECTED = {"kind": "console_crash", "pattern": "Kernel panic"}
_PRIVATE = "registered-value"


class _Store:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
        assert request.key() not in self.objects, "an uploaded console was overwritten"
        self.objects[request.key()] = request.data
        return StoredArtifact(
            request.key(), "etag", request.sensitivity, request.retention_class, "1"
        )


class _StubPolicy(FaultInjectProfilePolicy):
    def gdbstub_provisioned(self, profile: ProvisioningProfile) -> bool:
        return True


@dataclass
class _Scene:
    pool: AsyncConnectionPool
    system: UUID
    inventory: FaultInjectInventory = field(default_factory=FaultInjectInventory)
    store: _Store = field(default_factory=_Store)
    secrets: SecretRegistry = field(default_factory=SecretRegistry)

    def __post_init__(self) -> None:
        self.name = domain_name(self.system)
        self.inventory.record(self.system, self.name)
        self.runtime = build_runtime(
            invocation=ProviderInvocation.synchronous(),
            inventory=self.inventory,
            store=cast(ObjectStore, self.store),
            secret_registry=self.secrets,
        )

    @property
    def console(self) -> FaultInjectConsole:
        port = self.runtime.console
        assert port is not None and isinstance(port.snapshotter, FaultInjectConsole)
        return port.snapshotter

    async def run(self, expected: dict[str, Any] | None = None) -> UUID:
        run = await seed_run_on_system(
            self.pool,
            str(self.system),
            debuginfo_ref=None,
            build_id=None,
            expected_boot_failure=expected,
        )
        return UUID(run)

    async def boot(self, script: BootScript, expected: dict[str, Any] | None) -> dict[str, Any]:
        """Run the real boot handler for a new Run; return the boot step that it saved."""
        self.inventory.script_boot(self.name, script)
        run = await self.run(expected)
        runtime = replace(self.runtime, profile_policy=_StubPolicy(), binding=None)
        resolver = ProviderResolver({ResourceKind.FAULT_INJECT: runtime})
        async with self.pool.connection() as conn:
            await save_install(conn, run)
        async with self.pool.connection() as conn:
            payload = BootPayload(run_id=str(run))
            job = await enqueue_and_claim(conn, JobKind.BOOT, payload, _AUTH, str(run))
            await run_claimed(boot_handler, conn, job, resolver=resolver)
        (step,) = await self.rows(
            "SELECT result FROM run_steps WHERE run_id = %s AND step = 'boot'", run
        )
        return step["result"]

    async def rows(self, query: Any, *params: Any) -> list[dict[str, Any]]:
        async with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(query, params)
            return await cur.fetchall()


def _drive(url: str, body: Callable[[_Scene], Awaitable[None]]) -> None:
    async def run() -> None:
        async with open_pool(url) as pool:
            await body(_Scene(pool, await seed_system(pool)))

    asyncio.run(run())


@pytest.mark.parametrize(
    ("script", "expected", "outcome"),
    [
        (BootScript(), None, "ready"),
        (BootScript(console=None), None, "ready"),
        (BootScript(), _EXPECTED, "ready"),
        (BootScript(console=_PANIC, ready=False), _EXPECTED, "expected_crash_observed"),
        (BootScript(console=b"kdive-ready\n" + _PANIC), _EXPECTED, "expected_crash_observed"),
        (BootScript(console=_PANIC, ready=False), None, "crashed_halted_live"),
    ],
    ids=["ready", "ready-without-log", "no-crash", "crash-before", "crash-after", "halted"],
)
def test_a_scripted_boot_gets_its_verdict(
    migrated_url: str, script: BootScript, expected: dict[str, Any] | None, outcome: str
) -> None:
    async def body(scene: _Scene) -> None:
        result = await scene.boot(script, expected)

        assert result["boot_outcome"] == outcome
        assert ("evidence_artifact_id" in result) == (script.console is not None)
        rows = await scene.rows("SELECT id, object_key FROM artifacts")
        assert {row["object_key"] for row in rows} == set(scene.store.objects)
        if script.console is not None:
            assert result["evidence_artifact_id"] in {str(row["id"]) for row in rows}
        if outcome == "expected_crash_observed":
            halted = not script.ready
            assert ("gdbstub" in result["available_capture"]) == halted

    _drive(migrated_url, body)


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        (BootScript(console=b"slow boot\n", ready=False), _EXPECTED),
        (BootScript(console=None, ready=False), _EXPECTED),
        (BootScript(console=_PANIC, ready=False, debugger=False), None),
    ],
    ids=["no-match", "missing-log", "halted-without-debugger"],
)
def test_a_boot_without_a_verdict_fails(
    migrated_url: str, script: BootScript, expected: dict[str, Any] | None
) -> None:
    async def body(scene: _Scene) -> None:
        with pytest.raises(CategorizedError) as failed:
            await scene.boot(script, expected)

        assert failed.value.category is ErrorCategory.READINESS_FAILURE
        assert bool(scene.store.objects) == (script.console is not None)

    _drive(migrated_url, body)


def test_a_snapshot_holds_only_the_boots_since_its_mark(migrated_url: str) -> None:
    async def body(scene: _Scene) -> None:
        async def snapshot(mark: int) -> bytes | None:
            async with scene.pool.connection() as conn:
                saved = await scene.console.snapshot(conn, scene.system, run, mark)
            return None if saved is None else saved.data

        run = await scene.run()
        marks = []
        for log in (b"one\n", None, b"three\n"):
            marks.append(await scene.console.mark_boot_window(scene.system))
            scene.inventory.script_boot(scene.name, BootScript(console=log))
            assert await snapshot(marks[-1]) is None, "a snapshot before the boot found a log"
            scene.runtime.booter.boot(scene.system)
            assert await snapshot(marks[-1]) == log

        assert await snapshot(marks[0]) == b"one\nthree\n"
        assert await snapshot(0) == b"one\nthree\n"

    _drive(migrated_url, body)


def test_each_snapshot_is_a_redacted_object_of_its_own(migrated_url: str) -> None:
    async def body(scene: _Scene) -> None:
        scene.secrets.register(_PRIVATE, scope=None)
        scene.inventory.script_boot(scene.name, BootScript(console=f"login {_PRIVATE}\n".encode()))
        scene.runtime.booter.boot(scene.system)
        run = await scene.run()
        async with scene.pool.connection() as conn:
            saved = [await scene.console.snapshot(conn, scene.system, run) for _ in range(2)]

        rows = await scene.rows(
            "SELECT id, object_key, run_id, owner_id, sensitivity FROM artifacts"
        )
        assert {(row["id"], row["object_key"]) for row in rows} == {
            (one.id, one.object_key) for one in saved if one is not None
        }
        assert len(rows) == len(scene.store.objects) == 2
        for row in rows:
            assert (row["run_id"], row["owner_id"]) == (run, scene.system)
            assert row["sensitivity"] == Sensitivity.REDACTED.value
        for data in (*scene.store.objects.values(), *(one.data for one in saved if one)):
            assert data.startswith(b"login ") and _PRIVATE.encode() not in data

    _drive(migrated_url, body)
