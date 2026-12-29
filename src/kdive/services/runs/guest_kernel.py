"""Whether the kernel of a Run is the one in its System's guest (#3942, ADR 0902).

The saved steps of a Run are its history. Whether they still count follows from the recorded changes
of the System: an install belongs to the guest it was made in, and the last one replaces what an
earlier one left. All callers ask here, so that they give the same answer.
"""

from __future__ import annotations

from enum import StrEnum
from itertools import takewhile
from typing import Any, LiteralString
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from kdive.domain.capacity.state import SystemState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.rules import TERMINAL_SYSTEM_STATES
from kdive.domain.lifecycle.run_steps import RUN_STEP_SUCCEEDED
from kdive.serialization import JsonValue
from kdive.services.effects import UNKNOWN_RESULT_REASON, EffectOperation, EffectResult

# In these states a System has no guest, or another job is about to remove it or to create one.
WITHOUT_GUEST = frozenset(
    {
        SystemState.PROVISIONING,
        SystemState.REPROVISIONING,
        SystemState.TEARING_DOWN,
        *TERMINAL_SYSTEM_STATES,
    }
)
# The gdb of a server start that ended without letting go of the guest. Nobody recorded how it left:
# a halted guest may run now, and a running one may still have breakpoints. An install does not
# settle that, because one without modules leaves the guest as it is, so these rows are put last.
_GDB_LOST: LiteralString = (
    "(e.operation = 'debug_attach' AND e.result = 'completed' "
    "AND service_run_ended(e.service_run) AND NOT EXISTS ("
    "SELECT 1 FROM effects gone WHERE gone.system_id = e.system_id "
    "AND gone.begun_at > e.begun_at AND gone.result IS DISTINCT FROM 'nothing' "
    "AND (gone.operation IN ('provision', 'teardown') "
    "OR (gone.operation = 'debug_detach' AND gone.service_run = e.service_run))))"
)
_RESULT: LiteralString = f"CASE WHEN {_GDB_LOST} THEN 'unknown' ELSE e.result END AS result"
_ORDER: LiteralString = f"ORDER BY {_GDB_LOST}, e.begun_at, e.id"
# The changes that say what is in the guest. A known boot, power action, SysRq command or debugger
# call leaves its kernel there. An unknown debugger call counts until the process that ran the guest
# has ended. Only a power-off and a boot end it: a cycle, a reset and a power-on may keep it.
_COUNTS: LiteralString = (
    "(e.operation IN ('install', 'provision', 'teardown') OR (e.result = 'unknown' AND e.operation "
    "IN ('boot', 'power_on', 'power_off', 'power_cycle', 'power_reset', 'diagnostic_sysrq')) "
    "OR (((e.result = 'unknown' AND starts_with(e.operation, 'debug_')) "
    f"OR {_GDB_LOST}) AND NOT EXISTS ("
    "SELECT 1 FROM effects later WHERE later.system_id = e.system_id "
    "AND later.begun_at > e.begun_at AND later.operation IN ('power_off', 'boot') "
    "AND later.result = 'completed'))) "
    "AND e.result IS DISTINCT FROM 'nothing'"
)
_GONE = frozenset({SystemState.TEARING_DOWN, *TERMINAL_SYSTEM_STATES})


class KernelRefusal(StrEnum):
    """Why the guest is not known to hold the kernel of the Run."""

    INSTALL_FIRST = "install_first"
    GUEST_REPLACED = "guest_replaced"
    NO_GUEST = "guest_not_ready"
    SYSTEM_GONE = "system_gone"
    CRASHED = "system_crashed"
    NOT_RECORDED = "install_not_recorded"
    OTHER_INSTALLED = "other_run_installed"
    FAILED = "install_failed"
    UNFINISHED = "install_unfinished"
    UNKNOWN = UNKNOWN_RESULT_REASON
    UNKNOWN_DEBUGGER = "debugger_result_unknown"

    @property
    def detail(self) -> str:
        return _ADVICE[self][0]

    @property
    def next_actions(self) -> list[str]:
        return list(_ADVICE[self][1])

    def outdated(self) -> dict[str, JsonValue]:
        """Return ``data.steps_outdated`` for a Run whose saved install does not count."""
        return {
            "reason": self.value,
            "detail": self.detail,
            "next_actions": list[JsonValue](self.next_actions),
        }

    def error(self) -> CategorizedError:
        """Return the failure of a job that must not go on. Its category is never retried."""
        return CategorizedError(
            self.detail,
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"reason": self.value},
        )


