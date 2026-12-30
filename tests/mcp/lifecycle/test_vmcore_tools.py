"""vmcore.* / postmortem.* tool + handler tests — handlers called directly."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any, LiteralString, cast
from uuid import UUID, uuid4

import pytest
from fastmcp import Client, FastMCP
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

from kdive.artifacts.storage import HeadResult, StoredArtifact
from kdive.db.repositories import IMAGE_CATALOG
from kdive.domain.capacity.state import ExternalBootActivationState, JobState
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.catalog.images import ImageCatalogEntry, ImageState, ImageVisibility
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs import queue
from kdive.jobs.handlers.artifacts import vmcore as vmcore_plane
from kdive.jobs.handlers.console.capture_telemetry import CaptureTelemetry
from kdive.jobs.models import HandlerRegistry
from kdive.jobs.payloads import Authorizing, CaptureVmcorePayload
from kdive.mcp.auth import RequestContext
from kdive.mcp.middleware.server_fault import SERVER_FAULT_DETAIL, ServerFaultMiddleware
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.lifecycle.vmcore import handlers as vmcore_handler_tools
from kdive.mcp.tools.lifecycle.vmcore import view as vmcore_view
from kdive.providers.ports.retrieve import (
    CaptureOutput,
    CrashOutput,
    CrashPostmortem,
)
from kdive.security.authz.rbac import AuthorizationError, Role
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.capture_store import WrittenObjects, journal_existing_test_pair
from tests.mcp._seed import _PROFILE as _SEED_PROFILE
from tests.mcp._seed import seed_crashed_system, seed_run_on_system
from tests.mcp.json_data import data_str
from tests.mcp.systems_support import provider_resolver
from tests.services.external_boot.conftest import seed_activation
from tests.support.worker_fence import (
    dequeue_as_current_worker,
    run_claimed,
)

_AUTH = Authorizing(principal="u", agent_session="s", project="proj")
_TEST_CAPTURE_METHODS = frozenset({CaptureMethod.HOST_DUMP})


def _ctx(
    role: Role | None = Role.OPERATOR, *, projects: tuple[str, ...] = ("proj",)
) -> RequestContext:
    roles = {"proj": role} if role is not None else {}
    return RequestContext(principal="u", agent_session="s", projects=projects, roles=roles)


@asynccontextmanager
async def _pool(url: str) -> AsyncGenerator[AsyncConnectionPool]:
    pool = AsyncConnectionPool(url, min_size=1, max_size=4, open=False)
    await pool.open()
    try:
        yield pool
    finally:
        await pool.close()


async def _crashed_run(
    pool: AsyncConnectionPool, *, project: str = "proj", profile: dict[str, Any] | None = None
) -> tuple[str, str]:
    """Seed a crashed System with a bound Run; return ``(system_id, run_id)`` (ADR-0244)."""
    sys_id = await seed_crashed_system(pool, project=project, profile=profile)
    run_id = await seed_run_on_system(
        pool, sys_id, debuginfo_ref=None, build_id=None, project=project
    )
    return sys_id, run_id


def _ppc64le_profile() -> dict[str, Any]:
    """The seed's default provisioning profile moved to ppc64le/pseries (#1875).

    Built off `_SEED_PROFILE` rather than spelled out, so a later required profile field reaches
    this fixture too instead of leaving it the one seed that silently stops validating.
    """
    profile = deepcopy(_SEED_PROFILE)
    profile["arch"] = "ppc64le"
    profile["provider"]["local-libvirt"]["domain_xml_params"] = {"machine": "pseries"}
    return profile


async def _fetch_vmcore(
    pool: AsyncConnectionPool,
    ctx: RequestContext,
    *,
    run_id: str,
    method: str = "host_dump",
    idempotency_key: str | None = None,
):
    return await _vmcore_handlers().fetch_vmcore(
        pool,
        ctx,
        run_id=run_id,
        method=method,
        idempotency_key=idempotency_key,
    )


def _capture_output(run_id: str, method: CaptureMethod, execution_id: UUID) -> CaptureOutput:
    raw = StoredArtifact(
        f"local/runs/{run_id}/vmcore-{method.value}-{execution_id}",
        "e1",
        Sensitivity.SENSITIVE,
        "vmcore",
        version_id="test-version",
        sha256_b64="raw-digest",
    )
    red = StoredArtifact(
        f"local/runs/{run_id}/vmcore-{method.value}-{execution_id}-redacted",
        "e2",
        Sensitivity.REDACTED,
        "vmcore",
        version_id="test-version",
        sha256_b64="redacted-digest",
    )
    return CaptureOutput(raw=raw, redacted=red, vmcore_build_id="deadbeef", raw_size_bytes=512)


class _FakeRetriever:
    """Records capture calls; returns a canned CaptureOutput or raises a planted error.

    Doubles as the ``CaptureObjectStore`` ``capture_handler`` verifies through (ADR-0497), so the
    objects it claims to have written are the objects the handler finds — which is what a real
    provider plus its bucket does, and keeps the keys and etags in one place.
    """

    def __init__(self, run_id: str, *, raises: CategorizedError | None = None) -> None:
        self._run_id = run_id
        self._raises = raises
        self._objects = WrittenObjects()
        self.calls = 0
        self.methods: list[CaptureMethod] = []
        self.execution_ids: list[UUID] = []

    def head(self, key: str) -> HeadResult | None:
        return self._objects.head(key)

    def capture(
        self, system_id: UUID, run_id: UUID, method: CaptureMethod, *, execution_id: UUID
    ) -> CaptureOutput:
        self.calls += 1
        self.methods.append(method)
        self.execution_ids.append(execution_id)
        if self._raises is not None:
            raise self._raises
        return self._objects.record(
            _capture_output(self._run_id, method, execution_id), execution_id=execution_id
        )


class _NoCaptureRetriever:
    """Fails the test if .capture is ever called (idempotency probe).

    Its ``head`` answers nothing on purpose: the replay arm commits no row and so must stat no
    object (ADR-0497). A replay that reached the verify would fail here rather than silently pass.
    """

    def capture(
        self, system_id: UUID, run_id: UUID, method: CaptureMethod, *, execution_id: UUID
    ) -> CaptureOutput:
        raise AssertionError("capture must not be called when a vmcore row already exists")

    def head(self, key: str) -> HeadResult | None:
        raise AssertionError("the replay arm commits no row, so it must stat no object")


class _FakeCrash:
    """Records postmortem kwargs; returns a canned CrashOutput with a planted secret."""

    def __init__(self) -> None:
        self.kwargs: dict[str, object] = {}

    def run_crash_postmortem(
        self,
        *,
        vmcore_ref: str,
        vmcore_version_id: str,
        debuginfo_ref: str,
        debuginfo_version_id: str | None = None,
        expected_build_id: str,
        commands: list[str],
    ) -> CrashOutput:
        self.kwargs = {
            "vmcore_ref": vmcore_ref,
            "debuginfo_ref": debuginfo_ref,
            "debuginfo_version_id": debuginfo_version_id,
            "expected_build_id": expected_build_id,
            "commands": commands,
        }
        return CrashOutput(
            results={c: {"ran": True} for c in commands},
            transcript="$ log\npassword=hunter2\nok",
            truncated=False,
        )


def _vmcore_handlers(crash: CrashPostmortem | None = None) -> vmcore_handler_tools.VmcoreHandlers:
    return vmcore_handler_tools.VmcoreHandlers(
        resolver=provider_resolver(
            crash_postmortem=crash or _FakeCrash(),
            supported_capture_methods=_TEST_CAPTURE_METHODS,
        ),
        secret_registry=SecretRegistry(),
    )


class _TruncatingCrash:
    """A CrashPostmortem whose output is byte-capped (truncated=True)."""

    def run_crash_postmortem(
        self,
        *,
        vmcore_ref: str,
        vmcore_version_id: str,
        debuginfo_ref: str,
        debuginfo_version_id: str | None = None,
        expected_build_id: str,
        commands: list[str],
    ) -> CrashOutput:
        return CrashOutput(
            results={c: {"ran": True} for c in commands},
            transcript="capped output",
            truncated=True,
        )


class _RaisingCrash:
    """A CrashPostmortem that raises a planted CategorizedError."""

    def __init__(self, category: ErrorCategory) -> None:
        self._category = category

    def run_crash_postmortem(
        self,
        *,
        vmcore_ref: str,
        vmcore_version_id: str,
        debuginfo_ref: str,
        debuginfo_version_id: str | None = None,
        expected_build_id: str,
        commands: list[str],
    ) -> CrashOutput:
        raise CategorizedError("planted", category=self._category)


# --- vmcore.fetch tool ---------------------------------------------------------------------


def _real_local_handlers() -> vmcore_handler_tools.VmcoreHandlers:
    """A VmcoreHandlers bound to the REAL local-libvirt runtime (descriptor narrowing applies).

    Unlike ``_vmcore_handlers``, this does not override ``supported_capture_methods`` — it uses
    the production local composition, so the ADR-0208 narrowing to ``{KDUMP}`` is what drives the
    admission decision.
    """
    from kdive.providers.assembly.composition import ProviderComposition

    registry = SecretRegistry()
    resolver = ProviderComposition(secret_registry=registry).build_provider_resolver(
        enable_local_libvirt=True,
        enable_remote_libvirt=False,
        enable_fault_inject=False,
        enable_byo_host=False,
    )
    return vmcore_handler_tools.VmcoreHandlers(resolver=resolver, secret_registry=registry)


async def _job_count(pool: AsyncConnectionPool) -> int:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT count(*) AS n FROM jobs WHERE kind = 'capture_vmcore'")
        row = await cur.fetchone()
    assert row is not None
    return int(row["n"])


# --- kdump image-capability admission gate (ADR-0361, #958) ---------------------------------

_CATALOG_IMAGE_NAME = "fedora-kdive-ready-43"
_DT = datetime(2026, 1, 1, tzinfo=UTC)


def _catalog_profile() -> dict[str, Any]:
    """A crashkernel local-libvirt profile whose rootfs is the ``catalog`` image below."""
    return {
        "schema_version": 1,
        "arch": "x86_64",
        "vcpu": 4,
        "memory_mb": 4096,
        "disk_gb": 20,
        "boot_method": "direct-kernel",
        "kernel_source_ref": "git+https://git.kernel.org/pub/scm/linux.git#v7.0",
        "provider": {
            "local-libvirt": {
                "domain_xml_params": {"machine": "q35"},
                "rootfs": {
                    "kind": "catalog",
                    "provider": "local-libvirt",
                    "name": _CATALOG_IMAGE_NAME,
                },
                "crashkernel": "256M",
            }
        },
    }


def _catalog_entry(*, capabilities: list[str], provenance: dict[str, Any]) -> ImageCatalogEntry:
    """A registered, public local-libvirt catalog row the gate resolves the booted image from."""
    return ImageCatalogEntry.model_validate(
        {
            "id": uuid4(),
            "created_at": _DT,
            "updated_at": _DT,
            "pending_since": _DT,
            "provider": "local-libvirt",
            "name": _CATALOG_IMAGE_NAME,
            "arch": "x86_64",
            "format": "qcow2",
            "root_device": "/dev/vda",
            "object_key": f"images/local-libvirt/{_CATALOG_IMAGE_NAME}/x86_64.qcow2",
            "digest": "sha256:abc",
            "capabilities": capabilities,
            "provenance": provenance,
            "visibility": ImageVisibility.PUBLIC,
            "owner": None,
            "expires_at": None,
            "state": ImageState.REGISTERED,
        }
    )


async def _catalog_rootfs_run(
    pool: AsyncConnectionPool,
    *,
    capabilities: list[str],
    provenance: dict[str, Any],
    seed_image: bool = True,
) -> str:
    """Seed a crashed catalog-rootfs System (+ image) and a bound Run; return the run id."""
    sys_id = await seed_crashed_system(pool, profile=_catalog_profile())
    if seed_image:
        async with pool.connection() as conn:
            await IMAGE_CATALOG.insert(
                conn, _catalog_entry(capabilities=capabilities, provenance=provenance)
            )
    return await seed_run_on_system(pool, sys_id, debuginfo_ref=None, build_id=None)


def test_fetch_vmcore_kdump_refused_when_image_makedumpfile_too_old(migrated_url: str) -> None:
    # ADR-0361: a KDUMP capture on a catalog image whose shipped makedumpfile is provably too old
    # for the characterized kernel is `incapable` — refused with images.describe as the next step.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _catalog_rootfs_run(
                pool, capabilities=["kdump"], provenance={"makedumpfile_version": "1.6.7"}
            )
            handlers = _real_local_handlers()
            resp = await handlers.fetch_vmcore(pool, _ctx(), run_id=run_id, method="kdump")
            jobs = await _job_count(pool)
        assert resp.error_category == "configuration_error"
        assert resp.data["reason"] == "kdump_incapable"
        block = cast(dict[str, Any], resp.data["kdump_capability"])
        assert block["capability"] == "incapable"
        assert resp.suggested_next_actions == ["images.describe"]
        assert jobs == 0  # refused before enqueue

    asyncio.run(_run())


def test_fetch_vmcore_kdump_refused_when_image_lacks_kdump_tooling(migrated_url: str) -> None:
    # ADR-0361: no `kdump` capability tag -> `not_applicable`, a kernel-independent confident
    # negative. Refused before enqueue.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _catalog_rootfs_run(
                pool, capabilities=["agent"], provenance={"makedumpfile_version": "1.7.9"}
            )
            handlers = _real_local_handlers()
            resp = await handlers.fetch_vmcore(pool, _ctx(), run_id=run_id, method="kdump")
            jobs = await _job_count(pool)
        assert resp.error_category == "configuration_error"
        assert resp.data["reason"] == "kdump_incapable"
        block = cast(dict[str, Any], resp.data["kdump_capability"])
        assert block["capability"] == "not_applicable"
        assert jobs == 0

    asyncio.run(_run())


def test_fetch_vmcore_kdump_admitted_when_image_capable(migrated_url: str) -> None:
    # A new-enough makedumpfile + kdump tooling is `capable`: the gate passes and one job enqueues.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _catalog_rootfs_run(
                pool, capabilities=["kdump"], provenance={"makedumpfile_version": "1.7.9"}
            )
            handlers = _real_local_handlers()
            resp = await handlers.fetch_vmcore(pool, _ctx(), run_id=run_id, method="kdump")
            jobs = await _job_count(pool)
        assert resp.status == "queued"
        assert jobs == 1

    asyncio.run(_run())


def test_fetch_vmcore_kdump_admitted_when_makedumpfile_unrecorded(migrated_url: str) -> None:
    # Fail open on uncertainty: kdump tooling present but no recorded makedumpfile version is
    # `unverified`, never a confident negative — the capture is admitted.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _catalog_rootfs_run(pool, capabilities=["kdump"], provenance={})
            handlers = _real_local_handlers()
            resp = await handlers.fetch_vmcore(pool, _ctx(), run_id=run_id, method="kdump")
            jobs = await _job_count(pool)
        assert resp.status == "queued"
        assert jobs == 1

    asyncio.run(_run())


def test_fetch_vmcore_kdump_admitted_when_no_catalog_row(migrated_url: str) -> None:
    # Fail open when the catalog rootfs resolves to no visible registered row (nothing to gate on).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _catalog_rootfs_run(
                pool, capabilities=["kdump"], provenance={}, seed_image=False
            )
            handlers = _real_local_handlers()
            resp = await handlers.fetch_vmcore(pool, _ctx(), run_id=run_id, method="kdump")
            jobs = await _job_count(pool)
        assert resp.status == "queued"
        assert jobs == 1

    asyncio.run(_run())


def test_fetch_vmcore_over_a_corrupt_catalog_row_is_a_server_fault_envelope(
    migrated_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    # A corrupt catalog row is not a resolution gap: the gate surfaces the server fault instead of
    # admitting the capture, and the caller is not told its arguments were wrong (#3044).
    fastmcp_logger = logging.getLogger("fastmcp")
    fastmcp_logger.addHandler(caplog.handler)
    caplog.set_level(logging.DEBUG)

    async def _run() -> tuple[Any, int]:
        async with _pool(migrated_url) as pool:
            run_id = await _catalog_rootfs_run(pool, capabilities=["kdump"], provenance={})
            async with pool.connection() as conn:
                await conn.execute("UPDATE image_catalog SET capabilities = '{bogus}'")
            app: FastMCP = FastMCP("t")
            app.add_middleware(ServerFaultMiddleware())

            @app.tool(name="vmcore.fetch")
            async def fetch() -> ToolResponse:
                return await _real_local_handlers().fetch_vmcore(
                    pool, _ctx(), run_id=run_id, method="kdump"
                )

            async with Client(app) as client:
                result = await client.call_tool("vmcore.fetch", {}, raise_on_error=False)
            return result, await _job_count(pool)

    try:
        result, jobs = asyncio.run(_run())
    finally:
        fastmcp_logger.removeHandler(caplog.handler)
    assert not result.is_error
    envelope = result.structured_content
    assert envelope["error_category"] == ErrorCategory.INFRASTRUCTURE_FAILURE.value
    assert envelope["detail"] == SERVER_FAULT_DETAIL
    assert jobs == 0
    assert not [r for r in caplog.records if "Invalid arguments for tool" in r.getMessage()]


def test_fetch_vmcore_host_dump_ungated_when_image_incapable(migrated_url: str) -> None:
    # Method scope: host_dump is host-side (QEMU) and never in KDUMP_FAMILY, so the image-capability
    # gate never fires for it even against a confidently incapable catalog image.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _catalog_rootfs_run(
                pool, capabilities=["kdump"], provenance={"makedumpfile_version": "1.6.7"}
            )
            handlers = _real_local_handlers()
            resp = await handlers.fetch_vmcore(pool, _ctx(), run_id=run_id, method="host_dump")
            jobs = await _job_count(pool)
        assert resp.status == "queued"
        assert jobs == 1

    asyncio.run(_run())


def test_fetch_vmcore_host_dump_admitted_on_local_after_b4(migrated_url: str) -> None:
    # B4 (ADR-0211) wired local's HOST_DUMP seam and ADR-0208/0211 added it to local's advertised
    # set, so an explicit vmcore.fetch(host_dump) is now ADMITTED (no longer the A1 fail-fast
    # capability_unsupported rejection): it enqueues one capture_vmcore job dedup'd under the
    # method-encoded key. Driven through the REAL local runtime so the descriptor drives the
    # decision.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            handlers = _real_local_handlers()
            resp = await handlers.fetch_vmcore(pool, _ctx(), run_id=run_id, method="host_dump")
            assert resp.status == "queued"
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM jobs WHERE kind = 'capture_vmcore' "
                    "AND dedup_key = %s",
                    (f"{run_id}:capture_vmcore:host_dump",),
                )
                row = await cur.fetchone()
        assert row is not None and row["n"] == 1

    asyncio.run(_run())


def test_fetch_vmcore_no_method_resolves_kdump_on_crashkernel_local(migrated_url: str) -> None:
    # ADR-0209: with no method, vmcore.fetch resolves capture_method(profile) clamped to the
    # core-producing set. The seeded crashkernel local System resolves to KDUMP, which local
    # supports, so the no-method call is admitted and dedups under the resolved :kdump key.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            handlers = _real_local_handlers()
            resp = await handlers.fetch_vmcore(pool, _ctx(), run_id=run_id, method=None)
            assert resp.status == "queued"
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM jobs WHERE kind = 'capture_vmcore' "
                    "AND dedup_key = %s",
                    (f"{run_id}:capture_vmcore:kdump",),
                )
                row = await cur.fetchone()
        assert row is not None and row["n"] == 1

    asyncio.run(_run())


async def _set_fadump_profile(pool: AsyncConnectionPool, sys_id: str) -> None:
    """Rewrite the System's profile so capture_method(profile) resolves to FADUMP (ADR-0349)."""
    from psycopg.types.json import Jsonb

    profile = {
        "schema_version": 1,
        "arch": "ppc64le",
        "vcpu": 4,
        "memory_mb": 4096,
        "disk_gb": 20,
        "boot_method": "direct-kernel",
        "kernel_source_ref": "git+https://git.kernel.org/pub/scm/linux.git#v6.9",
        "provider": {
            "local-libvirt": {
                "rootfs": {"kind": "local", "path": "/var/lib/kdive/rootfs/fedora-ppc64le.qcow2"},
                "crashkernel": "512M",
                "debug": {"fadump": True},
            }
        },
    }
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE systems SET provisioning_profile = %s WHERE id = %s", (Jsonb(profile), sys_id)
        )


