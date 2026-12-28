"""Server-side ``images.*`` operator/admin tools (M2.4/7, ADR-0092/0093, issue #288).

Handlers are driven directly with an injected pool + RequestContext (the repo unit
contract). Coverage maps to the issue's falsifiable acceptance:

* ``images.publish`` — the one build/publish tool (ADR-0461) — authorizes as
  ``platform_operator`` (NOT ``platform_admin`` — the role order is not a total hierarchy)
  and audits to ``platform_audit_log``; a non-operator (including a bare ``platform_admin``)
  is denied and audited before any pool mutation;
* ``images.delete`` is project-scoped (an ``operator`` on the image's owning project);
  a member-over-reach caller is denied and audited; a non-member is denied without writing
  an audit row under an ungranted project, and the catalog row survives;
* ``images.prune_expired``/``images.extend`` route the ``platform_admin`` break-glass
  path (NOT the per-allocation gate); a ``platform_operator`` is denied and audited;
* every authorized mutating call writes one ``platform_audit_log`` row before/independent
  of the catalog mutation.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import threading
from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import psycopg
import pytest
from fastmcp import FastMCP
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.storage import ArtifactWriteRequest, StoredArtifact
from kdive.config.core_settings import IMAGE_PRIVATE_LIFETIME_MAX
from kdive.domain.capacity.state import SystemState
from kdive.domain.catalog.images import ImageCatalogEntry, ImageState, ImageVisibility
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.jobs.payloads import ImageBuildPayload
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools.ops.images import _common as image_common
from kdive.mcp.tools.ops.images import build_publish as image_build_publish
from kdive.mcp.tools.ops.images import delete as image_delete
from kdive.mcp.tools.ops.images import registrar as images_registrar
from kdive.mcp.tools.ops.images import retention as image_retention
from kdive.mcp.tools.ops.images import upload as image_upload
from kdive.mcp.tools.ops.images._common import (
    DELETE_TOOL,
    EXTEND_TOOL,
    PRUNE_TOOL,
    UPLOAD_TOOL,
)
from kdive.mcp.tools.ops.images.build_publish import PUBLISH_TOOL
from kdive.reconciler.cleanup.images import ImageMtime
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import PlatformRole, Role
from kdive.services.images.upload import (
    PrivateUploadRequest,
    RegisteredPrivateNameConflict,
    UploadObjectStore,
)
from tests.reconciler.conftest import connect, seed_system

_TARGET_PROJECT = "tenant-x"
_DELETE_MODULE = importlib.import_module("kdive.mcp.tools.ops.images.delete")
_UPLOAD_MODULE = importlib.import_module("kdive.mcp.tools.ops.images.upload")


class _FakeImageStore:
    """A narrow expired-private sweep store stand-in (deletes are recorded, never real)."""

    def __init__(self) -> None:
        self.deleted: list[str] = []

    def list_image_objects(self) -> list[ImageMtime]:
        return []

    def head_present(self, key: str) -> bool:
        return key not in self.deleted

    def head(self, key: str) -> None:
        return None

    def delete_retired_key_batch(self, key: str, limit: int) -> bool:
        assert limit == 20
        self.deleted.append(key)
        return True

    def delete_version(self, key: str, version_id: str) -> None:
        self.deleted.append(key)

    def put_artifact(
        self, request: ArtifactWriteRequest
    ) -> StoredArtifact:  # pragma: no cover - sweeps never upload
        return StoredArtifact(
            key=request.key(),
            etag="etag",
            sensitivity=request.sensitivity,
            retention_class=request.retention_class,
            version_id="test-version",
        )


class _UnusedUploadStore:
    """A no-op UploadObjectStore stand-in for paths that reject before any store call.

    Every method raises: the tests using it exercise a guard that returns before any store
    call, so a touch is a test bug. A ``cast`` at the call site satisfies the protocol type.
    """

    def put_artifact(self, request: object) -> object:
        raise AssertionError("store must not be touched")

    def head(self, key: str) -> object:
        raise AssertionError("store must not be touched")

    def get_artifact(self, key: str, etag: str | None) -> object:
        raise AssertionError("store must not be touched")


def _admin_ctx(*, principal: str = "ops-admin") -> RequestContext:
    return RequestContext(
        principal=principal,
        agent_session="sess-admin",
        projects=(),
        roles={},
        platform_roles=frozenset({PlatformRole.PLATFORM_ADMIN}),
    )


def _operator_ctx(*, principal: str = "ops-operator") -> RequestContext:
    return RequestContext(
        principal=principal,
        agent_session="sess-op",
        projects=(),
        roles={},
        platform_roles=frozenset({PlatformRole.PLATFORM_OPERATOR}),
    )


def _member_ctx(
    *, project: str = _TARGET_PROJECT, role: Role | None = Role.OPERATOR, principal: str = "dev-1"
) -> RequestContext:
    return RequestContext(
        principal=principal,
        agent_session="sess-dev",
        projects=(project,),
        roles={} if role is None else {project: role},
        platform_roles=frozenset(),
    )


@asynccontextmanager
async def _pool(url: str) -> AsyncGenerator[AsyncConnectionPool]:
    pool = AsyncConnectionPool(url, min_size=1, max_size=4, open=False)
    await pool.open()
    try:
        yield pool
    finally:
        await pool.close()


async def _insert_private_image(
    pool: AsyncConnectionPool,
    *,
    owner: str = _TARGET_PROJECT,
    name: str = "custom",
    expires_in: timedelta = timedelta(hours=1),
) -> UUID:
    object_key = f"images/local-libvirt__{owner}/{name}/x86_64.qcow2"
    async with pool.connection() as conn:
        cur = await conn.execute(
            "INSERT INTO image_catalog "
            "(provider, name, arch, format, root_device, object_key, digest, visibility, owner, "
            " expires_at, state, pending_since) "
            "VALUES ('local-libvirt', %(name)s, 'x86_64', 'qcow2', '/dev/vda', %(key)s, "
            " 'sha256:abc', 'private', %(owner)s, now() + make_interval(secs => %(secs)s), "
            " 'registered', now()) RETURNING id",
            {
                "name": name,
                "key": object_key,
                "owner": owner,
                "secs": expires_in.total_seconds(),
            },
        )
        row = await cur.fetchone()
    assert row is not None
    return row[0]


async def _insert_public_image(pool: AsyncConnectionPool, *, name: str = "fedora") -> UUID:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "INSERT INTO image_catalog "
            "(provider, name, arch, format, root_device, object_key, digest, visibility, "
            " owner, expires_at, state, pending_since) "
            "VALUES ('local-libvirt', %(name)s, 'x86_64', 'qcow2', '/dev/vda', %(key)s, "
            " 'sha256:public', 'public', NULL, NULL, 'registered', now()) RETURNING id",
            {"name": name, "key": f"images/local-libvirt/{name}/x86_64.qcow2"},
        )
        row = await cur.fetchone()
    assert row is not None
    return row[0]


async def _platform_audit_rows(url: str) -> list[tuple[object, ...]]:
    conn = await psycopg.AsyncConnection.connect(url, autocommit=True)
    async with conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT principal, platform_role, tool, scope FROM platform_audit_log ORDER BY id"
        )
        return list(await cur.fetchall())


async def _audit_log_rows(url: str) -> list[tuple[object, ...]]:
    conn = await psycopg.AsyncConnection.connect(url, autocommit=True)
    async with conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT principal, project, tool, transition FROM audit_log ORDER BY ts, id"
        )
        return list(await cur.fetchall())


async def _image_exists(url: str, image_id: UUID) -> bool:
    conn = await psycopg.AsyncConnection.connect(url, autocommit=True)
    async with conn, conn.cursor() as cur:
        await cur.execute("SELECT 1 FROM image_catalog WHERE id = %s", (image_id,))
        return await cur.fetchone() is not None


async def _image_expires_at(url: str, image_id: UUID) -> datetime:
    conn = await psycopg.AsyncConnection.connect(url, autocommit=True)
    async with conn, conn.cursor() as cur:
        await cur.execute("SELECT expires_at FROM image_catalog WHERE id = %s", (image_id,))
        row = await cur.fetchone()
    assert row is not None
    value = row[0]
    assert isinstance(value, datetime)
    return value


async def _job_rows(url: str) -> list[tuple[object, ...]]:
    conn = await psycopg.AsyncConnection.connect(url, autocommit=True)
    async with conn, conn.cursor() as cur:
        await cur.execute("SELECT kind, dedup_key FROM jobs ORDER BY id")
        return list(await cur.fetchall())


def _destructive_hint(tool: object) -> bool | None:
    annotations = getattr(tool, "annotations", None)
    value = getattr(annotations, "destructiveHint", None)
    return value if isinstance(value, bool) else None


async def _call_registered_tool(tool: object, *args: object) -> ToolResponse:
    fn = cast(Any, tool).fn
    result = await fn(*args)
    assert isinstance(result, ToolResponse)
    return result


def _publish(pool: AsyncConnectionPool, ctx: RequestContext, provider: str = "local-libvirt"):
    return image_build_publish.publish(
        pool,
        ctx,
        payload=ImageBuildPayload(
            provider=provider,
            name="fedora-kdive-ready-44",
        ),
    )


async def _catalog_rows(url: str) -> list[tuple[object, ...]]:
    conn = await psycopg.AsyncConnection.connect(url, autocommit=True)
    async with conn, conn.cursor() as cur:
        await cur.execute("SELECT provider, name, state FROM image_catalog ORDER BY id")
        return list(await cur.fetchall())


# --- registrar boundary --------------------------------------------------------------------


def test_images_registrar_exposes_annotations_and_invokes_wrappers(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            ctx = {"value": _operator_ctx()}
            monkeypatch.setattr(images_registrar, "current_context", lambda: ctx["value"])
            app = FastMCP("images-registrar-test")
            images_registrar.register(
                app,
                pool,
                image_store=_FakeImageStore(),
                upload_store=cast(UploadObjectStore, _UnusedUploadStore()),
            )
            tools = {tool.name: tool for tool in await app.list_tools()}

            assert set(tools) == {
                PUBLISH_TOOL,
                UPLOAD_TOOL,
                DELETE_TOOL,
                PRUNE_TOOL,
                EXTEND_TOOL,
            }
            assert _destructive_hint(tools[PUBLISH_TOOL]) is False
            assert _destructive_hint(tools[PRUNE_TOOL]) is True

            build_resp = await _call_registered_tool(
                tools[PUBLISH_TOOL], "local-libvirt", "fedora-kdive-ready-44"
            )
            ctx["value"] = _admin_ctx()
            prune_resp = await _call_registered_tool(tools[PRUNE_TOOL], "registrar boundary")

        assert build_resp.status not in {"error", "failed"}
        assert prune_resp.status == "pruned"
        assert [kind for kind, _ in await _job_rows(migrated_url)] == ["image_build"]

    asyncio.run(_run())


# --- publish: platform_operator gate --------------------------------------------------------


def test_publish_operator_enqueues_image_build_and_audits(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await _publish(pool, _operator_ctx())
        assert resp.status not in {"error", "failed"}
        jobs = await _job_rows(migrated_url)
        assert [kind for kind, _ in jobs] == ["image_build"]
        audit = await _platform_audit_rows(migrated_url)
        assert audit == [
            (
                "ops-operator",
                "platform_operator",
                "images.publish",
                "local-libvirt:fedora-kdive-ready-44",
            )
        ]

    asyncio.run(_run())


def test_publish_admin_without_operator_is_denied_and_audited(migrated_url: str) -> None:
    # platform_admin does NOT imply platform_operator: the publish gate must reject it.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await _publish(pool, _admin_ctx())
        assert resp.error_category == ErrorCategory.AUTHORIZATION_DENIED.value
        assert await _job_rows(migrated_url) == []
        audit = await _platform_audit_rows(migrated_url)
        assert audit == [
            ("ops-admin", "platform_admin", "images.publish", "denied:fedora-kdive-ready-44")
        ]

    asyncio.run(_run())


def test_publish_unprivileged_denied_audited_no_pool_mutation(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await _publish(pool, _member_ctx())
        assert resp.error_category == ErrorCategory.AUTHORIZATION_DENIED.value
        assert await _job_rows(migrated_url) == []
        # A project-only token holds no platform role, so the platform-denial recorder
        # does not write a platform_audit_log row (matching ops siblings).
        assert await _platform_audit_rows(migrated_url) == []

    asyncio.run(_run())


def test_publish_remote_operator_refused_before_enqueue_or_audit(migrated_url: str) -> None:
    # ADR-0759: the IMAGE_BUILD handler has no remote catalog build or staging, so admission
    # refuses remote-libvirt instead of enqueuing a job the worker can only fail. Repeating the
    # call changes nothing.
    async def _run() -> None:
        catalog = await _catalog_rows(migrated_url)
        async with _pool(migrated_url) as pool:
            first = await _publish(pool, _operator_ctx(), "remote-libvirt")
            second = await _publish(pool, _operator_ctx(), "remote-libvirt")
        for resp in (first, second):
            assert resp.error_category == ErrorCategory.NOT_IMPLEMENTED.value
            assert resp.retryable is False
            assert resp.object_id == "fedora-kdive-ready-44"
            assert resp.detail == image_build_publish.REMOTE_PUBLISH_REFUSAL
            assert resp.refs == {}
            assert resp.suggested_next_actions == []
        assert await _job_rows(migrated_url) == []
        assert await _platform_audit_rows(migrated_url) == []
        assert await _catalog_rows(migrated_url) == catalog

    asyncio.run(_run())


def test_publish_remote_denial_precedes_refusal(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            admin = await _publish(pool, _admin_ctx(), "remote-libvirt")
            member = await _publish(pool, _member_ctx(), "remote-libvirt")
        assert admin.error_category == ErrorCategory.AUTHORIZATION_DENIED.value
        assert member.error_category == ErrorCategory.AUTHORIZATION_DENIED.value
        assert await _job_rows(migrated_url) == []
        assert await _platform_audit_rows(migrated_url) == [
            ("ops-admin", "platform_admin", "images.publish", "denied:fedora-kdive-ready-44")
        ]

    asyncio.run(_run())


def test_publish_unknown_provider_still_enqueues(migrated_url: str) -> None:
    # Only remote-libvirt is refused at admission; any other provider keeps its worker-side
    # rejection unchanged (ADR-0759 is not a generic provider validation).
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await _publish(pool, _operator_ctx(), "fault-inject")
        assert resp.error_category is None
        assert [kind for kind, _ in await _job_rows(migrated_url)] == ["image_build"]

    asyncio.run(_run())


def test_republish_is_idempotent_on_the_shared_dedup_key(migrated_url: str) -> None:
    # Build and publish collapsed into one tool (ADR-0461), and the dedup key is the image
    # identity, so a second call returns the first job instead of enqueuing a duplicate.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            first = await _publish(pool, _operator_ctx())
            second = await _publish(pool, _operator_ctx())
        assert first.object_id == second.object_id
        assert [kind for kind, _ in await _job_rows(migrated_url)] == ["image_build"]

    asyncio.run(_run())


# --- delete: project-scoped operator role ---------------------------------------------------


def test_delete_project_operator_removes_row_and_audits(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            image_id = await _insert_private_image(pool)
            resp = await image_delete.delete(
                pool, _member_ctx(role=Role.OPERATOR), image_id=str(image_id)
            )
        assert resp.status not in {"error", "failed"}
        assert await _image_exists(migrated_url, image_id) is False
        audit = await _audit_log_rows(migrated_url)
        assert audit and audit[-1][1] == _TARGET_PROJECT and audit[-1][2] == "images.delete"

    asyncio.run(_run())


def test_delete_attempt_aware_pending_image_conflicts_without_audit(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            image_id = await _insert_private_image(pool, name="publishing")
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE image_catalog SET state = 'pending', publication_attempt_id = %s, "
                    "publication_principal = 'publisher' WHERE id = %s",
                    (uuid4(), image_id),
                )
            resp = await image_delete.delete(
                pool, _member_ctx(role=Role.OPERATOR), image_id=str(image_id)
            )
        assert resp.error_category == ErrorCategory.CONFLICT.value
        assert await _image_exists(migrated_url, image_id) is True
        assert await _audit_log_rows(migrated_url) == []

    asyncio.run(_run())


def test_delete_rejects_invalid_or_missing_image(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            invalid = await image_delete.delete(
                pool, _member_ctx(role=Role.OPERATOR), image_id="not-a-uuid"
            )
            missing = await image_delete.delete(
                pool, _member_ctx(role=Role.OPERATOR), image_id=str(UUID(int=1))
            )
        assert invalid.error_category == ErrorCategory.CONFIGURATION_ERROR.value
        assert missing.error_category == ErrorCategory.CONFIGURATION_ERROR.value
        assert await _audit_log_rows(migrated_url) == []

    asyncio.run(_run())


def test_delete_rejects_public_image_without_audit(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            image_id = await _insert_public_image(pool)
            resp = await image_delete.delete(
                pool, _member_ctx(role=Role.OPERATOR), image_id=str(image_id)
            )
        assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value
        assert await _image_exists(migrated_url, image_id) is True
        assert await _audit_log_rows(migrated_url) == []

    asyncio.run(_run())


def test_delete_owned_is_idempotent_when_locked_row_is_gone(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await _DELETE_MODULE._delete_owned(
                pool, _member_ctx(role=Role.OPERATOR), UUID(int=1), project=_TARGET_PROJECT
            )
        assert resp.status == "deleted"
        assert await _audit_log_rows(migrated_url) == []

    asyncio.run(_run())


@pytest.mark.parametrize("role", [None, Role.VIEWER])
def test_delete_member_overreach_denied_and_audited(migrated_url: str, role: Role | None) -> None:
    # Membership alone or a viewer role cannot authorize a deletion.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            image_id = await _insert_private_image(pool)
            resp = await image_delete.delete(pool, _member_ctx(role=role), image_id=str(image_id))
        assert resp.error_category == ErrorCategory.AUTHORIZATION_DENIED.value
        # A member over-reaching is told the project role they need (ADR-0490).
        assert resp.data["missing_roles"] == ["operator"]
        assert await _image_exists(migrated_url, image_id) is True
        audit = await _audit_log_rows(migrated_url)
        assert audit == [("dev-1", _TARGET_PROJECT, "images.delete", "denied")]

    asyncio.run(_run())


@pytest.mark.parametrize(
    "caller",
    [
        pytest.param(_member_ctx(project="tenant-y"), id="foreign-project-operator"),
        pytest.param(
            RequestContext(
                principal="dev-1",
                agent_session="sess-dev",
                projects=(),
                roles={},
                platform_roles=frozenset(),
            ),
            id="no-project",
        ),
        pytest.param(_admin_ctx(), id="platform-admin-without-project"),
    ],
)
def test_delete_cross_project_is_indistinguishable_from_absence(
    migrated_url: str, caller: RequestContext
) -> None:
    async def run() -> None:
        async with _pool(migrated_url) as pool:
            image_id = await _insert_private_image(pool, owner="tenant-x")
            missing = await image_delete.delete(pool, caller, image_id=str(UUID(int=1)))
            hidden = await image_delete.delete(pool, caller, image_id=str(image_id))
        expected = missing.model_copy(update={"object_id": str(image_id)})
        assert hidden.model_dump(mode="json", by_alias=True) == expected.model_dump(
            mode="json", by_alias=True
        )
        assert hidden.error_category == ErrorCategory.CONFIGURATION_ERROR.value
        assert await _image_exists(migrated_url, image_id) is True
        assert await _audit_log_rows(migrated_url) == []

    asyncio.run(run())


async def _reference_image(url: str, *, provider: str, name: str) -> None:
    """Seed a non-terminal System whose provisioning_profile references ``(provider, name)``."""
    profile = {
        "provider": {
            "local-libvirt": {"rootfs": {"kind": "catalog", "provider": provider, "name": name}}
        }
    }
    async with await connect(url) as conn:
        system_id = await seed_system(conn, system_state=SystemState.READY)
        await conn.execute(
            "UPDATE systems SET provisioning_profile = %s WHERE id = %s",
            (Jsonb(profile), system_id),
        )


def test_delete_declines_a_referenced_image(migrated_url: str) -> None:
    # A private image a non-terminal System still boots from must NOT be deletable — the
    # operator delete honors the same reference guard the reconciler's auto-prune uses.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            image_id = await _insert_private_image(pool, name="referenced")
            await _reference_image(migrated_url, provider="local-libvirt", name="referenced")
            resp = await image_delete.delete(
                pool, _member_ctx(role=Role.OPERATOR), image_id=str(image_id)
            )
        assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value
        assert await _image_exists(migrated_url, image_id) is True

    asyncio.run(_run())


def test_upload_unprivileged_denied_audited_before_store(migrated_url: str) -> None:
    # The authz boundary is evaluated before the store is touched, so an unprivileged
    # caller is denied and audited without any store call.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await _UPLOAD_MODULE.upload(
                pool,
                _member_ctx(role=Role.VIEWER),
                cast(UploadObjectStore, _UnusedUploadStore()),
                _UPLOAD_MODULE.ImageUploadRequest(
                    project=_TARGET_PROJECT,
                    name="custom",
                    arch="x86_64",
                    quarantine_key="quarantine/abc",
                ),
            )
        assert resp.error_category == ErrorCategory.AUTHORIZATION_DENIED.value
        audit = await _audit_log_rows(migrated_url)
        assert audit == [("dev-1", _TARGET_PROJECT, "images.upload", "denied")]

    asyncio.run(_run())


def test_upload_cross_project_denied_without_project_audit(migrated_url: str) -> None:
    # Non-members are denied before store access, but must not write audit_log rows under
    # arbitrary requested project names.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await _UPLOAD_MODULE.upload(
                pool,
                _member_ctx(project="tenant-y", role=Role.OPERATOR),
                cast(UploadObjectStore, _UnusedUploadStore()),
                _UPLOAD_MODULE.ImageUploadRequest(
                    project=_TARGET_PROJECT,
                    name="custom",
                    arch="x86_64",
                    quarantine_key="quarantine/abc",
                ),
            )
        assert resp.error_category == ErrorCategory.AUTHORIZATION_DENIED.value
        assert await _audit_log_rows(migrated_url) == []

    asyncio.run(_run())


def test_upload_operator_registers_private_upload(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[object] = []
    entry_id = UUID("11111111-2222-3333-4444-555555555555")

    async def fake_register_private_upload(conn: object, store: object, *, request: object):
        captured.extend([conn, store, request])
        return ImageCatalogEntry(
            id=entry_id,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
            provider="local-libvirt",
            name="custom",
            arch="x86_64",
            format="qcow2",
            root_device="/dev/vda",
            object_key="images/local-libvirt__tenant-x/custom/x86_64.qcow2",
            digest="sha256:abc",
            visibility=ImageVisibility.PRIVATE,
            owner=_TARGET_PROJECT,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            state=ImageState.PENDING,
            pending_since=datetime.now(UTC),
            publication_attempt_id=uuid4(),
        )

    monkeypatch.setattr(image_upload, "register_private_upload", fake_register_private_upload)

    async def _run() -> None:
        store = cast(UploadObjectStore, _UnusedUploadStore())
        async with _pool(migrated_url) as pool:
            resp = await image_upload.upload(
                pool,
                _member_ctx(role=Role.OPERATOR),
                store,
                image_upload.ImageUploadRequest(
                    project=_TARGET_PROJECT,
                    name="custom",
                    arch="x86_64",
                    quarantine_key="quarantine/custom.qcow2",
                    lifetime_seconds=60,
                ),
            )
        assert resp.object_id == str(entry_id)
        assert resp.status == ImageState.PENDING.value
        assert resp.data == {
            "name": "custom",
            "visibility": ImageVisibility.PRIVATE.value,
            "owner": _TARGET_PROJECT,
        }
        assert captured[1] is store
        request = cast(PrivateUploadRequest, captured[2])
        assert request.project == _TARGET_PROJECT
        assert request.principal == "dev-1"
        assert request.name == "custom"
        assert request.provider == "local-libvirt"
        assert request.arch == "x86_64"
        assert request.quarantine_key == "quarantine/custom.qcow2"
        assert request.required == image_upload.DEFAULT_REQUIRED_CONTRACT

    asyncio.run(_run())


def test_upload_conflict_exposes_delete_then_retry(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def registered_name_conflict(
        conn: object, store: object, *, request: object
    ) -> ImageCatalogEntry:
        raise RegisteredPrivateNameConflict("custom")

    async def publication_superseded(
        conn: object, store: object, *, request: object
    ) -> ImageCatalogEntry:
        raise CategorizedError("publication superseded", category=ErrorCategory.CONFLICT)

    async def _run() -> tuple[ToolResponse, ToolResponse]:
        request = image_upload.ImageUploadRequest(
            project=_TARGET_PROJECT,
            name="custom",
            arch="x86_64",
            quarantine_key="quarantine/custom.qcow2",
        )
        async with _pool(migrated_url) as pool:
            monkeypatch.setattr(image_upload, "register_private_upload", registered_name_conflict)
            registered_conflict = await image_upload.upload(
                pool,
                _member_ctx(role=Role.OPERATOR),
                cast(UploadObjectStore, _UnusedUploadStore()),
                request,
            )
            monkeypatch.setattr(image_upload, "register_private_upload", publication_superseded)
            publication_conflict = await image_upload.upload(
                pool,
                _member_ctx(role=Role.OPERATOR),
                cast(UploadObjectStore, _UnusedUploadStore()),
                request,
            )
        return registered_conflict, publication_conflict

    registered_conflict, publication_conflict = asyncio.run(_run())

    assert registered_conflict.error_category == ErrorCategory.CONFLICT.value
    assert registered_conflict.object_id == "custom"
    assert registered_conflict.suggested_next_actions == ["images.list"]
    assert "image_id" not in registered_conflict.data
    assert publication_conflict.suggested_next_actions == []

    pool = AsyncConnectionPool("postgresql://unused", open=False)
    app = FastMCP("images-upload-description-test")
    images_registrar.register(
        app,
        pool,
        image_store=_FakeImageStore(),
        upload_store=cast(UploadObjectStore, _UnusedUploadStore()),
    )

    async def _description() -> str:
        tools = {tool.name: tool for tool in await app.list_tools()}
        return tools[UPLOAD_TOOL].description or ""

    description = asyncio.run(_description())
    assert "CONFLICT" in description
    assert "images.list" in description
    assert "authorized" in description.lower()
    assert "image id" in description.lower()
    assert description.index("images.list") < description.index("images.delete")
    assert description.index("images.delete") < description.lower().index("wait")
    assert "wait" in description.lower()
    assert description.lower().index("wait") < description.index("images.upload")


def test_upload_rejects_quarantine_key_in_published_prefix(migrated_url: str) -> None:
    # A quarantine_key under the published images/ prefix would let an operator re-ingest
    # another project's owner-scoped private image — it is rejected with a config error.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await _UPLOAD_MODULE.upload(
                pool,
                _member_ctx(role=Role.OPERATOR),
                cast(UploadObjectStore, _UnusedUploadStore()),
                _UPLOAD_MODULE.ImageUploadRequest(
                    project=_TARGET_PROJECT,
                    name="evil",
                    arch="x86_64",
                    quarantine_key="images/local-libvirt__tenant-y/secret/x86_64.qcow2",
                ),
            )
        assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value

    asyncio.run(_run())


def test_upload_default_expiry_uses_configured_private_lifetime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(_UPLOAD_MODULE.config, "require", lambda _setting: 123)

    assert _UPLOAD_MODULE._default_expiry(now) == now + timedelta(seconds=123)


# --- prune_expired / extend: platform_admin break-glass -------------------------------------


def test_prune_expired_admin_runs_sweep_and_audits(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            expired = await _insert_private_image(pool, expires_in=timedelta(seconds=-3600))
            resp = await image_retention.prune_expired(
                pool, _admin_ctx(), reason="cleanup", image_store=_FakeImageStore()
            )
        assert resp.status not in {"error", "failed"}
        assert resp.data["pruned"] == 1
        assert await _image_exists(migrated_url, expired) is False
        audit = await _platform_audit_rows(migrated_url)
        assert audit and audit[0][2] == "images.prune_expired"

    asyncio.run(_run())


def test_prune_expired_blank_reason_rejects_before_sweep_or_audit(migrated_url: str) -> None:
    store = _FakeImageStore()

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            expired = await _insert_private_image(pool, expires_in=timedelta(seconds=-3600))
            resp = await image_retention.prune_expired(
                pool, _admin_ctx(), reason="  ", image_store=store
            )
        assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value
        assert await _image_exists(migrated_url, expired) is True
        assert store.deleted == []
        assert await _platform_audit_rows(migrated_url) == []

    asyncio.run(_run())


def test_prune_expired_operator_denied_and_audited(migrated_url: str) -> None:
    # platform_operator does NOT satisfy the platform_admin break-glass gate.
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            await _insert_private_image(pool, expires_in=timedelta(seconds=-3600))
            resp = await image_retention.prune_expired(
                pool, _operator_ctx(), reason="cleanup", image_store=_FakeImageStore()
            )
        assert resp.error_category == ErrorCategory.AUTHORIZATION_DENIED.value
        audit = await _platform_audit_rows(migrated_url)
        assert audit == [
            ("ops-operator", "platform_operator", "images.prune_expired", "denied:all-private")
        ]

    asyncio.run(_run())


def test_extend_refuses_an_image_whose_removal_has_begun(migrated_url: str) -> None:
    class _Outage(_FakeImageStore):
        def delete_retired_key_batch(self, key: str, limit: int) -> bool:
            raise CategorizedError("store down", category=ErrorCategory.INFRASTRUCTURE_FAILURE)

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            image_id = await _insert_private_image(pool, expires_in=timedelta(seconds=-3600))
            before = await _image_expires_at(migrated_url, image_id)
            pruned = await image_retention.prune_expired(
                pool, _admin_ctx(), reason="cleanup", image_store=_Outage()
            )
            assert pruned.data["pruned"] == 0
            resp = await image_retention.extend(
                pool, _admin_ctx(), image_id=str(image_id), seconds=86400, reason="keep"
            )
        assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value
        assert resp.data["reason"] == "being_removed"
        assert "images.upload" in str(resp.detail)
        assert await _image_expires_at(migrated_url, image_id) == before

    asyncio.run(_run())


@pytest.mark.parametrize("finished", [True, False], ids=["finished", "cut off"])
def test_extend_waits_for_a_removal_that_is_just_starting(
    migrated_url: str, finished: bool
) -> None:
    started, go_on = threading.Event(), threading.Event()

    class _Slow(_FakeImageStore):
        def delete_retired_key_batch(self, key: str, limit: int) -> bool:
            started.set()
            assert go_on.wait(30)
            return finished

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            image_id = await _insert_private_image(pool, expires_in=timedelta(seconds=-3600))
            sweep = asyncio.create_task(
                image_retention.prune_expired(
                    pool, _admin_ctx(), reason="cleanup", image_store=_Slow()
                )
            )
            assert await asyncio.to_thread(started.wait, 30)
            extend = asyncio.create_task(
                image_retention.extend(
                    pool, _admin_ctx(), image_id=str(image_id), seconds=86400, reason="keep"
                )
            )
            await asyncio.sleep(0.5)
            assert not extend.done()
            go_on.set()
            assert (await sweep).data["pruned"] == int(finished)
            resp = await extend
        assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value
        assert resp.data.get("reason") == (None if finished else "being_removed")
        assert await _image_exists(migrated_url, image_id) is not finished

    asyncio.run(_run())


def test_extend_admin_rearms_expiry_and_audits(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            image_id = await _insert_private_image(pool, expires_in=timedelta(minutes=1))
            before = await _image_expires_at(migrated_url, image_id)
            resp = await image_retention.extend(
                pool, _admin_ctx(), image_id=str(image_id), seconds=86400, reason="keep"
            )
            after = await _image_expires_at(migrated_url, image_id)
        assert resp.status not in {"error", "failed"}
        assert after > before
        audit = await _platform_audit_rows(migrated_url)
        assert audit and audit[0][2] == "images.extend"

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("seconds", "reason"),
    [
        (0, "keep"),
        (-1, "keep"),
        (3600, " "),
    ],
)
def test_extend_rejects_invalid_seconds_or_reason_before_audit(
    migrated_url: str, seconds: int, reason: str
) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            image_id = await _insert_private_image(pool, expires_in=timedelta(minutes=1))
            before = await _image_expires_at(migrated_url, image_id)
            resp = await image_retention.extend(
                pool, _admin_ctx(), image_id=str(image_id), seconds=seconds, reason=reason
            )
            after = await _image_expires_at(migrated_url, image_id)
        assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value
        assert after == before
        assert await _platform_audit_rows(migrated_url) == []

    asyncio.run(_run())


def test_extend_rejects_public_image_after_breakglass_audit(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            image_id = await _insert_public_image(pool)
            resp = await image_retention.extend(
                pool, _admin_ctx(), image_id=str(image_id), seconds=3600, reason="keep"
            )
        assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value
        assert await _image_exists(migrated_url, image_id) is True
        audit = await _platform_audit_rows(migrated_url)
        assert audit == [("ops-admin", "platform_admin", "images.extend", f"image:{image_id}")]

    asyncio.run(_run())


def test_extend_rejects_missing_image_after_breakglass_audit(migrated_url: str) -> None:
    image_id = UUID(int=1)

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            resp = await image_retention.extend(
                pool, _admin_ctx(), image_id=str(image_id), seconds=3600, reason="keep"
            )
        assert resp.error_category == ErrorCategory.CONFIGURATION_ERROR.value
        audit = await _platform_audit_rows(migrated_url)
        assert audit == [("ops-admin", "platform_admin", "images.extend", f"image:{image_id}")]

    asyncio.run(_run())


def test_extend_clamps_to_lifetime_ceiling(
    migrated_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The extend ceiling is the per-image lifetime max; a request past it is clamped.
    max_seconds = 120
    requested_seconds = 10 * 365 * 24 * 3600
    monkeypatch.setenv(IMAGE_PRIVATE_LIFETIME_MAX.name, str(max_seconds))

    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            image_id = await _insert_private_image(pool, expires_in=timedelta(minutes=1))
            before = datetime.now(UTC)
            resp = await image_retention.extend(
                pool,
                _admin_ctx(),
                image_id=str(image_id),
                seconds=requested_seconds,
                reason="forever",
            )
            after = await _image_expires_at(migrated_url, image_id)
        requested_deadline = before + timedelta(seconds=requested_seconds)
        clamped_floor = before + timedelta(seconds=max_seconds)
        clamped_ceiling = datetime.now(UTC) + timedelta(seconds=max_seconds)

        assert resp.status not in {"error", "failed"}
        assert clamped_floor <= after <= clamped_ceiling
        assert after < requested_deadline - timedelta(days=1)

    asyncio.run(_run())


def test_extend_operator_denied_and_audited(migrated_url: str) -> None:
    async def _run() -> None:
        async with _pool(migrated_url) as pool:
            image_id = await _insert_private_image(pool, expires_in=timedelta(minutes=1))
            resp = await image_retention.extend(
                pool, _operator_ctx(), image_id=str(image_id), seconds=3600, reason="x"
            )
        assert resp.error_category == ErrorCategory.AUTHORIZATION_DENIED.value
        audit = await _platform_audit_rows(migrated_url)
        assert audit == [
            ("ops-operator", "platform_operator", "images.extend", f"denied:{image_id}")
        ]

    asyncio.run(_run())


@asynccontextmanager
async def _failed_denial_audit(
    pool: AsyncConnectionPool,
    monkeypatch: pytest.MonkeyPatch,
    *,
    fault: str,
    audit_connection_number: int,
) -> AsyncGenerator[None]:
    original_connection = pool.connection
    connection_calls = 0
    failure = RuntimeError("sensitive-audit-error principal-secret project-secret")

    async def fail_write(*args: object, **kwargs: object) -> None:
        raise failure

    @asynccontextmanager
    async def connection_context() -> AsyncGenerator[psycopg.AsyncConnection]:
        if fault == "connection_enter":
            raise failure
        async with original_connection() as conn:
            original_transaction = conn.transaction

            @asynccontextmanager
            async def transaction_context() -> AsyncGenerator[None]:
                if fault == "transaction_enter":
                    raise failure
                async with original_transaction():
                    yield
                if fault == "transaction_exit":
                    raise failure

            with monkeypatch.context() as transaction_patch:
                transaction_patch.setattr(conn, "transaction", transaction_context)
                yield conn
        if fault == "connection_exit":
            raise failure

    def connection() -> AbstractAsyncContextManager[psycopg.AsyncConnection]:
        nonlocal connection_calls
        connection_calls += 1
        if connection_calls < audit_connection_number:
            return original_connection()
        if fault == "connection_call":
            raise failure
        return connection_context()

    with monkeypatch.context() as patch:
        patch.setattr(pool, "connection", connection)
        if fault == "write":
            patch.setattr(image_common.audit, "record_denial", fail_write)
        yield
    assert connection_calls == audit_connection_number


@pytest.mark.parametrize("tool", [UPLOAD_TOOL, DELETE_TOOL])
@pytest.mark.parametrize(
    "fault",
    [
        "connection_call",
        "connection_enter",
        "transaction_enter",
        "write",
        "transaction_exit",
        "connection_exit",
    ],
)
def test_image_project_denial_survives_audit_failure(
    migrated_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tool: str,
    fault: str,
) -> None:
    async def run() -> None:
        async with _pool(migrated_url) as pool:
            image_id = await _insert_private_image(pool)
            before = await _catalog_rows(migrated_url)
            forbidden_upload = AsyncMock(side_effect=AssertionError("upload service entered"))
            monkeypatch.setattr(_UPLOAD_MODULE, "register_private_upload", forbidden_upload)
            with caplog.at_level(logging.WARNING, logger=image_common.__name__):
                async with _failed_denial_audit(
                    pool,
                    monkeypatch,
                    fault=fault,
                    audit_connection_number=2 if tool == DELETE_TOOL else 1,
                ):
                    if tool == DELETE_TOOL:
                        response = await image_delete.delete(
                            pool,
                            _member_ctx(role=Role.VIEWER),
                            image_id=str(image_id),
                        )
                        expected_id = str(image_id)
                    else:
                        response = await _UPLOAD_MODULE.upload(
                            pool,
                            _member_ctx(role=Role.VIEWER),
                            cast(UploadObjectStore, _UnusedUploadStore()),
                            _UPLOAD_MODULE.ImageUploadRequest(
                                project=_TARGET_PROJECT,
                                name="custom",
                                arch="x86_64",
                                quarantine_key="quarantine/abc",
                            ),
                        )
                        expected_id = "custom"
            assert response.error_category == ErrorCategory.AUTHORIZATION_DENIED.value
            assert response.object_id == expected_id
            assert response.data["missing_roles"] == ["operator"]
            assert await _catalog_rows(migrated_url) == before
            assert await _image_exists(migrated_url, image_id)
            forbidden_upload.assert_not_awaited()
        warnings = [record for record in caplog.records if record.name == image_common.__name__]
        assert len(warnings) == 1
        warning = warnings[0]
        assert warning.levelno == logging.WARNING
        assert warning.args == (tool,)
        assert warning.exc_info is None and warning.stack_info is None
        for private in (
            "sensitive-audit-error",
            "principal-secret",
            "project-secret",
            "dev-1",
            "sess-dev",
            _TARGET_PROJECT,
            "quarantine/abc",
        ):
            assert private not in warning.getMessage()

    asyncio.run(run())


def test_image_project_denial_audit_propagates_cancellation() -> None:
    cancellation = asyncio.CancelledError()
    pool = cast(AsyncConnectionPool, Mock(connection=Mock(side_effect=cancellation)))

    async def run() -> None:
        with pytest.raises(asyncio.CancelledError) as raised:
            await image_common.audit_project_denial(
                pool,
                _member_ctx(role=Role.VIEWER),
                tool=UPLOAD_TOOL,
                project=_TARGET_PROJECT,
                args={"name": "custom"},
            )
        assert raised.value is cancellation

    asyncio.run(run())
