"""Run explicitly by path. Move each recovered invariant into ordinary CI with #3921."""

import asyncio

from kdive.services.effects import EffectOperation
from tests.integration.ownership.cases import capacity, experiment
from tests.integration.ownership.converted import scene
from tests.integration.ownership.evidence import require_held
from tests.integration.ownership.resources import Bucket


def test_unsafe_capture_replay(migrated_url: str, bucket: Bucket) -> None:
    """Owned by #3943."""
    experiment(migrated_url, bucket, "after-write").require_safe()


def test_slot_released_during_teardown(migrated_url: str, authority_role_dsns) -> None:
    """Owned by #3941."""

    async def drive() -> None:
        async with (
            scene(migrated_url, authority_role_dsns, EffectOperation.TEARDOWN) as world,
            asyncio.TaskGroup() as tasks,
        ):
            tasks.create_task(world.work(delayed=True))
            await world.called()
            response = await capacity(world.pool, world.system, release=True)
            world.end_call()
            require_held(response)

    asyncio.run(drive())