@pytest.mark.usefixtures("switched_off_features_on")
def test_fetch_vmcore_no_method_resolves_fadump_on_fadump_system(migrated_url: str) -> None:
    # ADR-0349: a fadump System resolves capture_method(profile) -> FADUMP, which local now
    # supports, so the no-method call is admitted and dedups under the resolved :fadump key.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            await _set_fadump_profile(pool, sys_id)
            handlers = _real_local_handlers()
            resp = await handlers.fetch_vmcore(pool, _ctx(), run_id=run_id, method=None)
            assert resp.status == "queued", resp.data
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM jobs WHERE kind = 'capture_vmcore' "
                    "AND dedup_key = %s",
                    (f"{run_id}:capture_vmcore:fadump",),
                )
                row = await cur.fetchone()
        assert row is not None and row["n"] == 1

    asyncio.run(_run())


@pytest.mark.usefixtures("switched_off_features_on")
def test_fetch_vmcore_fadump_admitted_explicit_on_local(migrated_url: str) -> None:
    # An explicit method="fadump" is admitted on local (FADUMP is in the support set, Task 5).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            await _set_fadump_profile(pool, sys_id)
            handlers = _real_local_handlers()
            resp = await handlers.fetch_vmcore(pool, _ctx(), run_id=run_id, method="fadump")
        assert resp.status == "queued", resp.data

    asyncio.run(_run())


