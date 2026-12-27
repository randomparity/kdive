"""The saved position of console rotation: one ``console_cursors`` row per System (#3989).

``carry`` is raw guest text that may hold part of a secret, so it is never logged or returned.
"""

from __future__ import annotations

from uuid import UUID

from psycopg import AsyncConnection

from kdive.artifacts.console.rotation import RotationState

#: Where the first rotation of a System starts.
ZERO: RotationState = RotationState(
    plaintext_offset=0, carry=b"", next_index=0, boot_gen=0, boot_id=None
)


async def read_cursor(conn: AsyncConnection, system_id: UUID) -> RotationState:
    """Return the System's saved position, or :data:`ZERO` if there is none."""
    found = await conn.execute(
        "SELECT file_offset, held_back, next_index, generation, boot_id "
        "FROM console_cursors WHERE system_id = %s",
        (system_id,),
    )
    row = await found.fetchone()
    return ZERO if row is None else RotationState(*row)


async def save_cursor(conn: AsyncConnection, system_id: UUID, state: RotationState) -> None:
    """Save the position in the transaction that saves the rows of its parts."""
    await conn.execute(
        "INSERT INTO console_cursors "
        "(system_id, file_offset, held_back, next_index, generation, boot_id) "
        "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (system_id) DO UPDATE SET "
        "file_offset = EXCLUDED.file_offset, held_back = EXCLUDED.held_back, "
        "next_index = EXCLUDED.next_index, generation = EXCLUDED.generation, "
        "boot_id = EXCLUDED.boot_id",
        (
            system_id,
            state.plaintext_offset,
            state.carry,
            state.next_index,
            state.boot_gen,
            state.boot_id,
        ),
    )


async def delete_cursor(conn: AsyncConnection, system_id: UUID) -> None:
    """Delete the position and the text that it holds back."""
    await conn.execute("DELETE FROM console_cursors WHERE system_id = %s", (system_id,))
