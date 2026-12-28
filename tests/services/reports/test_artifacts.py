"""Direct service tests for report artifact writing (ADR-0212)."""

from __future__ import annotations

import asyncio
import io
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4

import openpyxl
from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.storage import ArtifactWriteRequest, StoredArtifact
from kdive.services.reports.artifacts import write_report_artifacts
from kdive.services.reports.core import Report, Section
from kdive.services.reports.render import render_xlsx
from tests.clock import signed_url

_AS_OF = datetime(2026, 6, 22, 12, 0, tzinfo=UTC)


class _RecordingStore:
    """Records put requests and presign calls; mints key-embedding URLs."""

    def __init__(self) -> None:
        self.puts: list[ArtifactWriteRequest] = []
        self.presigns: list[tuple[str, int]] = []

    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
        self.puts.append(request)
        return StoredArtifact(
            key=request.key(),
            etag="etag",
            sensitivity=request.sensitivity,
            retention_class=request.retention_class,
            version_id="test-version",
        )

    def presign_get(self, key: str, *, expires_in: int, version_id: str) -> str:
        self.presigns.append((key, expires_in))
        return signed_url(key, expires_in=expires_in, version_id=version_id)


@asynccontextmanager
async def _pool(url: str) -> AsyncGenerator[AsyncConnectionPool]:
    pool = AsyncConnectionPool(url, min_size=1, max_size=4, open=False)
    await pool.open()
    try:
        yield pool
    finally:
        await pool.close()


def _report() -> Report:
    section = Section(
        key="inventory",
        columns=("system_id", "vcpus"),
        rows=({"system_id": "s1", "vcpus": 4},),
        truncated=False,
    )
    return Report(sections=(section,), as_of=_AS_OF)


def _sheet_values(xlsx: bytes) -> list[tuple[str, list[list[object]]]]:
    """Return ``(sheet title, rows of cell values)`` per sheet, in workbook order.

    The comparison unit is parsed content, not bytes, because two independent
    ``render_xlsx`` calls of the same report differ in bytes on wall clock alone
    (#1494), by two mechanisms: openpyxl stamps ``dcterms:created``/``modified`` into
    ``docProps/core.xml``, and it writes every zip member with a bare arcname, so
    ``zipfile`` stamps each member's mtime header at the format's two-second
    granularity. Byte identity is not a property the renderer offers; the workbook's
    content is.

    A sequence, not a mapping: ``render_xlsx`` documents one sheet per section *in
    registry order*, and dicts compare equal regardless of insertion order, so a
    mapping would let a sheet reordering pass.
    """
    workbook = openpyxl.load_workbook(io.BytesIO(xlsx))
    return [
        (title, [[cell.value for cell in row] for row in workbook[title].rows])
        for title in workbook.sheetnames
    ]


def test_write_report_artifacts_xlsx_puts_named_data_and_presigns(migrated_url: str) -> None:
    report = _report()
    report_id = uuid4()
    store = _RecordingStore()
    expected_xlsx = render_xlsx(report)

    async def _run() -> tuple[dict[str, str], list[tuple[object, ...]]]:
        async with _pool(migrated_url) as pool, pool.connection() as conn:
            links = await write_report_artifacts(
                conn, report, ("xlsx",), store=store, report_id=report_id, ttl=900
            )
            cur = await conn.execute(
                "SELECT object_key FROM object_downloads WHERE protected_until > now()"
            )
            return links, await cur.fetchall()

    refs, kept = asyncio.run(_run())

    # One xlsx put carrying the rendered workbook, the fixed object name, and the report
    # owner_id.
    assert len(store.puts) == 1
    put = store.puts[0]
    assert put.name == "report.xlsx"
    put_values = _sheet_values(put.data)
    # The put payload is a readable workbook carrying this report's section and rows...
    assert put_values == [("inventory", [["system_id", "vcpus"], ["s1", "4"]])]
    # ...and it is the same workbook render_xlsx produces for the report.
    assert put_values == _sheet_values(expected_xlsx)
    assert put.owner_id == str(report_id)
    # The presign uses the stored key and the requested ttl, and surfaces under the xlsx ref.
    stored_key = put.key()
    assert store.presigns == [(stored_key, 900)]
    assert kept == [(stored_key,)]
    assert f"/{stored_key}?versionId=test-version&" in refs["xlsx"]