async def _count(pool: AsyncConnectionPool, query: LiteralString) -> int:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(query)
        row = await cur.fetchone()
    assert row is not None
    return int(row["n"])


async def _protected_counts(pool: AsyncConnectionPool) -> tuple[int, int, int]:
    """Capture jobs, vmcore.fetch idempotency keys, and external-boot activations."""
    return (
        await _job_count(pool),
        await _count(
            pool, "SELECT count(*) AS n FROM idempotency_keys WHERE kind = 'vmcore.fetch'"
        ),
        await _count(pool, "SELECT count(*) AS n FROM external_boot_activations"),
    )


@pytest.mark.parametrize("idempotency_key", [None, "k-fadump-x86"])
def test_fetch_vmcore_refuses_explicit_fadump_on_x86_64(
    migrated_url: str, idempotency_key: str | None
) -> None:
    # #3153 / ADR-0757: local-libvirt's descriptor includes fadump (a provider-wide superset), but
    # an x86_64 guest cannot do fadump capture, so the explicit request is capability_unsupported
    # before any job or idempotency record exists.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _sys_id, run_id = await _crashed_run(pool)
            handlers = _real_local_handlers()
            resp = await handlers.fetch_vmcore(
                pool, _ctx(), run_id=run_id, method="fadump", idempotency_key=idempotency_key
            )
            counts = await _protected_counts(pool)
        assert resp.status == "error"
        assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value
        assert data_str(resp, "reason") == "capability_unsupported"
        assert data_str(resp, "capability") == "capture_method:fadump"
        assert resp.data["supported"] == ["host_dump", "kdump"]
        assert counts == (0, 0, 0)

    asyncio.run(_run())


@pytest.mark.usefixtures("switched_off_features_on")
@pytest.mark.parametrize("arch", ["x86_64", "ppc64le"])
def test_systems_get_advertisement_agrees_with_fadump_admission(
    migrated_url: str, arch: str
) -> None:
    # #3153 / ADR-0757: for one System and one runtime, fadump is advertised by systems.get iff
    # vmcore.fetch admits it explicitly, so the two surfaces cannot drift apart.
    from kdive.mcp.tools.lifecycle.systems.view import get_system

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            profile = _ppc64le_profile() if arch == "ppc64le" else None
            sys_id, run_id = await _crashed_run(pool, profile=profile)
            handlers = _real_local_handlers()
            got = await get_system(pool, _ctx(), sys_id, resolver=handlers.resolver)
            resp = await handlers.fetch_vmcore(pool, _ctx(), run_id=run_id, method="fadump")
        advertised = got.data["supported_capture_methods"]
        assert isinstance(advertised, list)
        assert ("fadump" in advertised) is (resp.status == "queued"), resp.data
        assert ("fadump" in advertised) is (arch == "ppc64le")

    asyncio.run(_run())


def test_fetch_vmcore_explicit_fadump_on_malformed_profile_is_typed(migrated_url: str) -> None:
    # The architecture check parses the profile; a corrupt one stays a typed configuration_error.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE systems SET provisioning_profile = %s::jsonb WHERE id = %s",
                    ('{"arch": 7}', sys_id),
                )
            resp = await _real_local_handlers().fetch_vmcore(
                pool, _ctx(), run_id=run_id, method="fadump"
            )
            jobs = await _job_count(pool)
        assert resp.status == "error"
        assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value
        assert jobs == 0

    asyncio.run(_run())


async def _set_console_only_profile(pool: AsyncConnectionPool, sys_id: str) -> None:
    """Rewrite the System's profile so capture_method(profile) resolves to non-core CONSOLE."""
    from psycopg.types.json import Jsonb

    profile = {
        "schema_version": 1,
        "arch": "x86_64",
        "vcpu": 4,
        "memory_mb": 4096,
        "disk_gb": 20,
        "boot_method": "direct-kernel",
        "kernel_source_ref": "git+https://git.kernel.org/pub/scm/linux.git#v6.9",
        "provider": {
            "local-libvirt": {
                "domain_xml_params": {"machine": "q35"},
                "rootfs": {"kind": "local", "path": "/var/lib/kdive/rootfs/fedora-40.qcow2"},
            }
        },
    }
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE systems SET provisioning_profile = %s WHERE id = %s", (Jsonb(profile), sys_id)
        )


