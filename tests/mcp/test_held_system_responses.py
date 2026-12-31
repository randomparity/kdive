"""What callers are told while an unfinished change holds a System (#3940)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial
from typing import cast
from uuid import UUID, uuid4

import pytest
from psycopg_pool import AsyncConnectionPool

from kdive.domain.operations.jobs import JobKind, PowerAction
from kdive.jobs import queue
from kdive.jobs.payloads import Authorizing, PowerPayload
from kdive.mcp.tools import jobs as jobs_tools
from kdive.mcp.tools.lifecycle.control import registrar as control_tools
from kdive.mcp.tools.lifecycle.systems import view
from kdive.providers.core.resolver import ProviderResolver
from kdive.security.authz.context import RequestContext
from kdive.security.authz.rbac import Role
from kdive.serialization import JsonValue
from kdive.services.external_boot import (
    ExternalBootDenied,
    ExternalBootOperation,
    check_external_boot_admission,
)
from tests.mcp.systems_support import provider_resolver
from tests.reconciler.conftest import connect, seed_system
from tests.support.effects import (
    BOOT_1,
    BOOT_2,
    add_incarnation,
    end_owner,
    hold_system,
    local_binding,
)
from tests.support.worker_fence import register_worker

_CTX = RequestContext(
    principal="user-1", agent_session="s", projects=("proj",), roles={"proj": Role.OPERATOR}
)
_OP = ExternalBootOperation
_ADMITTED = {
    _OP.RUN_CREATE,
    _OP.RUN_BIND,
    _OP.RUN_CANCEL,
    _OP.SYSTEM_TEARDOWN,
    _OP.SYSTEM_WATCH_CRASH,
    _OP.ALLOCATION_RELEASE,
    _OP.OBSERVE_STRANDED_ACTIVATION,
}


def _recovery(
    system: UUID, *missing: str, step: str = "started", operation: str = "teardown"
) -> dict[str, object]:
    return {
        "object": f"systems/{system}",
        "operation": operation,
        "last_confirmed_step": f"{operation}_{step}",
        "missing_evidence": list(missing),
    }


def _shown(data: object) -> dict[str, JsonValue]:
    """Return ``data.recovery`` without its prose, checking that it names nothing private."""
    recovery = dict(cast(dict[str, dict[str, JsonValue]], data)["recovery"])
    assert not any(word in str(recovery) for word in ("holder-", "host-a", BOOT_1, BOOT_2))
    assert recovery.pop("next_step")
    return recovery


@pytest.mark.parametrize("operation", list(ExternalBootOperation))
def test_a_hold_refuses_every_operation_that_changes_the_system(
    migrated_url: str, authority_role_dsns: Callable[[str], str], operation: ExternalBootOperation
) -> None:
    async def drive() -> None:
        async with (
            await connect(migrated_url) as owner,
            await connect(authority_role_dsns("kdive_server")) as server,
        ):
            system = await seed_system(owner)
            await check_external_boot_admission(server, system, operation, project="proj")
            await hold_system(owner, system)
            if operation in _ADMITTED:
                await check_external_boot_admission(server, system, operation, project="proj")
                return
            with pytest.raises(ExternalBootDenied) as denied:
                await check_external_boot_admission(server, system, operation, project="proj")
            assert denied.value.details["reason"] == "system_held"
            assert _shown({"recovery": denied.value.recovery}) == _recovery(
                system, "worker_ended", "provider_idle"
            )

    asyncio.run(drive())


@pytest.mark.parametrize(
    ("operation", "owner_ended"),
    [("teardown", "worker_ended"), ("debug_detach", "service_ended")],
)
def test_a_refusal_the_waiting_job_and_the_system_all_show_the_recovery(
    migrated_url: str,
    authority_role_dsns: Callable[[str], str],
    operation: str,
    owner_ended: str,
) -> None:
    async def drive() -> None:
        async with (
            await connect(migrated_url) as owner,
            AsyncConnectionPool(authority_role_dsns("kdive_server"), min_size=1) as pool,
        ):
            system = await seed_system(owner)
            waiting = await queue.enqueue(
                owner,
                JobKind.POWER,
                PowerPayload(system_id=str(system), action=PowerAction.OFF),
                Authorizing(principal="user-1", agent_session="s", project="proj"),
                str(uuid4()),
            )

            async def reads() -> list[dict[str, JsonValue]]:
                job = await jobs_tools.wait_job(pool, _CTX, str(waiting.id), timeout_s=0)
                shown = await view.get_system(
                    pool, _CTX, str(system), resolver=ProviderResolver({})
                )
                return [job.data, shown.data]

            assert all("recovery" not in data for data in await reads())

            effect, holder = await hold_system(owner, system, operation=operation)
            # The System shows a call that a service is still making only after five minutes.
            await owner.execute(
                "UPDATE effects SET begun_at = begun_at - interval '6 minutes' WHERE id = %s",
                (effect,),
            )
            expected = partial(_recovery, system, operation=operation)
            refused = await control_tools.power_system(
                pool,
                _CTX,
                system_id=str(system),
                action=PowerAction.OFF.value,
                resolver=provider_resolver(),
            )
            assert refused.error_category == "conflict"
            assert refused.data["reason"] == "system_held"
            for data in [refused.data, *await reads()]:
                assert _shown(data) == expected(owner_ended, "provider_idle")

            await end_owner(owner, holder)
            for data in await reads():
                assert _shown(data) == expected("provider_idle")
            await add_incarnation(owner, "later", local_binding(boot_id=BOOT_2))
            await owner.execute("UPDATE effects SET returned_at = now() WHERE id = %s", (effect,))
            for data in await reads():
                assert _shown(data) == expected(step="call_returned")

            # A running job is not waiting, and an ended one shows only what it left itself.
            await register_worker(owner, "w")
            for state in ("running", "failed"):
                await owner.execute(
                    "UPDATE jobs SET state = %s, worker_id = 'w' WHERE id = %s", (state, waiting.id)
                )
                assert "recovery" not in (await reads())[0]
            # One whose worker died waits too, although it still reads as running.
            await owner.execute(
                "UPDATE jobs SET state = 'running', lease_expires_at = now() WHERE id = %s",
                (waiting.id,),
            )
            assert "recovery" in (await reads())[0]
            if operation == "debug_detach":  # no job leaves one
                return
            await owner.execute("UPDATE jobs SET state = 'failed' WHERE id = %s", (waiting.id,))
            await owner.execute("UPDATE effects SET job_id = %s", (waiting.id,))
            assert "recovery" in (await reads())[0]

    asyncio.run(drive())
