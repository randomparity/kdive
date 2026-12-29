"""A Run with a published vmcore pair in a real store."""

from __future__ import annotations

from uuid import UUID, uuid4

from psycopg_pool import AsyncConnectionPool

from kdive.artifacts.catalog.registration import register_artifact_row
from kdive.artifacts.storage import ConditionalArtifactWriteRequest, StoredArtifact
from kdive.artifacts.vmcore_retention import VmcoreExecution, publish_vmcore
from kdive.db.repositories import ARTIFACTS
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.store.objectstore import ObjectStore
from tests.mcp._seed import seed_crashed_system, seed_run_on_system


async def seed_pair(
    pool: AsyncConnectionPool, store: ObjectStore
) -> tuple[UUID, UUID, tuple[str, str]]:
    system_id = await seed_crashed_system(pool)
    run_id = UUID(await seed_run_on_system(pool, system_id, debuginfo_ref=None, build_id=None))
    execution, job_id = uuid4(), uuid4()
    keys = (
        f"local/runs/{run_id}/vmcore-host_dump-{execution}",
        f"local/runs/{run_id}/vmcore-host_dump-{execution}-redacted",
    )
    stored = []
    for key, sensitivity in zip(keys, (Sensitivity.SENSITIVE, Sensitivity.REDACTED), strict=True):
        value = store.create_if_absent(
            ConditionalArtifactWriteRequest(
                key=key,
                data=b"core-test-bytes",
                metadata={"vmcore-execution": str(execution), "vmcore-kind": "capture"},
                sensitivity=sensitivity,
                retention_class="vmcore",
            )
        )
        assert isinstance(value, StoredArtifact)
        stored.append(value)
    async with pool.connection() as conn, conn.transaction():
        for value in stored:
            await ARTIFACTS.insert(
                conn, register_artifact_row(value, owner_kind="runs", owner_id=run_id)
            )
        await conn.execute(
            "UPDATE artifacts SET created_at=now()-interval '400 days' WHERE owner_id=%s",
            (run_id,),
        )
        await conn.execute(
            "UPDATE investigations SET state='closed' WHERE id=(SELECT investigation_id "
            "FROM runs WHERE id=%s)",
            (run_id,),
        )
        await conn.execute(
            "INSERT INTO "
            "jobs(id,kind,state,attempt,max_attempts,lease_expires_at,authorizing,dedup_key) "
            "VALUES (%s,'capture_vmcore','running',1,3,now()+interval '5 minutes','{}',%s)",
            (job_id, str(job_id)),
        )
        await conn.execute("SET LOCAL ROLE kdive_worker")
        await conn.execute(
            "INSERT INTO vmcore_capture_executions "
            "(id,run_id,job_id,job_attempt,method,raw_key,redacted_key) "
            "VALUES (%s,%s,%s,1,'host_dump',%s,%s)",
            (execution, run_id, job_id, *keys),
        )
        record = VmcoreExecution(
            execution,
            run_id,
            job_id,
            1,
            CaptureMethod.HOST_DUMP,
            *keys,
            "capturing",
            False,
            None,
            None,
        )
        await publish_vmcore(conn, record, stored[0], stored[1])
        await conn.execute("RESET ROLE")
        await conn.execute("UPDATE jobs SET state='succeeded' WHERE id=%s", (job_id,))
        await conn.execute(
            "INSERT INTO vmcore_retention_baseline(mode) VALUES ('fresh') ON CONFLICT DO NOTHING"
        )
    return run_id, execution, keys
