"""Whether the kernel of a Run is the one in its System's guest (#3942, ADR 0902).

The saved steps of a Run are its history. Whether they still count follows from the recorded changes
of the System: an install belongs to the guest it was made in, and the last one replaces what an
earlier one left. All callers ask here, so that they give the same answer.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any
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


class KernelRefusal(StrEnum):
    """Why the guest is not known to hold the kernel of the Run, or no longer runs it."""

    INSTALL_FIRST = "install_first"
    GUEST_REPLACED = "guest_replaced"
    NOT_RECORDED = "install_not_recorded"
    OTHER_INSTALLED = "other_run_installed"
    OTHER_BOOTED = "other_run_booted"
    FAILED = "install_failed"
    UNFINISHED = "install_unfinished"
    UNKNOWN = UNKNOWN_RESULT_REASON

    @property
    def detail(self) -> str:
        return _ADVICE[self][0]

    @property
    def next_actions(self) -> list[str]:
        return list(_ADVICE[self][1])

    def error(self) -> CategorizedError:
        """Return the failure of a job that must not go on; a retry would not help."""
        return CategorizedError(
            self.detail,
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"reason": self.value},
            terminal=True,
        )


_ADVICE: dict[KernelRefusal, tuple[str, tuple[str, ...]]] = {
    KernelRefusal.INSTALL_FIRST: ("run must be installed before boot", ("runs.install",)),
    KernelRefusal.GUEST_REPLACED: (
        "the guest that this Run was installed in is gone; call runs.install when the System is "
        "ready",
        ("runs.install",),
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
    KernelRefusal.OTHER_BOOTED: (
        "another Run has booted its kernel in this System since; call runs.install and runs.boot "
        "again",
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
        "the result of the last install in this System is unknown, so the guest may hold parts of "
        "its kernel; call systems.reprovision to replace the guest, or systems.teardown to remove "
        "it",
        ("systems.reprovision", "systems.teardown"),
    ),
}


@dataclass(frozen=True, slots=True)
class GuestKernel:
    """How the kernel of one Run relates to its System's guest; ``None`` means that it is there."""

    boot: KernelRefusal | None  # why the Run may not boot
    attach: KernelRefusal | None  # why the guest does not run what this Run last booted

    def outdated(self) -> dict[str, JsonValue] | None:
        """Return ``data.steps_outdated``, or ``None`` if the saved steps still count."""
        if self.boot in (None, KernelRefusal.INSTALL_FIRST):
            return None
        return {
            "reason": self.boot.value,
            "detail": self.boot.detail,
            "next_actions": list[JsonValue](self.boot.next_actions),
        }


_IN_PLACE = GuestKernel(None, None)


async def guest_kernel(conn: AsyncConnection, run_id: UUID) -> GuestKernel:
    """Compare the Run's saved install with the recorded changes of its System.

    A caller that acts on the answer holds the System lock. Changes that are known to have done
    nothing are left out. An install that a provider-host authority applies later records no change,
    and its System cannot be reprovisioned, so its saved step always counts.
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
            return _IN_PLACE
        # A boot step is deleted when its Run asks for another install, so it follows the last one.
        await cur.execute(
            "SELECT e.operation, e.result, j.payload->>'run_id' AS run_id, "
            "b.run_id IS NOT NULL AS booted "
            "FROM effects e LEFT JOIN jobs j ON j.id = e.job_id "
            "LEFT JOIN run_steps b ON b.step = 'boot' AND b.run_id = (j.payload->>'run_id')::uuid "
            "WHERE e.system_id = (SELECT system_id FROM runs WHERE id = %s) "
            "AND e.operation IN ('install', 'provision', 'teardown') "
            "AND e.result IS DISTINCT FROM 'nothing' ORDER BY e.begun_at, e.id",
            (run_id,),
        )
        changes = await cur.fetchall()
    attach = _attach_refusal(changes, str(run_id), run["system"])
    boot = attach
    if run["system"] not in WITHOUT_GUEST and _is_unknown_install(changes[-1:]):
        boot = KernelRefusal.UNKNOWN
    elif run["install"] != RUN_STEP_SUCCEEDED:
        boot = KernelRefusal.INSTALL_FIRST
    elif attach in (None, KernelRefusal.OTHER_BOOTED):
        boot = _last_install_refusal(changes[-1], str(run_id))
    return GuestKernel(boot, attach)


def _is_install(change: dict[str, Any]) -> bool:
    return change["operation"] == EffectOperation.INSTALL


def _is_unknown_install(last: list[dict[str, Any]]) -> bool:
    return any(_is_install(change) and change["result"] == EffectResult.UNKNOWN for change in last)


def _attach_refusal(
    changes: list[dict[str, Any]], run_id: str, system_state: str | None
) -> KernelRefusal | None:
    since: list[dict[str, Any]] | None = None  # what followed the Run's last completed install
    for change in changes:
        if change["run_id"] == run_id and change["result"] == EffectResult.COMPLETED:
            since = []
        elif since is not None:
            since.append(change)
    if since is None:
        return KernelRefusal.NOT_RECORDED
    if system_state in WITHOUT_GUEST or not all(map(_is_install, since)):
        return KernelRefusal.GUEST_REPLACED
    if any(change["booted"] and change["run_id"] != run_id for change in since):
        return KernelRefusal.OTHER_BOOTED
    return None


def _last_install_refusal(last: dict[str, Any], run_id: str) -> KernelRefusal | None:
    if last["result"] is None:
        return KernelRefusal.UNFINISHED
    if last["result"] != EffectResult.COMPLETED:
        return KernelRefusal.FAILED
    return None if last["run_id"] == run_id else KernelRefusal.OTHER_INSTALLED
