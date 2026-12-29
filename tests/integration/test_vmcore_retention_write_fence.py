from __future__ import annotations

import asyncio
import base64
import hashlib
import http.client
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.storage import (
    ConditionalArtifactWriteRequest,
    PresignPutRequest,
    StoredArtifact,
)
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError
from kdive.reconciler.cleanup.artifacts.vmcore_retention import sweep_vmcore_retention
from kdive.store.objectstore import ObjectStore
from tests.mcp._seed import seed_crashed_system, seed_run_on_system


class _SlowPut:
    """A signed upload of one capture object that the store has accepted but not yet received."""

    def __init__(
        self, store: ObjectStore, execution: UUID, key: str, sensitivity: Sensitivity
    ) -> None:
        self._data = b"vmcore-test-body" * 4096
        upload = store.presign_put(
            PresignPutRequest(
                key=key,
                sha256=base64.b64encode(hashlib.sha256(self._data).digest()).decode("ascii"),
                size_bytes=len(self._data),
                sensitivity=sensitivity,
                retention_class="vmcore",
                expires_in=300,
                if_absent=True,
                metadata={"vmcore-execution": str(execution), "vmcore-kind": "capture"},
            )
        )
        target = urlsplit(upload.url)
        assert target.hostname is not None
        assert "if-none-match" in parse_qs(target.query)["X-Amz-SignedHeaders"][0].split(";")
        connection_type = (
            http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
        )
        self._connection = connection_type(target.hostname, target.port, timeout=15)
        self._connection.putrequest("PUT", target.path + "?" + target.query)
        for name, value in upload.required_headers.items():
            self._connection.putheader(name, value)
        self._connection.putheader("Content-Length", str(len(self._data)))
        self._connection.putheader("Expect", "100-continue")
        self._connection.endheaders()
        assert self._connection.sock is not None
        with self._connection.sock.makefile("rb", buffering=0) as interim:
            assert interim.readline(8192) == b"HTTP/1.1 100 Continue\r\n"
            assert interim.readline(8192) == b"\r\n"
        self._connection.send(self._data[:1024])

    def finish(self) -> int:
        """Send the rest and return the status that the store answers."""
        self._connection.send(self._data[1024:])
        response = self._connection.getresponse()
        response.read()
        return response.status

    def close(self) -> None:
        self._connection.close()


def _assert_only_version(store: ObjectStore, key: str, version_id: str) -> None:
    history = store.capture_exact_versions(key, 10)
    assert history.history_complete
    assert [(entry.version_id, entry.is_delete_marker) for entry in history.targets] == [
        (version_id, False)
    ]
    head = store.head(key)
    assert head is not None and head.version_id == version_id and head.size_bytes == 0


def _delete_all(store: ObjectStore, key: str) -> None:
    history = store.capture_exact_versions(key, 10)
    assert history.history_complete, "test created unexpected unbounded history"
    for entry in history.targets:
        store.delete_version(key, entry.version_id)


def test_slow_signed_vmcore_put_cannot_pass_retained_fence(minio_store: ObjectStore) -> None:
    execution = uuid4()
    key = f"integration/vmcore-fence/{execution}"
    upload = _SlowPut(minio_store, execution, key, Sensitivity.SENSITIVE)
    try:
        fence = minio_store.create_if_absent(
            ConditionalArtifactWriteRequest(
                key=key,
                data=b"",
                metadata={"vmcore-execution": str(execution), "vmcore-kind": "tombstone"},
                sensitivity=Sensitivity.SENSITIVE,
                retention_class="vmcore",
            )
        )
        assert isinstance(fence, StoredArtifact)
        assert upload.finish() == 412
        _assert_only_version(minio_store, key, fence.version_id)
    finally:
        upload.close()
        _delete_all(minio_store, key)


@pytest.mark.parametrize("days", [None, 30])
def test_uploads_still_running_after_a_lost_capture_leave_no_core(
    migrated_url: str, minio_store: ObjectStore, days: int | None
) -> None:
    """The guest still sends both objects when the cleanup of its lost capture has finished."""

    async def check() -> None:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            system_id = await seed_crashed_system(pool)
            run_id = await seed_run_on_system(pool, system_id, debuginfo_ref=None, build_id=None)
            execution = uuid4()
            raw_key = f"local/runs/{run_id}/vmcore-kdump-{execution}"
            keys = (raw_key, f"{raw_key}-redacted")
            async with pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO vmcore_retention_baseline(mode) VALUES ('fresh') "
                    "ON CONFLICT DO NOTHING"
                )
                await conn.execute(
                    "INSERT INTO vmcore_capture_executions "
                    "(id,run_id,job_id,job_attempt,method,raw_key,redacted_key) "
                    "VALUES (%s,%s,%s,1,'kdump',%s,%s)",
                    (execution, run_id, uuid4(), *keys),
                )
            uploads: list[_SlowPut] = []
            try:
                for key, sensitivity in zip(
                    keys, (Sensitivity.SENSITIVE, Sensitivity.REDACTED), strict=True
                ):
                    uploads.append(_SlowPut(minio_store, execution, key, sensitivity))
                async with pool.connection() as conn:
                    assert await sweep_vmcore_retention(conn, minio_store, days) == 1
                assert [await asyncio.to_thread(upload.finish) for upload in uploads] == [412, 412]
                async with pool.connection() as conn:
                    row = await (
                        await conn.execute(
                            "SELECT state,raw_tombstone_version_id,redacted_tombstone_version_id "
                            "FROM vmcore_capture_executions WHERE id=%s",
                            (execution,),
                        )
                    ).fetchone()
                assert row is not None and row[0] == "retired"
                for key, fence in zip(keys, row[1:], strict=True):
                    _assert_only_version(minio_store, key, fence)
            finally:
                for upload in uploads:
                    upload.close()
                for key in keys:
                    _delete_all(minio_store, key)

    asyncio.run(check())