def test_fetch_vmcore_no_method_console_only_requires_explicit_method(migrated_url: str) -> None:
    # ADR-0209: a console-only System has no implicit core capture method, so the no-method call
    # is a configuration_error (missing_required_field) — NOT capability_unsupported, since the
    # provider does support core methods; the caller simply omitted one. No job is enqueued.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            await _set_console_only_profile(pool, sys_id)
            handlers = _real_local_handlers()
            resp = await handlers.fetch_vmcore(pool, _ctx(), run_id=run_id, method=None)
            jobs = await _job_count(pool)
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert data_str(resp, "reason") == "missing_required_field"
        # The accepted set is the x86_64 System's, so fadump is not offered (#3153).
        assert resp.data["accepted_values"] == ["host_dump", "kdump"]
        assert jobs == 0

    asyncio.run(_run())


def test_fetch_vmcore_kdump_admitted_on_local(migrated_url: str) -> None:
    # The narrowing leaves the one method local CAN fetch (KDUMP) admissible.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            handlers = _real_local_handlers()
            resp = await handlers.fetch_vmcore(pool, _ctx(), run_id=run_id, method="kdump")
            jobs = await _job_count(pool)
        assert resp.status == "queued"
        assert jobs == 1

    asyncio.run(_run())


_CRASH_GATE_FULL = frozenset(
    {
        "KEXEC_CORE",
        "KEXEC",
        "CRASH_DUMP",
        "PROC_VMCORE",
        "VMCORE_INFO",
        "FW_CFG_SYSFS",
        "RELOCATABLE",
    }
)


def test_fetch_vmcore_kdump_refused_when_config_lacks_crash_symbols(migrated_url: str) -> None:
    # ADR-0318: a KDUMP vmcore on a kernel whose uploaded config provably lacks a crash symbol is
    # refused with a categorized, symbol-naming reason and enqueues no job.
    #
    # #1854 changed which symbol this scenario removes. It used to drop KEXEC_CORE, which the
    # kernel selects for itself and no config fragment can set; #1854 took that clause
    # out of the refusal set, so the same config is now armed rather than refused. RELOCATABLE is
    # a real prompt the agent can turn on, so removing it produces a refusal naming advice the
    # agent can act on - which is the whole point of the change.
    from unittest.mock import patch

    from kdive.kernel_config.parse import KernelConfig
    from tests.kernel_config.config_fixtures import all_builtin

    missing = all_builtin(_CRASH_GATE_FULL - {"RELOCATABLE"})

    async def _fake_load(conn: Any, run_id: Any, *, store_factory: Any = None) -> KernelConfig:
        return missing

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            handlers = _real_local_handlers()
            with patch("kdive.kernel_config.gate.load_effective_config", _fake_load):
                resp = await handlers.fetch_vmcore(pool, _ctx(), run_id=run_id, method="kdump")
            jobs = await _job_count(pool)
        assert resp.error_category == "configuration_error"
        assert resp.data["reason"] == "kernel_missing_crash_config"
        assert "RELOCATABLE" in cast(list[str], resp.data["missing"])
        assert jobs == 0  # refused before enqueue

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("recorded", "stored", "reason"),
    [
        pytest.param("checked", ["checked", "late"], None, id="late-config-is-not-read"),
        pytest.param("checked", ["late"], "effective_config_version_gone", id="version-gone"),
        pytest.param(None, ["checked", "late"], "kernel_missing_crash_config", id="not-recorded"),
    ],
)
def test_fetch_vmcore_kdump_reads_the_config_version_recorded_with_the_build(
    migrated_url: str, recorded: str | None, stored: list[str], reason: str | None
) -> None:
    from unittest.mock import patch

    from tests.kernel_config.config_fixtures import ConfigVersions, record_config

    symbols = {"checked": _CRASH_GATE_FULL, "late": _CRASH_GATE_FULL - {"RELOCATABLE"}}
    store = ConfigVersions({version: symbols[version] for version in stored})

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, run_id = await _crashed_run(pool)
            async with pool.connection() as conn:
                await record_config(conn, UUID(run_id), recorded)
            with patch("kdive.kernel_config.gate.load_effective_config", store.load):
                resp = await _real_local_handlers().fetch_vmcore(
                    pool, _ctx(), run_id=run_id, method="kdump"
                )
            assert await _job_count(pool) == (1 if reason is None else 0)
        assert resp.error_category == (None if reason is None else "configuration_error")
        assert resp.data.get("reason") == reason

    asyncio.run(_run())


def test_fetch_vmcore_kdump_admits_a_ppc64le_kernel_lacking_the_x86_only_symbol(
    migrated_url: str,
) -> None:
    # #1875 at the seam that has to supply the arch. FW_CFG_SYSFS is settable on no ppc64le kernel
    # (its only powerpc dependency arm, PPC_PMAC, depends on CPU_BIG_ENDIAN), so refusing a vmcore
    # over it handed the agent a symbol no rebuild produces. The clause is now scoped x86-only and
    # this handler reads the arch off the System it already loaded to authorize the call.
    #
    # Seeded as a real ppc64le System rather than by calling crash_capture_refusal directly: the
    # value under test is the WIRING - that this seam passes system_arch(system) and not some
    # default - and a helper-level call would pass just as well with the argument hard-coded.
    from unittest.mock import patch

    from kdive.kernel_config.parse import KernelConfig
    from tests.kernel_config.config_fixtures import all_builtin

    no_fw_cfg = all_builtin(_CRASH_GATE_FULL - {"FW_CFG_SYSFS"})

    async def _fake_load(conn: Any, run_id: Any, *, store_factory: Any = None) -> KernelConfig:
        return no_fw_cfg

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, ppc_run = await _crashed_run(pool, profile=_ppc64le_profile())
            _, x86_run = await _crashed_run(pool)
            handlers = _real_local_handlers()
            with patch("kdive.kernel_config.gate.load_effective_config", _fake_load):
                admitted = await handlers.fetch_vmcore(pool, _ctx(), run_id=ppc_run, method="kdump")
                refused = await handlers.fetch_vmcore(pool, _ctx(), run_id=x86_run, method="kdump")
        # the relief: the ppc64le Run is no longer refused over a symbol it cannot set
        assert admitted.error_category is None
        assert admitted.status == "queued"
        # and the other direction, on the identical config: x86_64 still refuses, still by name
        assert refused.error_category == "configuration_error"
        assert refused.data["reason"] == "kernel_missing_crash_config"
        assert refused.data["missing"] == ["FW_CFG_SYSFS"]

    asyncio.run(_run())


def test_fetch_vmcore_kdump_returns_a_typed_failure_when_the_profile_will_not_parse(
    migrated_url: str,
) -> None:
    # The path #1875 newly reaches. An explicit `method` short-circuits _resolve_capture_method
    # before it parses the provisioning profile, so reading the arch for the crash gate is the
    # first parse on that path - and it must produce the same typed configuration_error the
    # implicit-method path already produces, not an exception escaping the tool handler.
    #
    # ADR-0361's neighbouring image-capability gate three lines below fails OPEN on an unparsable
    # profile, so without this the two gates in one branch would disagree silently.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            broken = deepcopy(_SEED_PROFILE)
            del broken["boot_method"]  # a required field: model_validate rejects the document
            _, run_id = await _crashed_run(pool, profile=broken)
            handlers = _real_local_handlers()
            resp = await handlers.fetch_vmcore(pool, _ctx(), run_id=run_id, method="kdump")
            jobs = await _job_count(pool)
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert jobs == 0  # rejected before enqueue

    asyncio.run(_run())


def test_fetch_vmcore_host_dump_ungated_even_with_unsupported_config(migrated_url: str) -> None:
    # host_dump is host-side (QEMU dump-guest-memory), so it needs no guest kernel config: the gate
    # never fires for it even when the uploaded config would fail the kdump gate.
    from unittest.mock import patch

    from kdive.kernel_config.parse import KernelConfig
    from tests.kernel_config.config_fixtures import all_builtin

    empty = all_builtin(frozenset())

    async def _fake_load(conn: Any, run_id: Any, *, store_factory: Any = None) -> KernelConfig:
        return empty

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            handlers = _real_local_handlers()
            with patch("kdive.kernel_config.gate.load_effective_config", _fake_load):
                resp = await handlers.fetch_vmcore(pool, _ctx(), run_id=run_id, method="host_dump")
        assert resp.status == "queued"  # host_dump path never gates

    asyncio.run(_run())


def test_fetch_vmcore_crashed_enqueues_job(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            resp = await _fetch_vmcore(pool, _ctx(), run_id=run_id)
            assert resp.status == "queued"
            assert resp.data["run_id"] == run_id
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM jobs WHERE kind = 'capture_vmcore' "
                    "AND dedup_key = %s",
                    (f"{run_id}:capture_vmcore:host_dump",),
                )
                row = await cur.fetchone()
        assert row is not None and row["n"] == 1

    asyncio.run(_run())


