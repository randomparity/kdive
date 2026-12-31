"""What provider calls leave on a fake guest, for a test to read and to script (#3942, #3989)."""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from typing import Literal

from kdive.providers.ports.lifecycle import InstallRequest

PANIC = b"Kernel panic - not syncing: NMI\n"


@dataclass(frozen=True, slots=True)
class BootScript:
    """What a guest does at each boot, until it gets another script or is replaced."""

    console: bytes | None = b"kdive-ready\n"  # None: the log of this boot is missing
    ready: bool = True
    debugger: bool = True  # whether the gdbstub answers
    # The kernel that comes up: the installed one, the one that ran before, or any other.
    kernel: Literal["installed", "previous"] | InstallRequest = "installed"
    # What a crash call does: the guest panics and then stops, turns off or restarts, or it ignores
    # the call.
    crash: Literal["stops", "turns_off", "restarts", "ignored"] = "stops"
    crash_visible: bool = True  # whether the provider can tell that the guest crashed


@dataclass(frozen=True, slots=True)
class FakeGuest:
    """A kernel is named by the request that delivered it; ``None`` is the one in the image."""

    staged: InstallRequest | None = None
    installed: InstallRequest | None = None
    running: InstallRequest | None = None
    # Rises with each boot and with each new guest of the same name, and never goes back.
    generation: int = 0
    # The generation in which the guest got its power, or None while it is off. A hot-plugged device
    # lasts as long as this value. An off guest keeps ``running`` and ``booted`` of its last boot.
    power: int | None = 0
    gone: bool = False  # torn down here, so late work finds nothing to change
    script: BootScript = BootScript()
    booted: BootScript = BootScript()  # the script of the current boot
    logs: tuple[tuple[int, bytes], ...] = ()  # by generation, oldest first
    crashes: int = 0  # never goes back, as the generation
    root_moved: bool = False  # by a disk-only snapshot: its root disk is another file now
    stopped: bool = False  # by a crash, although it still has its power
    dumped: tuple[int, int] | None = None  # the boot and the crash whose core kdump keeps on disk
    # When that core was written, seconds since the epoch. Not compared between guests.
    dumped_at: float | None = field(default=None, compare=False)
    dumping: bool = False  # the guest is still on and writes its dump

    def wrote(self, text: bytes) -> FakeGuest:
        """Return the guest after its current boot added ``text`` to its log."""
        return replace(self, logs=(*self.logs, (self.generation, text)))

    def crashed(self) -> FakeGuest:
        """Return the guest after a crash call; one that is stopped already cannot crash again."""
        if self.gone or self.stopped or self.power is None or self.booted.crash == "ignored":
            return self
        crash = self.crashes + 1
        guest = replace(
            self.wrote(PANIC),
            crashes=crash,
            stopped=True,
            dumped=(self.generation, crash),
            dumped_at=time.time(),
        )
        if self.booted.crash == "turns_off":
            return replace(guest, power=None)
        return guest.started() if self.booted.crash == "restarts" else guest

    def powered_on(self) -> FakeGuest:
        """Return the guest after a power-on, which changes nothing if it is on already."""
        return self.started() if self.power is None else self

    def started(self) -> FakeGuest:
        """Return the guest after it left its last boot for a new one; one that is gone stays."""
        if self.gone:
            return self
        kernel = self.script.kernel
        if kernel == "installed":
            kernel = self.installed
        elif kernel == "previous":
            kernel = self.running
        generation = self.generation + 1
        log = self.script.console
        return replace(
            self,
            running=kernel,
            generation=generation,
            power=generation if self.power is None else self.power,
            booted=self.script,
            stopped=False,
            logs=self.logs if log is None else (*self.logs, (generation, log)),
        )