_ADVICE: dict[KernelRefusal, tuple[str, tuple[str, ...]]] = {
    KernelRefusal.INSTALL_FIRST: ("run must be installed before boot", ("runs.install",)),
    KernelRefusal.GUEST_REPLACED: (
        "the guest that this Run was installed in is gone; call runs.install again",
        ("runs.install",),
    ),
    KernelRefusal.NO_GUEST: (
        "the System of this Run has no guest yet; see systems.get, and call runs.install when the "
        "System is ready",
        ("systems.get", "runs.install"),
    ),
    KernelRefusal.SYSTEM_GONE: (
        "the System of this Run is gone; call runs.create for a new Run, which can reuse the build "
        "through build_ref",
        ("runs.create",),
    ),
    KernelRefusal.CRASHED: (
        "this System was asked to crash, so its guest takes no new kernel and no boot; see "
        "systems.get, save what you need, and then call systems.teardown, or systems.reprovision "
        "while the System is still crashing",
        ("systems.get", "systems.teardown"),
    ),
    KernelRefusal.NOT_RECORDED: (
        "this Run was installed by an older version, which did not record in which guest; call "
        "runs.install again",
        ("runs.install",),
    ),
    KernelRefusal.OTHER_INSTALLED: (
        "another Run has installed its kernel in this System since; call runs.install again",
        ("runs.install",),
    ),
    KernelRefusal.FAILED: (
        "a later install in this System failed and may have left parts of its kernel; call "
        "runs.install again",
        ("runs.install",),
    ),
    KernelRefusal.UNFINISHED: (
        "another install in this System has not finished; see systems.get, and call runs.install "
        "when it has",
        ("systems.get", "runs.install"),
    ),
    KernelRefusal.UNKNOWN: (
        "the result of the last install, boot, power action or SysRq command in this System is "
        "unknown, and so is the state of the guest; call systems.reprovision to replace the "
        "guest, or systems.teardown to remove it",
        ("systems.reprovision", "systems.teardown"),
    ),
    KernelRefusal.UNKNOWN_DEBUGGER: (
        "the result of a debugger call in this System is unknown, or the server was lost while gdb "
        "was attached to it, and so the state of the guest is unknown; call runs.boot with "
        "force=true or control.power with action off, which both end the process that runs the "
        "guest, or call systems.reprovision or systems.teardown",
        ("runs.boot", "control.power", "systems.reprovision", "systems.teardown"),
    ),
}
# The state of the guest is unknown, so nothing may be installed in it.
GUEST_UNKNOWN = frozenset({KernelRefusal.UNKNOWN, KernelRefusal.UNKNOWN_DEBUGGER})


def guest_refusal(system: SystemState | str) -> KernelRefusal | None:
    """Return why no kernel can be installed in the System now, or ``None`` if it has a guest."""
    if system in _GONE:
        return KernelRefusal.SYSTEM_GONE
    return KernelRefusal.NO_GUEST if system in WITHOUT_GUEST else None


def crash_refusal(system: SystemState | str) -> KernelRefusal | None:
    """Return the refusal to change a guest that was asked to crash, or ``None`` for another one.

    The kernel of its Run is still the one in the guest, so ``kernel_refusal`` does not say this.
    """
    asked = system in (SystemState.CRASHING, SystemState.CRASHED)
    return KernelRefusal.CRASHED if asked else None