@pytest.mark.parametrize("condition", [None, "different", "*"])
def test_guest_cannot_strip_signed_condition(
    minio_store: ObjectStore, condition: str | None
) -> None:
    key = f"integration/vmcore-signed-condition/{uuid4()}"
    body = b"test"
    checksum = base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
    upload = minio_store.presign_put(
        PresignPutRequest(
            key=key,
            sha256=checksum,
            size_bytes=len(body),
            sensitivity=Sensitivity.SENSITIVE,
            retention_class="vmcore",
            expires_in=300,
            if_absent=True,
        )
    )
    target = urlsplit(upload.url)
    assert target.hostname is not None
    assert "if-none-match" in parse_qs(target.query)["X-Amz-SignedHeaders"][0].split(";")
    connection_type = (
        http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
    )
    connection = connection_type(target.hostname, target.port, timeout=15)
    headers = dict(upload.required_headers)
    headers.pop("if-none-match")
    if condition is not None:
        headers["if-none-match"] = condition
    try:
        connection.request("PUT", target.path + "?" + target.query, body=body, headers=headers)
        response = connection.getresponse()
        response.read()
        assert response.status == (200 if condition == "*" else 403)
        head = minio_store.head(key)
        assert (head is not None) is (condition == "*")
        if head is not None:
            assert head.size_bytes == len(body)
    finally:
        connection.close()
        for version in minio_store.capture_exact_versions(key, 10).targets:
            minio_store.delete_version(key, version.version_id)


@pytest.mark.parametrize("signature", ["valid", "invalid", "absent"])
def test_vmcore_destination_requires_authentication(
    minio_store: ObjectStore, signature: str
) -> None:
    key = f"integration/vmcore-auth-control/{uuid4()}"
    data = b"auth-control"
    upload = minio_store.presign_put(
        PresignPutRequest(
            key=key,
            sha256=base64.b64encode(hashlib.sha256(data).digest()).decode("ascii"),
            size_bytes=len(data),
            sensitivity=Sensitivity.SENSITIVE,
            retention_class="vmcore",
            expires_in=300,
            if_absent=True,
        )
    )
    target = urlsplit(upload.url)
    assert target.hostname is not None
    query = parse_qs(target.query)
    assert "if-none-match" in query["X-Amz-SignedHeaders"][0].split(";")
    path = target.path + "?" + target.query
    if signature == "invalid":
        path = path.replace(query["X-Amz-Signature"][0], "0" * 64)
    elif signature == "absent":
        path = target.path
    connection = http.client.HTTPConnection(target.hostname, target.port, timeout=15)
    try:
        connection.request("PUT", path, body=data, headers=upload.required_headers)
        response = connection.getresponse()
        response.read()
        assert response.status == (200 if signature == "valid" else 403)
    finally:
        connection.close()
        for version in minio_store.capture_exact_versions(key, 10).targets:
            minio_store.delete_version(key, version.version_id)


@pytest.mark.parametrize("given", [None, "right", "wrong"])
def test_the_store_checks_and_reports_the_digest_of_a_core(
    minio_store: ObjectStore, tmp_path: Path, given: str | None
) -> None:
    """``None`` is an object in memory; the others are files, whose digest the caller gives."""
    core, digest = b"core", base64.b64encode(hashlib.sha256(b"core").digest()).decode("ascii")
    (tmp_path / "core").write_bytes(core if given != "wrong" else b"cut")
    request = ConditionalArtifactWriteRequest(
        key=f"integration/vmcore-digest/{uuid4()}",
        data=core if given is None else tmp_path / "core",
        metadata={},
        sensitivity=Sensitivity.SENSITIVE,
        retention_class="vmcore",
        sha256_b64=None if given is None else digest,
    )
    if given == "wrong":
        with pytest.raises(CategorizedError, match="BadDigest"):
            minio_store.create_if_absent(request)
        assert minio_store.head(request.key) is None
        return
    stored = minio_store.create_if_absent(request)
    assert isinstance(stored, StoredArtifact) and stored.sha256_b64 == digest
    head = minio_store.head(request.key)
    assert head is not None and head.checksum_sha256 == digest
