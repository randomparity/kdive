"""Decide which Allocations hold a slot, and its PCIe devices, on a host (ADR 0676).

An Allocation holds its slot while it is live. It also holds it after it ended, while one of its
Systems may still exist on the host: billing and the project's quota end with the lease, but the
slot returns only when the teardown is confirmed or an inspection showed that nothing was left.
Admission, promotion, ``resources.availability`` and the capacity gauge all count these rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import class_row

from kdive.domain.capacity.state import AllocationState
from kdive.domain.pcie import PCIeClaim

# A queued ``requested`` row holds only a queue position (ADR-0069). Counting it would block other
# grants and its own promotion, so this is not the set of non-terminal states.
OCCUPYING_ALLOCATION_STATES = (
    AllocationState.GRANTED,
    AllocationState.ACTIVE,
    AllocationState.RELEASING,
)
OCCUPYING_ALLOCATION_STATE_VALUES = [state.value for state in OCCUPYING_ALLOCATION_STATES]

# ``remaining`` lists the Systems that may still exist, with their last change that did anything. A
# change without a result is unfinished. A failed System is gone after a completed teardown,
# whatever its provision did. One without a change that did anything never had a guest if no
# System of its Allocation was ever ``ready`` (``active_started_at`` is not set); else it predates
# recorded changes, and only a successful teardown job shows that its guest went.
# This runs under the placement locks and nothing deletes old rows, so ``not_gone`` first drops the
# torn-down Systems and, unless ``resource_id`` or ``system_id`` is NULL, those of other hosts or
# other Systems. Only then is the last change of each looked up, by index.
REMAINING_SYSTEMS: LiteralString = """
not_gone AS (
    SELECT s.id, s.allocation_id, s.state, a.active_started_at
    FROM systems s
    JOIN allocations a ON a.id = s.allocation_id
    WHERE (s.state <> 'torn_down'
           OR s.id IN (SELECT system_id FROM effects WHERE closed_at IS NULL))
      AND (%(resource_id)s::uuid IS NULL OR a.resource_id = %(resource_id)s)
      AND (%(system_id)s::uuid IS NULL OR s.id = %(system_id)s)
), remaining AS (
    SELECT s.id AS system_id, s.allocation_id, c.operation, c.result, c.begun_at
    FROM not_gone s
    LEFT JOIN LATERAL (
        SELECT operation, result, begun_at
        FROM effects
        WHERE system_id = s.id AND result IS DISTINCT FROM 'nothing'
        ORDER BY begun_at DESC, id DESC
        LIMIT 1
    ) c ON true
    WHERE s.state <> 'failed'
       OR (c.operation IS NOT NULL
           AND (c.operation, c.result) IS DISTINCT FROM ('teardown', 'completed'))
       OR (c.operation IS NULL AND s.active_started_at IS NOT NULL
           AND NOT EXISTS (
               SELECT 1 FROM jobs j
               WHERE j.dedup_key = s.id::text || ':teardown' AND j.state = 'succeeded'
           ))
)
"""

_HOLDERS: LiteralString = f"""
WITH {REMAINING_SYSTEMS}
SELECT a.id AS allocation_id, a.resource_id, a.project, a.state,
       a.state = ANY(%(live)s) AS live, a.pcie_claim
FROM allocations a
WHERE a.resource_id IS NOT NULL
  AND (%(resource_id)s::uuid IS NULL OR a.resource_id = %(resource_id)s)
  AND (a.state = ANY(%(live)s) OR a.id IN (SELECT allocation_id FROM remaining))
"""


@dataclass(frozen=True, slots=True)
class SlotHolder:
    """One occupied slot; ``live`` is false when only an unfinished cleanup holds it."""

    allocation_id: UUID
    resource_id: UUID
    project: str
    state: str
    live: bool
    pcie_claim: list[PCIeClaim]


async def slot_holders(conn: AsyncConnection, resource_id: UUID | None = None) -> list[SlotHolder]:
    """Return the occupied slots of one host, or of every host, each exactly once.

    The answer decides a grant only while the caller holds the host's RESOURCE lock.
    """
    async with conn.cursor(row_factory=class_row(SlotHolder)) as cur:
        await cur.execute(
            _HOLDERS,
            {
                "live": OCCUPYING_ALLOCATION_STATE_VALUES,
                "resource_id": resource_id,
                "system_id": None,
            },
        )
        return await cur.fetchall()


def claimed_devices(holders: list[SlotHolder]) -> list[PCIeClaim]:
    """Return every PCIe device that ``holders`` keep from other Allocations."""
    return [device for holder in holders for device in holder.pcie_claim]
