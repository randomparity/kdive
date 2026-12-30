"""See whether a local guest crashed, without changing it (#3989, ADR-0902).

The console text alone never counts, because a program in the guest can write it. A second sign has
to agree, and it comes from outside the guest's kernel log. This
protects against mistakes, not against a hostile root user in the guest, who can forge both signs:

- libvirt says that the guest has ended, or that it stopped after a panic;
- the guest's SSH server answered at the mark and no longer does; or
- where it did not answer at the mark, one virtual CPU spins and all others stand still, as after a
  panic without a dump. A guest with one CPU cannot give this sign.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import UUID

import libvirt

import kdive.config as config
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.local_libvirt.lifecycle.boot.owned_domain import require_owned_domain
from kdive.providers.local_libvirt.lifecycle.connect import real_ssh_connect
from kdive.providers.local_libvirt.settings import LIBVIRT_URI
from kdive.providers.ports.guest_crash import CrashAnswer, guest_not_running
from kdive.providers.shared.libvirt_xml import recorded_ssh_port
from kdive.providers.shared.runtime_paths import (
    console_log_path,
    overlay_path,
    read_boot_log,
    system_id_from_domain_name,
)

_RECORD = rb"^\[ *\d+\.\d+\](?:\[[^\]\n]*\])? "
_TIMED = re.compile(_RECORD, re.MULTILINE)
_PANIC = re.compile(_RECORD + rb"(?:---\[ end )?Kernel panic - not syncing", re.MULTILINE)
# The kernel that saves the dump. Its panic text often reaches only the dump, not the console.
_CRASH_KERNEL = re.compile(
    _RECORD + rb"(?:(?:Kernel c|C)ommand line: (?:[^\n]* )?elfcorehdr="
    rb"|(?:rtas )?fadump: Firmware-assisted dump is active)",
    re.MULTILINE,
)
_ENDED = {libvirt.VIR_DOMAIN_SHUTOFF_SHUTDOWN, libvirt.VIR_DOMAIN_SHUTOFF_CRASHED}
_SSH_AGAIN_S = 1.0
_CPU_WINDOW_S = 3.0
_SPINS = 0.5  # of the window; a busy host may give the guest less than all of it
_STANDS_STILL = 0.02


class LocalLibvirtGuestCrash:
    """The ``GuestCrashPort`` for guests of the local libvirt."""

    def __init__(
        self,
        *,
        connect: Callable[[], Any],
        ssh_answers: Callable[[str, int], bool] = real_ssh_connect,
        console_log: Callable[[UUID], Path] = console_log_path,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._connect = connect
        self._ssh_answers = ssh_answers
        self._console_log = console_log
        self._sleep = sleep

    @classmethod
    def from_env(cls) -> LocalLibvirtGuestCrash:
        return cls(connect=lambda: libvirt.open(config.require(LIBVIRT_URI)))

    def mark(self, domain_name: str) -> str:
        """Return the end of the console text, and whether the SSH server answers."""
        boot, text = self._console(domain_name)
        if _TIMED.search(text) is None:
            raise CategorizedError(
                "this guest was not crashed, because KDIVE could not see the crash: the console "
                "text of its current boot has no kernel message with a time. Check that the kernel "
                "writes to the serial console, and that it has CONFIG_PRINTK_TIME=y or the boot "
                "argument printk.time=1",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"reason": "crash_not_observable", "domain": domain_name},
                terminal=True,
            )

        def answers(domain: Any) -> bool:
            if domain.state()[0] != libvirt.VIR_DOMAIN_RUNNING:
                raise guest_not_running(domain_name)
            return self._ssh(domain)

        ssh = self._ask(domain_name, answers)
        return json.dumps({"boot": boot, "size": len(text), "ssh": ssh})

    def crashed_since(self, domain_name: str, mark: str) -> CrashAnswer:
        """Answer ``CRASHED`` only if the console and a second sign agree."""
        before = json.loads(mark)
        boot, text = self._console(domain_name)
        if boot != before["boot"] or len(text) < before["size"]:
            return CrashAnswer.UNKNOWN  # the host started this guest again
        text = text[before["size"] :]
        panicked = _PANIC.search(text) is not None
        if not panicked and _CRASH_KERNEL.search(text) is None:
            return CrashAnswer.NOT_SEEN

        def is_down(domain: Any) -> bool | None:
            state, reason = domain.state()
            if state == libvirt.VIR_DOMAIN_CRASHED:
                return True
            if state == libvirt.VIR_DOMAIN_SHUTOFF:
                return reason in _ENDED
            if state != libvirt.VIR_DOMAIN_RUNNING:
                return False
            if before["ssh"]:
                return self._ssh_is_silent(domain)
            if len(domain.vcpus()[0]) == 1:
                return None  # its CPU also spins when the guest is only busy
            return panicked and self._one_cpu_spins(domain)

        down = self._ask(domain_name, is_down)
        if down is None:
            return CrashAnswer.UNKNOWN
        return CrashAnswer.CRASHED if down else CrashAnswer.NOT_SEEN

    def _console(self, domain_name: str) -> tuple[str, bytes]:
        system_id = system_id_from_domain_name(domain_name)
        if system_id is None:
            raise CategorizedError(
                f"domain {domain_name!r} is not the guest of a System",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"domain": domain_name},
            )
        return read_boot_log(self._console_log(system_id))

    def _ask[T](self, domain_name: str, question: Callable[[Any], T]) -> T:
        try:
            conn = self._connect()
            try:
                domain = conn.lookupByName(domain_name)
                require_owned_domain(domain.XMLDesc(0), domain_name, overlay_path)
                return question(domain)
            finally:
                with suppress(libvirt.libvirtError):
                    conn.close()
        except libvirt.libvirtError as exc:
            raise CategorizedError(
                "libvirt could not say how the guest is",
                category=ErrorCategory.CONTROL_FAILURE,
                details={"domain": domain_name},
            ) from exc

    def _ssh(self, domain: Any) -> bool:
        port = recorded_ssh_port(domain.XMLDesc(0))
        try:
            return port is not None and self._ssh_answers("127.0.0.1", port)
        except OSError:
            return False

    def _ssh_is_silent(self, domain: Any) -> bool:
        """Whether two questions got no answer; a busy server may miss one."""
        if self._ssh(domain):
            return False
        self._sleep(_SSH_AGAIN_S)
        return not self._ssh(domain)

    def _one_cpu_spins(self, domain: Any) -> bool:
        """Whether one virtual CPU used most of a few seconds, and the others none of them."""
        before = [cpu[2] for cpu in domain.vcpus()[0]]
        self._sleep(_CPU_WINDOW_S)
        used = sorted(
            (cpu[2] - old) / (_CPU_WINDOW_S * 1e9)
            for cpu, old in zip(domain.vcpus()[0], before, strict=True)
        )
        return used[-1] >= _SPINS and all(share <= _STANDS_STILL for share in used[:-1])
