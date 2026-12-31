"""The boot handler's verdict on each boot that a test can script on the fake (#3942)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import JobKind
from kdive.jobs.handlers.runs import boot_evidence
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
from kdive.providers.ports.console import ConsoleSnapshotReadError
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.integration.conftest import open_pool
from tests.integration.ownership.resources import seed_system
from tests.mcp._seed import seed_run_on_system
from tests.support.effects import save_install
from tests.support.object_store import CreateOnlyStore
from tests.support.worker_fence import enqueue_and_claim, run_claimed

_AUTH = Authorizing(principal="user-1", agent_session="s", project="proj")
_PANIC = b"Kernel panic - not syncing: Attempted to kill init!\n"
_EXPECTED = {"kind": "console_crash", "pattern": "Kernel panic"}
_PRIVATE = "registered-value"


class _StubPolicy(FaultInjectProfilePolicy):
    def gdbstub_provisioned(self, profile: ProvisioningProfile) -> bool:
        return True


@dataclass
class _Scene:
    pool: AsyncConnectionPool
    system: UUID
    inventory: FaultInjectInventory = field(default_factory=FaultInjectInventory)
    store: CreateOnlyStore = field(default_factory=CreateOnlyStore)
    secrets: SecretRegistry = field(default_factory=SecretRegistry)

    def __post_init__(self) -> None:
        self.name = domain_name(self.system)
        self.inventory.record(self.system, self.name)
        self.runtime = build_runtime(
            invocation=ProviderInvocation.synchronous(),
            inventory=self.inventory,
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
            await run_claimed(
                boot_handler, conn, job, resolver=resolver, artifact_store=self.store.port()
            )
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
            system = await seed_system(pool)
            async with pool.connection() as conn:
                await conn.execute("UPDATE systems SET state = 'ready' WHERE id = %s", (system,))
            await body(_Scene(pool, system))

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
        assert len(scene.store.objects) == (script.console is not None), "one object per attempt"

    _drive(migrated_url, body)


def test_a_boot_that_ends_with_an_unexpected_error_keeps_its_console(migrated_url: str) -> None:
    async def body(scene: _Scene) -> None:
        with (
            patch.object(boot_evidence, "record_crash_halted_live", side_effect=RuntimeError),
            pytest.raises(RuntimeError),
        ):
            await scene.boot(BootScript(console=_PANIC, ready=False), None)

        assert list(scene.store.objects.values()) == [_PANIC]
        assert len(await scene.rows("SELECT 1 FROM artifacts")) == 1

    _drive(migrated_url, body)


@pytest.mark.parametrize(
    ("failure", "reported"),
    [
        (RuntimeError("bug"), RuntimeError),
        (
            CategorizedError("too slow", category=ErrorCategory.BOOT_TIMEOUT),
            ConsoleSnapshotReadError,
        ),
    ],
    ids=["unexpected", "categorized"],
)
def test_an_unreadable_console_does_not_hide_an_unexpected_error(
    migrated_url: str, failure: Exception, reported: type[Exception]
) -> None:
    unreadable = ConsoleSnapshotReadError(
        "no access", category=ErrorCategory.INFRASTRUCTURE_FAILURE
    )

    async def body(scene: _Scene) -> None:
        with (
            patch.object(type(scene.runtime.booter), "boot", side_effect=failure),
            patch.object(FaultInjectConsole, "snapshot", side_effect=unreadable),
            pytest.raises(reported),
        ):
            await scene.boot(BootScript(), None)

    _drive(migrated_url, body)


@pytest.mark.parametrize("lost", ["boot", "probe"])
def test_only_a_lost_answer_to_the_boot_itself_leaves_the_change_open(
    migrated_url: str, lost: str
) -> None:
    """The probe comes after the boot has returned, and it changes nothing."""

    async def body(scene: _Scene) -> None:
        recovery = scene.runtime.change_recovery
        assert recovery is not None
        scene.runtime = replace(
            scene.runtime,
            change_recovery=replace(
                recovery, reply_lost=lambda error: isinstance(error, ConnectionError)
            ),
        )
        boot, booter = scene.runtime.booter.boot, type(scene.runtime.booter)

        def cut_off(_self: object, system_id: UUID, **options: Any) -> None:
            boot(system_id, **options)
            raise ConnectionError("lost")

        fault = (
            patch.object(booter, "boot", cut_off)
            if lost == "boot"
            else patch.object(boot_evidence, "gdbstub_reachable", side_effect=ConnectionError)
        )
        with fault, pytest.raises(ConnectionError):
            await scene.boot(BootScript(console=_PANIC, ready=lost == "boot"), None)

        (change,) = await scene.rows("SELECT * FROM effects WHERE operation = 'boot'")
        assert change["returned_at"] is not None
        assert change["result"] == (None if lost == "boot" else "partial")
        assert list(scene.store.objects.values()) == [_PANIC], "the console was not kept"

    _drive(migrated_url, body)


def test_a_failed_question_about_the_kernel_ends_the_change(migrated_url: str) -> None:
    async def body(scene: _Scene) -> None:
        with (
            patch.object(FaultInjectInventory, "running_kernel", side_effect=RuntimeError),
            pytest.raises(RuntimeError),
        ):
            await scene.boot(BootScript(), None)

        (change,) = await scene.rows("SELECT * FROM effects WHERE operation = 'boot'")
        assert (change["result"], change["closed_at"] is None) == ("partial", False)
        assert await scene.rows("SELECT 1 FROM run_steps WHERE step = 'boot'") == []

    _drive(migrated_url, body)


def test_a_snapshot_holds_only_the_boots_since_its_mark(migrated_url: str) -> None:
    async def body(scene: _Scene) -> None:
        marks = []
        for log in (b"one\n", None, b"three\n"):
            marks.append(await scene.console.mark_boot_window(scene.system))
            scene.inventory.script_boot(scene.name, BootScript(console=log))
            early = await scene.console.snapshot(scene.system, marks[-1])
            assert early is None, "a snapshot before the boot found a log"
            scene.runtime.booter.boot(scene.system)
            assert await scene.console.snapshot(scene.system, marks[-1]) == log

        assert await scene.console.snapshot(scene.system, marks[0]) == b"one\nthree\n"
        assert await scene.console.snapshot(scene.system) == b"one\nthree\n"

    _drive(migrated_url, body)


def test_a_boot_saves_one_redacted_object_with_its_row(migrated_url: str) -> None:
    async def body(scene: _Scene) -> None:
        scene.secrets.register(_PRIVATE, scope=None)
        result = await scene.boot(BootScript(console=f"login {_PRIVATE}\n".encode()), None)

        (row,) = await scene.rows("SELECT * FROM artifacts")
        ((key, text),) = scene.store.objects.items()
        assert (str(row["id"]), row["object_key"]) == (result["evidence_artifact_id"], key)
        assert (row["owner_kind"], row["owner_id"]) == ("systems", scene.system)
        assert key.startswith(f"local/systems/{scene.system}/console-{row['run_id']}-")
        assert row["sensitivity"] == Sensitivity.REDACTED.value
        assert row["retention_class"] == "console"
        assert text.startswith(b"login ") and _PRIVATE.encode() not in text

    _drive(migrated_url, body)


class _HostDumpPolicy(_StubPolicy):
    def host_dump_provisioned(self, profile: ProvisioningProfile) -> bool:
        return True


@pytest.mark.parametrize("arch", ["x86_64", "ppc64le"])
def test_boot_evidence_does_not_offer_host_dump_on_ppc64le(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch, arch: str
) -> None:
    monkeypatch.setitem(globals(), "_StubPolicy", _HostDumpPolicy)

    async def body(scene: _Scene) -> None:
        async with scene.pool.connection() as conn:
            await conn.execute(
                "UPDATE systems SET provisioning_profile = "
                "jsonb_set(provisioning_profile, '{arch}', to_jsonb(%s::text))",
                (arch,),
            )
        result = await scene.boot(BootScript(console=_PANIC, ready=False), None)

        assert ("host_dump" in result["available_capture"]) == (arch == "x86_64")
        assert "gdbstub" in result["available_capture"]

    _drive(migrated_url, body)