def test_fetch_vmcore_keyed_retry_replays_one_job(migrated_url: str) -> None:
    """A repeated idempotency_key returns the identical envelope and enqueues one job."""

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            first = await _fetch_vmcore(pool, _ctx(), run_id=run_id, idempotency_key="k1")
            second = await _fetch_vmcore(pool, _ctx(), run_id=run_id, idempotency_key="k1")
            assert first.model_dump() == second.model_dump()
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM jobs WHERE kind = 'capture_vmcore' "
                    "AND dedup_key = %s",
                    (f"{run_id}:capture_vmcore:host_dump",),
                )
                jobs = await cur.fetchone()
                await cur.execute(
                    "SELECT count(*) AS n FROM idempotency_keys WHERE kind = 'vmcore.fetch'"
                )
                keys = await cur.fetchone()
        assert jobs is not None and jobs["n"] == 1
        assert keys is not None and keys["n"] == 1

    asyncio.run(_run())


def test_fetch_vmcore_oversized_key_is_config_error(migrated_url: str) -> None:
    """An over-long idempotency_key fails closed before any enqueue."""

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            resp = await _fetch_vmcore(pool, _ctx(), run_id=run_id, idempotency_key="x" * 201)
            assert resp.status == "error"
            assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT count(*) AS n FROM jobs WHERE kind = 'capture_vmcore'")
                row = await cur.fetchone()
        assert row is not None and row["n"] == 0

    asyncio.run(_run())


def test_fetch_vmcore_non_crashed_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE systems SET state = 'torn_down' WHERE id = %s", (sys_id,)
                )
            resp = await _fetch_vmcore(pool, _ctx(), run_id=run_id)
        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert resp.data["current_status"] == "torn_down"
        # The detail names why the state blocks capture (was null before #734).
        assert resp.detail is not None
        assert "CRASHED" in resp.detail
        assert "torn_down" in resp.detail

    asyncio.run(_run())


def test_fetch_vmcore_without_operator_raises(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            with pytest.raises(AuthorizationError):
                await _fetch_vmcore(pool, _ctx(Role.VIEWER), run_id=run_id)

    asyncio.run(_run())


def test_fetch_vmcore_malformed_uuid_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await _fetch_vmcore(pool, _ctx(), run_id="nope")
        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert resp.data["reason"] == "invalid_uuid"
        assert resp.detail is not None and "nope" in resp.detail

    asyncio.run(_run())


def test_fetch_rejects_unsupported_method(migrated_url: str) -> None:
    # The fake runtime supports only {HOST_DUMP}; an explicit kdump is capability_unsupported.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            resp = await _fetch_vmcore(pool, _ctx(), run_id=run_id, method="kdump")
            jobs = await _job_count(pool)
            assert resp.status == "error"
            assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value
            assert data_str(resp, "reason") == "capability_unsupported"
            assert data_str(resp, "capability") == "capture_method:kdump"
            assert resp.data["supported"] == ["host_dump"]
            assert jobs == 0

    asyncio.run(_run())


def test_fetch_rejects_non_core_method(migrated_url: str) -> None:
    # A non-core method (console) is rejected before the capability check — it produces no vmcore.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            resp = await _fetch_vmcore(pool, _ctx(), run_id=run_id, method="console")
            jobs = await _job_count(pool)
            assert resp.status == "error"
            assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value
            assert data_str(resp, "reason") == "method does not produce a vmcore"
            assert jobs == 0

    asyncio.run(_run())


def test_fetch_records_method_in_dedup_key(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            resp = await _fetch_vmcore(pool, _ctx(), run_id=run_id, method="host_dump")
            assert resp.status == "queued"
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT count(*) AS n FROM jobs WHERE dedup_key = %s",
                    (f"{run_id}:capture_vmcore:host_dump",),
                )
                row = await cur.fetchone()
        assert row is not None and row["n"] == 1

    asyncio.run(_run())


def test_another_spelling_of_the_run_id_gives_the_same_job(migrated_url: str) -> None:
    """The worker may only capture for the Run that its job names, which SQL compares as text."""

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _system, run_id = await _crashed_run(pool)
            for spelling in (run_id.upper(), run_id):
                resp = await _fetch_vmcore(pool, _ctx(), run_id=spelling, method="host_dump")
                assert resp.status == "queued"
            async with pool.connection() as conn:
                rows = await (await conn.execute("SELECT payload->>'run_id' FROM jobs")).fetchall()
        assert rows == [(run_id,)]

    asyncio.run(_run())


def test_fetch_vmcore_unbound_run_is_config_error(migrated_url: str) -> None:
    # A Run not bound to a System (run.system_id is None) has no capture target, so vmcore.fetch
    # fails closed with a configuration_error (run_unbound) and enqueues no job (ADR-0244).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            async with pool.connection() as conn:
                await conn.execute("UPDATE runs SET system_id = NULL WHERE id = %s", (run_id,))
            resp = await _fetch_vmcore(pool, _ctx(), run_id=run_id)
            jobs = await _job_count(pool)
        assert resp.status == "error"
        assert resp.error_category == "configuration_error"
        assert resp.data["reason"] == "run_unbound"
        assert jobs == 0

    asyncio.run(_run())


# --- capture handler -----------------------------------------------------------------------


async def _enqueue_capture(
    pool: AsyncConnectionPool, run_id: str, method: str = "host_dump"
) -> Job:
    async with pool.connection() as conn:
        job = await queue.enqueue(
            conn,
            JobKind.CAPTURE_VMCORE,
            CaptureVmcorePayload(run_id=run_id, method=CaptureMethod(method)),
            _AUTH,
            f"{run_id}:capture_vmcore:{method}",
        )
        if job.attempt:
            return job
        claimed = await dequeue_as_current_worker(conn, "consumer-capture-worker")
        assert claimed is not None and claimed.id == job.id
        return claimed


async def _artifact_count(pool: AsyncConnectionPool, run_id: str) -> int:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT count(*) AS n FROM artifacts WHERE owner_kind = 'runs' AND owner_id = %s",
            (run_id,),
        )
        row = await cur.fetchone()
    return 0 if row is None else int(row["n"])


async def _artifact_key_for(pool: AsyncConnectionPool, artifact_id: str) -> str | None:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT object_key FROM artifacts WHERE id = %s", (artifact_id,))
        row = await cur.fetchone()
    return None if row is None else str(row["object_key"])


async def _seed_core_rows(pool: AsyncConnectionPool, run_id: str, raw_key: str) -> str:
    """Seed a raw + redacted core pair directly and return the redacted row's id."""
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
            "retention_class) VALUES ('runs', %s, %s, 'e', 'sensitive', 'vmcore')",
            (run_id, raw_key),
        )
        await cur.execute(
            "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
            "retention_class) VALUES ('runs', %s, %s, 'e', 'redacted', 'vmcore') RETURNING id",
            (run_id, f"{raw_key}-redacted"),
        )
        row = await cur.fetchone()
        await journal_existing_test_pair(conn, run_id, raw_key, method=CaptureMethod.HOST_DUMP)
    assert row is not None
    return str(row["id"])


def test_capture_handler_stores_rows_and_returns_redacted_artifact_id(migrated_url: str) -> None:
    # ADR-0466: the job result is the redacted artifact's *id* — the value an agent hands to
    # artifacts.get — never the raw object key it cannot read.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            job = await _enqueue_capture(pool, run_id)
            retriever = _FakeRetriever(run_id)
            async with pool.connection() as conn:
                ref = await run_claimed(
                    vmcore_plane.capture_handler,
                    conn,
                    job,
                    resolver=provider_resolver(retriever=retriever),
                    artifact_store=retriever,
                )
            assert ref is not None
            assert await _artifact_key_for(pool, ref) == (
                f"local/runs/{run_id}/vmcore-host_dump-{retriever.execution_ids[0]}-redacted"
            )
            assert retriever.calls == 1
            assert await _artifact_count(pool, run_id) == 2
            async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT sensitivity FROM artifacts WHERE owner_kind = 'runs' "
                    "AND owner_id = %s ORDER BY sensitivity",
                    (run_id,),
                )
                rows = await cur.fetchall()
        assert [r["sensitivity"] for r in rows] == ["redacted", "sensitive"]

    asyncio.run(_run())


