"""Tests for the idempotent step ledger (ADR-0005, ADR-0016)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, LiteralString
from uuid import UUID

import psycopg
import pytest

from kdive.db.idempotency import (
    JsonValue,
    claim_run_step,
    complete_run_step,
    run_step,
)


async def _connect(url: str) -> psycopg.AsyncConnection:
    return await psycopg.AsyncConnection.connect(url, autocommit=True)


async def _seed_run(conn: psycopg.AsyncConnection) -> UUID:
    """Insert the resource->allocation->system + investigation -> run FK chain."""

    async def _ins(query: LiteralString, params: tuple[object, ...] = ()) -> Any:
        cur = await conn.execute(query, params)
        row = await cur.fetchone()
        assert row is not None
        return row[0]

    rid = await _ins(
        "INSERT INTO resources (kind, pool, cost_class, status, host_uri) "
        "VALUES ('local-libvirt', 'p', 'c', 'available', 'qemu:///system') RETURNING id"
    )
    aid = await _ins(
        "INSERT INTO allocations (resource_id, state, principal, project) "
        "VALUES (%s, 'requested', 'alice', 'proj') RETURNING id",
        (rid,),
    )
    sid = await _ins(
        "INSERT INTO systems (allocation_id, state, provisioning_profile, principal, project) "
        "VALUES (%s, 'provisioning', '{}'::jsonb, 'alice', 'proj') RETURNING id",
        (aid,),
    )
    iid = await _ins(
        "INSERT INTO investigations (title, state, principal, project) "
        "VALUES ('t', 'open', 'alice', 'proj') RETURNING id"
    )
    return await _ins(
        "INSERT INTO runs (investigation_id, system_id, target_kind, state, build_profile, "
        "principal, project) "
        "VALUES (%s, %s, 'local-libvirt', 'created', '{}'::jsonb, 'alice', 'proj') RETURNING id",
        (iid, sid),
    )


def test_runs_fn_once_across_replays(migrated_url: str) -> None:
    async def _run_test() -> None:
        async with await _connect(migrated_url) as conn:
            run_id = await _seed_run(conn)
            calls = 0

            async def fn() -> JsonValue:
                nonlocal calls
                calls += 1
                return {"v": 1}

            first = await run_step(conn, run_id, "build", fn)
            second = await run_step(conn, run_id, "build", fn)
            assert first == {"v": 1}
            assert second == {"v": 1}
            assert calls == 1

    asyncio.run(_run_test())


def test_none_result_is_recorded(migrated_url: str) -> None:
    async def _run_test() -> None:
        async with await _connect(migrated_url) as conn:
            run_id = await _seed_run(conn)
            calls = 0

            async def fn() -> None:
                nonlocal calls
                calls += 1
                return None

            assert await run_step(conn, run_id, "s", fn) is None
            assert await run_step(conn, run_id, "s", fn) is None
            assert calls == 1

    asyncio.run(_run_test())


def test_non_json_result_is_rejected_before_storage(migrated_url: str) -> None:
    async def _run_test() -> None:
        async with await _connect(migrated_url) as conn:
            run_id = await _seed_run(conn)
            calls = 0

            async def fn() -> Any:
                nonlocal calls
                calls += 1
                return (1, 2)

            async def ok() -> JsonValue:
                return [1, 2]

            with pytest.raises(ValueError) as exc:
                await run_step(conn, run_id, "t", fn)
            # The rejection message carries the run-step path (run_id + step), so a
            # regression that drops either into the error is caught, not just the type.
            assert f"run_steps[{run_id}].t.result contains non-JSON value tuple" in str(exc.value)
            assert await run_step(conn, run_id, "t", ok) == [1, 2]
            assert calls == 1

    asyncio.run(_run_test())


def test_distinct_steps_are_independent(migrated_url: str) -> None:
    async def _run_test() -> None:
        async with await _connect(migrated_url) as conn:
            run_id = await _seed_run(conn)

            async def fn_a() -> JsonValue:
                return {"step": "a"}

            async def fn_b() -> JsonValue:
                return {"step": "b"}

            assert await run_step(conn, run_id, "a", fn_a) == {"step": "a"}
            assert await run_step(conn, run_id, "b", fn_b) == {"step": "b"}

    asyncio.run(_run_test())


def test_failed_fn_is_not_recorded(migrated_url: str) -> None:
    async def _run_test() -> None:
        async with await _connect(migrated_url) as conn:
            run_id = await _seed_run(conn)
            calls = 0

            async def boom() -> JsonValue:
                nonlocal calls
                calls += 1
                raise ValueError("boom")

            async def ok() -> JsonValue:
                nonlocal calls
                calls += 1
                return {"ok": True}

            with pytest.raises(ValueError, match="boom"):
                await run_step(conn, run_id, "step", boom)
            assert await run_step(conn, run_id, "step", ok) == {"ok": True}
            assert calls == 2

    asyncio.run(_run_test())


def test_concurrent_first_call_resolves_to_one_result(migrated_url: str) -> None:
    async def _run_test() -> None:
        async with await _connect(migrated_url) as setup:
            run_id = await _seed_run(setup)
        async with (
            await _connect(migrated_url) as a,
            await _connect(migrated_url) as b,
        ):

            async def go(conn: psycopg.AsyncConnection, tag: str) -> Any:
                async def fn() -> JsonValue:
                    await asyncio.sleep(0.05)  # widen the race so both miss the cache
                    return {"by": tag}

                return await run_step(conn, run_id, "race", fn)

            results = await asyncio.gather(go(a, "a"), go(b, "b"))
        assert results[0] == results[1]  # both return the committed winner's value

    asyncio.run(_run_test())


def test_claim_run_step_replays_succeeded(migrated_url: str) -> None:
    async def _run() -> None:
        async with await _connect(migrated_url) as conn:
            run_id = await _seed_run(conn)
            claim = await asyncio.wait_for(claim_run_step(conn, run_id, "s"), timeout=5)
            assert claim.claimed is True
            completed = await complete_run_step(conn, run_id, "s", {"v": 1})
            # complete_run_step returns the JSONB-round-tripped result it stored, not
            # a bare acknowledgement, so a caller can use the value without re-reading.
            assert completed == {"v": 1}
            replay = await asyncio.wait_for(claim_run_step(conn, run_id, "s"), timeout=5)
            assert replay.claimed is False
            assert replay.result == {"v": 1}

    asyncio.run(_run())


def test_claim_run_step_leaves_no_row_if_it_is_not_admitted(migrated_url: str) -> None:
    @asynccontextmanager
    async def refuse() -> AsyncGenerator[None]:
        raise RuntimeError("refused")
        yield

    async def _run() -> None:
        async with await _connect(migrated_url) as conn:
            run_id = await _seed_run(conn)
            with pytest.raises(RuntimeError, match="refused"):
                await claim_run_step(conn, run_id, "boot", admit=refuse)
            assert (await claim_run_step(conn, run_id, "boot")).claimed

    asyncio.run(_run())


def test_claim_run_step_reclaims_stale_running(migrated_url: str) -> None:
    async def _run() -> None:
        async with await _connect(migrated_url) as conn:
            run_id = await _seed_run(conn)
            # Stage a running row aged past the 30-minute stale interval. The
            # run_steps_set_updated_at trigger fires BEFORE UPDATE only, so an INSERT
            # with an explicit old updated_at is not rewritten to now(). wait_for bounds
            # the call so a non-aged row surfaces as TimeoutError, not a hang.
            await conn.execute(
                "INSERT INTO run_steps (run_id, step, state, updated_at) "
                "VALUES (%s, 's', 'running', now() - interval '31 minutes')",
                (run_id,),
            )
            claim = await asyncio.wait_for(claim_run_step(conn, run_id, "s"), timeout=5)
            assert claim.claimed is True  # stale row deleted, freshly re-claimed

    asyncio.run(_run())


def test_claim_run_step_raises_on_unknown_state(migrated_url: str) -> None:
    async def _run() -> None:
        async with await _connect(migrated_url) as conn:
            run_id = await _seed_run(conn)
            # claim_run_step reads state straight from the DB with no injection seam,
            # so stage corrupt data by dropping the CHECK on this test's own freshly
            # migrated database (no leak into other tests).
            await conn.execute("ALTER TABLE run_steps DROP CONSTRAINT run_steps_state_check")
            await conn.execute(
                "INSERT INTO run_steps (run_id, step, state) VALUES (%s, 's', 'bogus')",
                (run_id,),
            )
            # Without the guard, claim_run_step polls forever -> wait_for raises
            # TimeoutError (not RuntimeError), so pytest.raises fails: the red signal.
            # With the guard it raises RuntimeError before the timeout.
            with pytest.raises(RuntimeError) as exc:
                await asyncio.wait_for(claim_run_step(conn, run_id, "s"), timeout=5)
            # The corrupt-row message identifies the offending (run_id, step) so an
            # operator can locate it; assert both are threaded through, not just the phrase.
            assert f"run_step ({run_id}, s) has unknown state 'bogus'" in str(exc.value)

    asyncio.run(_run())


def test_complete_run_step_rejects_non_json_result(migrated_url: str) -> None:
    async def _run() -> None:
        async with await _connect(migrated_url) as conn:
            run_id = await _seed_run(conn)
            claim = await asyncio.wait_for(claim_run_step(conn, run_id, "s"), timeout=5)
            assert claim.claimed is True
            # A non-JSON result is rejected with the run-step path (run_id + step) before
            # any UPDATE, so the claim stays RUNNING for a retry rather than storing junk.
            with pytest.raises(ValueError) as exc:
                await complete_run_step(conn, run_id, "s", (1, 2))  # ty: ignore[invalid-argument-type]
            assert f"run_steps[{run_id}].s.result contains non-JSON value tuple" in str(exc.value)

    asyncio.run(_run())