async def kernel_refusal(
    conn: AsyncConnection, run_id: UUID, *, ends_process: bool = False
) -> KernelRefusal | None:
    """Return why the guest does not hold the kernel of the Run, or ``None`` if it does.

    A caller that acts on the answer holds the System lock. Changes that are known to have done
    nothing are left out. An install that a provider-host authority applies later records no change,
    and its System cannot be reprovisioned, so its saved step always counts. ``ends_process`` is as
    in :func:`guest_unknown`.
    """
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT s.state AS system, i.state AS install, "
            "i.result->>'authority_instance' IS NOT NULL AS for_authority "
            "FROM runs r LEFT JOIN systems s ON s.id = r.system_id "
            "LEFT JOIN run_steps i ON i.run_id = r.id AND i.step = 'install' WHERE r.id = %s",
            (run_id,),
        )
        run = await cur.fetchone()
        if run is None or run["for_authority"]:
            return None
        await cur.execute(
            f"SELECT e.operation, {_RESULT}, j.payload->>'run_id' = %s AS own "
            "FROM effects e LEFT JOIN jobs j ON j.id = e.job_id "
            "WHERE e.system_id = (SELECT system_id FROM runs WHERE id = %s) "
            f"AND {_COUNTS} {_ORDER}",
            (str(run_id), run_id),
        )
        changes = _seen_by(await cur.fetchall(), ends_process)
    no_guest = guest_refusal(run["system"])
    if no_guest is None and (unknown := _unknown(changes)) is not None:
        return unknown
    if run["install"] != RUN_STEP_SUCCEEDED:
        return no_guest or KernelRefusal.INSTALL_FIRST
    return no_guest or _later_change_refusal(changes)


async def guest_unknown(
    conn: AsyncConnection, system_id: UUID, *, ends_process: bool = False
) -> KernelRefusal | None:
    """Return the refusal for a System whose guest an unknown change left in an unknown state.

    A guest whose gdb was lost with its server counts as one after an unknown debugger call.

    ``ends_process`` says that the caller ends the process that runs the guest, and with it whatever
    an unknown debugger call left there. After other unknown changes it is refused like the rest.
    """
    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            f"SELECT e.operation, {_RESULT} FROM effects e WHERE e.system_id = %s AND {_COUNTS} "
            f"{_ORDER}",
            (system_id,),
        )
        return _unknown(_seen_by(await cur.fetchall(), ends_process))


def _seen_by(changes: list[dict[str, Any]], ends_process: bool) -> list[dict[str, Any]]:
    return [change for change in changes if not (ends_process and _is_debugger(change))]


def _unknown(changes: list[dict[str, Any]]) -> KernelRefusal | None:
    """Judge by the unknown changes at the end; the stricter refusal wins over the debugger's."""
    last = list(takewhile(_is_unknown, reversed(changes)))
    if not last:
        return None
    only_debugger = all(map(_is_debugger, last))
    return KernelRefusal.UNKNOWN_DEBUGGER if only_debugger else KernelRefusal.UNKNOWN


def _is_debugger(change: dict[str, Any]) -> bool:
    return change["operation"].startswith("debug_")


def _is_unknown(change: dict[str, Any]) -> bool:
    # An unknown change that made or removed the guest fails or keeps the System by itself.
    made_or_removed = (EffectOperation.PROVISION, EffectOperation.TEARDOWN)
    return change["operation"] not in made_or_removed and change["result"] == EffectResult.UNKNOWN


def _is_install(change: dict[str, Any]) -> bool:
    return change["operation"] == EffectOperation.INSTALL


def _later_change_refusal(changes: list[dict[str, Any]]) -> KernelRefusal | None:
    """Judge by what followed the last completed install of the Run."""
    later: list[dict[str, Any]] | None = None
    for change in changes:
        if change["own"] and change["result"] == EffectResult.COMPLETED:
            later = []
        elif later is not None:
            later.append(change)
    if later is None:
        return KernelRefusal.NOT_RECORDED
    if not later:
        return None
    if not all(map(_is_install, later)):
        return KernelRefusal.GUEST_REPLACED
    result = later[-1]["result"]
    if result is None:
        return KernelRefusal.UNFINISHED
    if result != EffectResult.COMPLETED:
        return KernelRefusal.FAILED
    return KernelRefusal.OTHER_INSTALLED