def test_capture_handler_plumbs_method_to_retriever(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            job = await _enqueue_capture(pool, run_id, method="host_dump")
            retriever = _FakeRetriever(run_id)
            async with pool.connection() as conn:
                await run_claimed(
                    vmcore_plane.capture_handler,
                    conn,
                    job,
                    resolver=provider_resolver(retriever=retriever),
                    artifact_store=retriever,
                )
        assert retriever.methods == [CaptureMethod.HOST_DUMP]

    asyncio.run(_run())


def test_capture_handler_idempotent_replay_returns_redacted_artifact_id(
    migrated_url: str,
) -> None:
    # ADR-0466 sub-problem 1: the replay short-circuit resolves the *redacted* artifact id, not
    # the raw key raw_vmcore_key matched on. Both rows are seeded so the redacted sibling exists.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            raw = f"local/runs/{run_id}/vmcore-host_dump"
            redacted_id = await _seed_core_rows(pool, run_id, raw)
            job = await _enqueue_capture(pool, run_id)
            async with pool.connection() as conn:
                replay = _NoCaptureRetriever()
                ref = await run_claimed(
                    vmcore_plane.capture_handler,
                    conn,
                    job,
                    resolver=provider_resolver(retriever=replay),
                    artifact_store=replay,
                )
            assert ref == redacted_id
            assert await _artifact_count(pool, run_id) == 2  # no new rows

    asyncio.run(_run())


def test_capture_handler_replay_without_redacted_row_returns_no_ref(migrated_url: str) -> None:
    # ADR-0466: a raw core whose redacted sibling was reclaimed replays with *no* result ref.
    # refs.result means "the redacted vmcore artifact id" for every capture_vmcore job or it
    # means nothing — a raw object key a viewer cannot read is never published.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            async with pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
                    "retention_class) VALUES ('runs', %s, %s, 'e', 'sensitive', 'vmcore')",
                    (run_id, f"local/runs/{run_id}/vmcore-host_dump"),
                )
                await journal_existing_test_pair(
                    conn,
                    run_id,
                    f"local/runs/{run_id}/vmcore-host_dump",
                    method=CaptureMethod.HOST_DUMP,
                )
                await conn.execute(
                    "DELETE FROM artifacts WHERE owner_id=%s AND sensitivity='redacted'", (run_id,)
                )
            job = await _enqueue_capture(pool, run_id)
            async with pool.connection() as conn:
                replay = _NoCaptureRetriever()
                ref = await run_claimed(
                    vmcore_plane.capture_handler,
                    conn,
                    job,
                    resolver=provider_resolver(retriever=replay),
                    artifact_store=replay,
                )
            assert ref is None
            assert await _artifact_count(pool, run_id) == 1

    asyncio.run(_run())


def test_capture_handler_rejects_different_method(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            async with pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
                    "retention_class) VALUES ('runs', %s, %s, 'e', 'sensitive', 'vmcore')",
                    (run_id, f"local/runs/{run_id}/vmcore-host_dump"),
                )
                await journal_existing_test_pair(
                    conn,
                    run_id,
                    f"local/runs/{run_id}/vmcore-host_dump",
                    method=CaptureMethod.HOST_DUMP,
                )
            job = await _enqueue_capture(pool, run_id, method="kdump")
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError) as exc:
                    replay = _NoCaptureRetriever()
                    await run_claimed(
                        vmcore_plane.capture_handler,
                        conn,
                        job,
                        resolver=provider_resolver(retriever=replay),
                        artifact_store=replay,
                    )
            assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR
            assert exc.value.details["existing_method"] == "host_dump"
            assert exc.value.details["requested_method"] == "kdump"
            assert await _artifact_count(pool, run_id) == 2  # no second pair written

    asyncio.run(_run())


def test_capture_handler_no_core_raises_readiness(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            job = await _enqueue_capture(pool, run_id)
            err = CategorizedError("no core", category=ErrorCategory.READINESS_FAILURE)
            retriever = _FakeRetriever(run_id, raises=err)
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError) as exc:
                    await run_claimed(
                        vmcore_plane.capture_handler,
                        conn,
                        job,
                        resolver=provider_resolver(retriever=retriever),
                        artifact_store=retriever,
                    )
            assert exc.value.category is ErrorCategory.READINESS_FAILURE
            assert await _artifact_count(pool, run_id) == 0

    asyncio.run(_run())


def test_capture_handler_missing_run_is_infra_failure(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            ghost = str(uuid4())
            job = await _enqueue_capture(pool, ghost)
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError) as exc:
                    ghost_capture = _FakeRetriever(ghost)
                    await run_claimed(
                        vmcore_plane.capture_handler,
                        conn,
                        job,
                        resolver=provider_resolver(retriever=ghost_capture),
                        artifact_store=ghost_capture,
                    )
        assert exc.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE

    asyncio.run(_run())


# --- the captured-core reference (ADR-0466) -------------------------------------------------


def test_terminal_capture_job_carries_the_redacted_artifact_id(migrated_url: str) -> None:
    # The whole point of retiring vmcore.list: once the capture job succeeds, every jobs.get /
    # jobs.wait / jobs.list read of it renders refs.result as the redacted core's artifact id and
    # steers at the two tools that consume it (ADR-0414 durability, ADR-0466 reference).
    async def _run() -> tuple[ToolResponse, str]:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            job = await _enqueue_capture(pool, run_id)
            async with pool.connection() as conn:
                capture_double = _FakeRetriever(run_id)
                ref = await run_claimed(
                    vmcore_plane.capture_handler,
                    conn,
                    job,
                    resolver=provider_resolver(retriever=capture_double),
                    artifact_store=capture_double,
                )
            assert ref is not None
            key = await _artifact_key_for(pool, ref)
        assert key is not None
        terminal = job.model_copy(update={"state": JobState.SUCCEEDED, "result_ref": ref})
        return ToolResponse.from_job(terminal), key

    envelope, key = asyncio.run(_run())
    assert key.endswith("-redacted"), "the published reference must be the redacted core"
    assert UUID(envelope.refs["result"]), "refs.result is an artifact id, not an object key"
    assert envelope.suggested_next_actions[-2:] == ["artifacts.get", "postmortem.crash"]


def test_viewer_reads_the_captured_core_through_the_job_reference(migrated_url: str) -> None:
    # Authorization boundary after the change (ADR-0466): capturing stays contributor, but a
    # VIEWER-only principal still resolves and reads the published reference — jobs.* and
    # artifacts.get are both viewer-gated, so no lookup capability moved up a role.
    async def _run() -> tuple[str, str]:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            job = await _enqueue_capture(pool, run_id)
            async with pool.connection() as conn:
                capture_double = _FakeRetriever(run_id)
                ref = await run_claimed(
                    vmcore_plane.capture_handler,
                    conn,
                    job,
                    resolver=provider_resolver(retriever=capture_double),
                    artifact_store=capture_double,
                )
            from kdive.mcp.tools.catalog.artifacts.reads import (  # noqa: PLC0415
                ArtifactsGetRequest,
                artifacts_get,
            )

            got = await artifacts_get(
                pool,
                _ctx(role=Role.VIEWER),
                request=ArtifactsGetRequest(artifact_id=str(ref)),
            )
        return got.status, got.refs["object"]

    status, object_key = asyncio.run(_run())
    assert status != "error", "a viewer must be able to read the published reference"
    assert object_key.endswith("-redacted")


def test_runs_get_surfaces_the_captured_core_for_a_viewer(migrated_url: str) -> None:
    # The Run-keyed lookup path that replaces vmcore.list (ADR-0466 §3): an agent holding only a
    # run_id — no capture job id — still reaches the core. runs.get is viewer-gated, so this is
    # also the proof that removing the viewer-gated vmcore.list moved no lookup up a role.
    async def _run() -> tuple[str | None, ToolResponse]:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            job = await _enqueue_capture(pool, run_id)
            async with pool.connection() as conn:
                capture_double = _FakeRetriever(run_id)
                ref = await run_claimed(
                    vmcore_plane.capture_handler,
                    conn,
                    job,
                    resolver=provider_resolver(retriever=capture_double),
                    artifact_store=capture_double,
                )
            from kdive.mcp.tools.lifecycle.runs.view import get_run  # noqa: PLC0415

            envelope = await get_run(
                pool,
                _ctx(role=Role.VIEWER),
                run_id,
                resolver=provider_resolver(),
                secret_registry=SecretRegistry(),
            )
        return ref, envelope

    ref, envelope = asyncio.run(_run())
    assert envelope.refs["vmcore"] == ref, "runs.get must publish the same id as the job result"


def test_runs_get_omits_the_vmcore_ref_before_a_capture(migrated_url: str) -> None:
    async def _run() -> ToolResponse:
        async with _pool(migrated_url) as pool:
            _sys_id, run_id = await _crashed_run(pool)
            from kdive.mcp.tools.lifecycle.runs.view import get_run  # noqa: PLC0415

            return await get_run(
                pool,
                _ctx(role=Role.VIEWER),
                run_id,
                resolver=provider_resolver(),
                secret_registry=SecretRegistry(),
            )

    assert "vmcore" not in asyncio.run(_run()).refs


def test_capture_still_requires_contributor(migrated_url: str) -> None:
    # The authorization boundary is unchanged by the removal (ADR-0466): reading the reference is
    # viewer, producing one stays contributor.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _sys_id, run_id = await _crashed_run(pool)
            with pytest.raises(AuthorizationError):
                await _fetch_vmcore(pool, _ctx(role=Role.VIEWER), run_id=run_id)

    asyncio.run(_run())


# --- postmortem.crash ----------------------------------------------------------------------


async def _crashed_with_built_run(pool: AsyncConnectionPool) -> str:
    sys_id = await seed_crashed_system(pool)
    run_id = await seed_run_on_system(
        pool, sys_id, debuginfo_ref="k/runs/r/vmlinux", build_id="deadbeef"
    )
    job = await _enqueue_capture(pool, run_id)
    async with pool.connection() as conn:
        capture_double = _FakeRetriever(run_id)
        await run_claimed(
            vmcore_plane.capture_handler,
            conn,
            job,
            resolver=provider_resolver(retriever=capture_double),
            artifact_store=capture_double,
        )
    return run_id


def test_postmortem_crash_bad_command_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _crashed_with_built_run(pool)
            crash = _FakeCrash()
            resp = await _vmcore_handlers(crash).postmortem_crash(
                pool, _ctx(), run_id=run_id, commands=["bt | sh"]
            )
        assert resp.status == "error" and resp.error_category == "configuration_error"
        assert crash.kwargs == {}  # the port was never called
        # The rejection reason is surfaced, not swallowed (#1361 F3): the caller learns which
        # command/metacharacter was refused instead of a bare config error.
        assert resp.detail is not None and "|" in resp.detail
        assert resp.data["reason"] == "disallowed metacharacter '|'"

    asyncio.run(_run())


def test_postmortem_crash_runs_and_redacts(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _crashed_with_built_run(pool)
            crash = _FakeCrash()
            resp = await _vmcore_handlers(crash).postmortem_crash(
                pool, _ctx(), run_id=run_id, commands=["log"]
            )
        assert resp.status != "error"
        transcript = data_str(resp, "transcript")
        assert "hunter2" not in transcript
        assert "[REDACTED]" in transcript
        assert crash.kwargs["expected_build_id"] == "deadbeef"

    asyncio.run(_run())


def test_postmortem_crash_surfaces_truncated_flag(migrated_url: str) -> None:
    # A byte-capped transcript must signal `truncated` so the caller never reads a trimmed
    # transcript as complete (the cap lives in run_crash_postmortem).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _crashed_with_built_run(pool)
            resp = await _vmcore_handlers(_TruncatingCrash()).postmortem_crash(
                pool, _ctx(), run_id=run_id, commands=["log"]
            )
        assert resp.status != "error"
        assert resp.data["truncated"] is True

    asyncio.run(_run())


def test_postmortem_crash_not_truncated_when_small(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _crashed_with_built_run(pool)
            resp = await _vmcore_handlers(_FakeCrash()).postmortem_crash(
                pool, _ctx(), run_id=run_id, commands=["log"]
            )
        assert resp.status != "error"
        assert resp.data["truncated"] is False

    asyncio.run(_run())


def test_postmortem_crash_requires_viewer_role(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _crashed_with_built_run(pool)
            with pytest.raises(AuthorizationError):
                await _vmcore_handlers().postmortem_crash(
                    pool, _ctx(role=None), run_id=run_id, commands=["log"]
                )

    asyncio.run(_run())


def test_postmortem_crash_unbuilt_run_is_not_found(migrated_url: str) -> None:
    # postmortem_crash shares resolve_run_vmcore_target with introspect.from_vmcore: a run with
    # no target artifact (null debuginfo / no build / no core) is not_found (ADR-0097). A
    # malformed command batch still stays configuration_error (a separate guard in the tool).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id = await seed_crashed_system(pool)
            run_id = await seed_run_on_system(pool, sys_id, debuginfo_ref=None, build_id=None)
            resp = await _vmcore_handlers().postmortem_crash(
                pool, _ctx(), run_id=run_id, commands=["log"]
            )
        assert resp.status == "error" and resp.error_category == "not_found"

    asyncio.run(_run())


def test_postmortem_crash_provenance_mismatch_is_config_error(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _crashed_with_built_run(pool)
            crash = _RaisingCrash(ErrorCategory.CONFIGURATION_ERROR)
            resp = await _vmcore_handlers(crash).postmortem_crash(
                pool, _ctx(), run_id=run_id, commands=["log"]
            )
        # The provider raises CategorizedError; the tool returns a typed failure, never a 500.
        assert resp.status == "error" and resp.error_category == "configuration_error"

    asyncio.run(_run())


def test_postmortem_crash_omitted_commands_runs_first_pass_batch(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _crashed_with_built_run(pool)
            crash = _FakeCrash()
            resp = await _vmcore_handlers(crash).postmortem_crash(pool, _ctx(), run_id=run_id)
        assert resp.status != "error"
        assert "hunter2" not in data_str(resp, "transcript")
        assert resp.suggested_next_actions == ["postmortem.crash", "artifacts.list"]
        assert crash.kwargs["commands"] == ["log", "bt"]  # the standard first-pass batch

    asyncio.run(_run())


def test_postmortem_crash_never_booted_reports_no_vmcore(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id = await seed_crashed_system(pool)
            run_id = await seed_run_on_system(pool, sys_id, debuginfo_ref=None, build_id=None)
            resp = await _vmcore_handlers().postmortem_crash(pool, _ctx(), run_id=run_id)
        assert resp.status == "error" and resp.error_category == "not_found"
        # A never-booted run lacks debuginfo, build, AND a captured core. Postmortem is
        # vmcore-centric, so the operative gap (no_vmcore) surfaces first, not the earliest-unmet
        # build precondition (#553, ADR-0165). The next action points at the capture entry.
        assert resp.data["reason"] == "no_vmcore"
        assert resp.suggested_next_actions == ["vmcore.fetch", "runs.get"]
        # The non-console-crash no_vmcore envelope carries no expected_boot_failure key — pinning
        # the resolver's conditional attachment (safe_error_details forwards scalars; #734).
        assert "expected_boot_failure" not in resp.data

    asyncio.run(_run())


async def _console_crash_run_no_core(pool: AsyncConnectionPool) -> str:
    """A console_crash run with debuginfo + build but no captured core (early-boot crash)."""
    sys_id = await seed_crashed_system(pool)
    return await seed_run_on_system(
        pool,
        sys_id,
        debuginfo_ref="k/runs/r/vmlinux",
        build_id="deadbeef",
        expected_boot_failure={"kind": "console_crash", "pattern": "Kernel panic"},
    )


def test_console_crash_guidance_constant_pins_meaning() -> None:
    # The narrative is one shared constant; assert its stable substrings so a reworded constant
    # that drops the early-boot/console framing fails (#734, ADR-0227).
    assert "kexec" in vmcore_view.CONSOLE_CRASH_GUIDANCE
    assert "console" in vmcore_view.CONSOLE_CRASH_GUIDANCE


def test_postmortem_crash_console_crash_redirects_to_console(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _console_crash_run_no_core(pool)
            explicit = await _vmcore_handlers().postmortem_crash(
                pool, _ctx(), run_id=run_id, commands=["log"]
            )
            defaulted = await _vmcore_handlers().postmortem_crash(pool, _ctx(), run_id=run_id)
        # A console_crash run resolves to no vmcore by design (crash precedes kexec), so the
        # tool redirects to the console with a non-suppressed configuration_error detail (#734).
        # The default batch takes the same path as an explicit command list.
        for resp in (explicit, defaulted):
            assert resp.status == "error" and resp.error_category == "configuration_error"
            assert resp.data["reason"] == "expected_console_crash"
            assert resp.data["expected_boot_failure"] == "console_crash"
            assert resp.suggested_next_actions == ["runs.get", "artifacts.list"]
            assert resp.detail == vmcore_view.CONSOLE_CRASH_GUIDANCE

    asyncio.run(_run())


def test_postmortem_crash_console_crash_requires_viewer(migrated_url: str) -> None:
    # The redirect is reachable only through the caught precondition error; a non-viewer is
    # rejected by the resolver's AuthorizationError first, so the redirect never weakens authz.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            run_id = await _console_crash_run_no_core(pool)
            with pytest.raises(AuthorizationError):
                await _vmcore_handlers().postmortem_crash(pool, _ctx(role=None), run_id=run_id)

    asyncio.run(_run())


def test_postmortem_crash_no_core_is_not_found(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id = await seed_crashed_system(pool)
            run_id = await seed_run_on_system(
                pool, sys_id, debuginfo_ref="k/runs/r/vmlinux", build_id="deadbeef"
            )
            resp = await _vmcore_handlers().postmortem_crash(
                pool, _ctx(), run_id=run_id, commands=["log"]
            )
        assert resp.status == "error" and resp.error_category == "not_found"
        # A built run with no captured core names the no_vmcore precondition + next actions (#487).
        assert resp.data["reason"] == "no_vmcore"
        assert resp.suggested_next_actions == ["vmcore.fetch", "runs.get"]

    asyncio.run(_run())


# --- surface-wide redaction guard ----------------------------------------------------------


def test_no_raw_vmcore_key_in_any_read_response(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            job = await _enqueue_capture(pool, run_id)
            capture_double = _FakeRetriever(run_id)
            async with pool.connection() as conn:
                core_id = await run_claimed(
                    vmcore_plane.capture_handler,
                    conn,
                    job,
                    resolver=provider_resolver(retriever=capture_double),
                    artifact_store=capture_double,
                )
            refs: list[str] = []
            from kdive.mcp.tools.catalog.artifacts.reads import (
                ArtifactsGetRequest,
                ArtifactsListRequest,
                artifacts_get,
                artifacts_list,
            )

            # The capture plane's own published reference (ADR-0466) joins the sweep: it is where
            # a raw key would now leak, since it replaced the retired vmcore.list envelope.
            assert core_id is not None
            refs.append(core_id)
            published = await artifacts_get(
                pool, _ctx(), request=ArtifactsGetRequest(artifact_id=core_id)
            )
            refs.extend(published.refs.values())
            listed = await artifacts_list(pool, _ctx(), ArtifactsListRequest(system_id=sys_id))
            artifact_items = listed.items
            for r in artifact_items:
                refs.extend(r.refs.values())
            for r in artifact_items:
                got = await artifacts_get(
                    pool,
                    _ctx(),
                    request=ArtifactsGetRequest(artifact_id=r.object_id),
                )
                refs.extend(got.refs.values())
        assert refs  # something was returned
        # A raw core is `.../vmcore-{method}` (no `-redacted`); it must never surface.
        assert all(not ("/vmcore-" in key and not key.endswith("-redacted")) for key in refs)

    asyncio.run(_run())


# --- capture handler telemetry integration -------------------------------------------------


def _metric_points(reader: InMemoryMetricReader, name: str) -> list[Any]:
    data = reader.get_metrics_data()
    if data is None:
        return []
    out: list[Any] = []
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                if m.name == name:
                    out.extend(m.data.data_points)
    return out


def test_capture_handler_emits_telemetry_on_success(migrated_url: str) -> None:
    """capture_handler must call telemetry.record with duration and bytes on success."""

    async def _run() -> None:
        reader = InMemoryMetricReader()
        meter = MeterProvider(metric_readers=[reader]).get_meter("test")
        telemetry = CaptureTelemetry(meter=meter)
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            job = await _enqueue_capture(pool, run_id)
            retriever = _FakeRetriever(run_id)
            async with pool.connection() as conn:
                await run_claimed(
                    vmcore_plane.capture_handler,
                    conn,
                    job,
                    resolver=provider_resolver(retriever=retriever),
                    artifact_store=retriever,
                    telemetry=telemetry,
                )
        dur_pts = _metric_points(reader, "kdive.vmcore.capture.duration")
        byte_pts = _metric_points(reader, "kdive.vmcore.capture.bytes")
        assert dur_pts, "duration not emitted on success"
        assert dur_pts[0].attributes["capture_method"] == CaptureMethod.HOST_DUMP.value
        assert dur_pts[0].attributes["outcome"] == "ok"
        assert byte_pts, "bytes not emitted on success"
        assert byte_pts[0].attributes["capture_method"] == CaptureMethod.HOST_DUMP.value
        assert byte_pts[0].sum == 512

    asyncio.run(_run())


def test_capture_handler_emits_error_telemetry_no_bytes(migrated_url: str) -> None:
    """capture_handler must emit duration with outcome='error' and no bytes on failure."""

    async def _run() -> None:
        reader = InMemoryMetricReader()
        meter = MeterProvider(metric_readers=[reader]).get_meter("test")
        telemetry = CaptureTelemetry(meter=meter)
        async with _pool(migrated_url) as pool:
            sys_id, run_id = await _crashed_run(pool)
            job = await _enqueue_capture(pool, run_id)
            err = CategorizedError("no core", category=ErrorCategory.READINESS_FAILURE)
            retriever = _FakeRetriever(run_id, raises=err)
            async with pool.connection() as conn:
                with pytest.raises(CategorizedError):
                    await run_claimed(
                        vmcore_plane.capture_handler,
                        conn,
                        job,
                        resolver=provider_resolver(retriever=retriever),
                        artifact_store=retriever,
                        telemetry=telemetry,
                    )
        dur_pts = _metric_points(reader, "kdive.vmcore.capture.duration")
        byte_pts = _metric_points(reader, "kdive.vmcore.capture.bytes")
        assert dur_pts, "duration not emitted on error"
        assert dur_pts[0].attributes["outcome"] == "error"
        assert not byte_pts, "bytes must not be emitted on error"

    asyncio.run(_run())


# --- registration --------------------------------------------------------------------------


def test_register_handlers_binds_capture_vmcore() -> None:
    registry = HandlerRegistry()
    capture_double = _FakeRetriever("x")
    vmcore_plane.register_handlers(
        registry,
        resolver=provider_resolver(retriever=capture_double),
        artifact_store=capture_double,
        secret_registry=SecretRegistry(),
        incarnation_credential=SecretStr("x"),
    )
    assert registry.get(JobKind.CAPTURE_VMCORE) is not None


def test_vmcore_fetch_is_denied_for_a_run_that_does_not_own_the_activation(
    migrated_url: str,
) -> None:
    """ADR-0583: ``capture_vmcore`` is owning-Run scoped, so a sibling Run is refused."""

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            sys_id, owning_run = await _crashed_run(pool)
            other_run = await seed_run_on_system(pool, sys_id, debuginfo_ref=None, build_id=None)
            async with pool.connection() as conn:
                await seed_activation(
                    conn,
                    state=ExternalBootActivationState.ACTIVE,
                    system_id=UUID(sys_id),
                    run_id=UUID(owning_run),
                )
            resp = await _fetch_vmcore(pool, _ctx(), run_id=other_run)
            assert resp.error_category == "conflict", resp.model_dump()
            assert resp.object_id == other_run
            assert resp.suggested_next_actions == ["runs.get", "runs.release_external_boot"]
            async with pool.connection() as conn:
                cur = await conn.execute("SELECT count(*) FROM jobs WHERE kind = 'capture_vmcore'")
                row = await cur.fetchone()
                assert row is not None and row[0] == 0

    asyncio.run(_run())


@pytest.mark.parametrize("system_state", ["crashed", "torn_down"])
def test_retired_run_rejects_old_idempotency_key(migrated_url: str, system_state: str) -> None:
    async def check() -> None:
        async with _pool(migrated_url) as pool:
            system_id, run_id = await _crashed_run(pool)
            first = await _fetch_vmcore(
                pool,
                _ctx(),
                run_id=run_id,
                method=CaptureMethod.HOST_DUMP,
                idempotency_key="retirement-replay",
            )
            assert first.status == "queued"
            async with pool.connection() as conn:
                await conn.execute("UPDATE runs SET vmcore_retired_at=now() WHERE id=%s", (run_id,))
                await conn.execute(
                    "UPDATE systems SET state=%s WHERE id=%s", (system_state, system_id)
                )
            replay = await _fetch_vmcore(
                pool,
                _ctx(),
                run_id=run_id,
                method=CaptureMethod.HOST_DUMP,
                idempotency_key="retirement-replay",
            )
            assert replay.error_category == "not_found"
            assert replay.data["reason"] == "vmcore_retired"
            assert replay.suggested_next_actions == ["runs.get"]
            with pytest.raises(AuthorizationError):
                await _fetch_vmcore(pool, _ctx(Role.VIEWER), run_id=run_id)
            denied = await _fetch_vmcore(pool, _ctx(projects=("other",)), run_id=run_id)
            assert denied.error_category == "not_found"
            assert denied.data.get("reason") != "vmcore_retired"
            assert await _job_count(pool) == 1

    asyncio.run(check())


@pytest.mark.parametrize(
    ("profile", "method"),
    [(None, "host_dump"), (_ppc64le_profile(), "host_dump"), (_ppc64le_profile(), "fadump")],
    ids=["x86_64-host_dump", "ppc64le-host_dump", "ppc64le-fadump"],
)
def test_vmcore_fetch_is_switched_off_for_ppc64le(
    migrated_url: str, profile: dict[str, Any] | None, method: str
) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            _, run_id = await _crashed_run(pool, profile=profile)
            resp = await _fetch_vmcore(pool, _ctx(), run_id=run_id, method=method)
            if profile is None:
                assert resp.status == "queued"
            else:
                assert resp.data["reason"] == "capability_unsupported"
                assert await _job_count(pool) == 0

    asyncio.run(_run())


@pytest.mark.parametrize("method", ["host_dump", "fadump"])
@pytest.mark.parametrize("arch", ["x86_64", "ppc64le"])
def test_a_queued_capture_job_is_refused_for_ppc64le(
    migrated_url: str, arch: str, method: str
) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            profile = _ppc64le_profile() if arch == "ppc64le" else None
            _, run_id = await _crashed_run(pool, profile=profile)
            job = await _enqueue_capture(pool, run_id, method=method)
            retriever = _FakeRetriever(run_id)

            async def _capture() -> None:
                async with pool.connection() as conn:
                    await run_claimed(
                        vmcore_plane.capture_handler,
                        conn,
                        job,
                        resolver=provider_resolver(retriever=retriever),
                        artifact_store=retriever,
                    )

            if arch == "x86_64":
                await _capture()
                assert retriever.calls == 1
                return
            with pytest.raises(CategorizedError) as refused:
                await _capture()
            assert refused.value.details["capability"] == method
            assert retriever.calls == 0

    asyncio.run(_run())
