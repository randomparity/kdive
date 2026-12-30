"""A local guest counts as crashed only if the console and a second sign agree (#3989).

The console texts and the readings of libvirt are those of real guests on KVM, shortened.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import libvirt
import pytest

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.local_libvirt.lifecycle.guest_crash import LocalLibvirtGuestCrash
from kdive.providers.ports.guest_crash import CrashAnswer
from kdive.providers.shared.runtime_paths import console_boot_marker_path
from tests.providers.local_libvirt.fakes import owned_domain_xml

_SYSTEM = uuid4()
_NAME = f"kdive-{_SYSTEM}"
_LIVE = b"[   10.000000] systemd[1]: Started.\r\nkdive login: "
_PANIC = (
    b"[   68.764322] Uhhuh. NMI received for unknown reason 30 on CPU 0.\r\n"
    b"[   68.764322] Kernel panic - not syncing: NMI: Not continuing\r\n"
    b"[   68.764322] ---[ end Kernel panic - not syncing: NMI: Not continuing ]---\r\n"
)
_KDUMP = (
    b"[    0.000000] Linux version 6.19.10 (mockbuild)\r\n"
    b"[    0.000000] Command line: elfcorehdr=0x6d000000 console=ttyS0 rw\r\n"
)
_KDUMP_POWER = (
    b"[    0.000000][    T0] Kernel command line: root=/dev/vda elfcorehdr=0x9f00000 ro\n"
)
_FADUMP = b"[    0.000000] rtas fadump: Firmware-assisted dump is active.\n"
_NMI_IGNORED = b"[   67.900261] Dazed and confused, but trying to continue\r\n"
_RESTARTED = b"[    0.000000] Linux version 6.19.10\r\n[    0.000000] Command line: ro\r\n"
_FORGED = b"[   73.801948] [   99.000000] Kernel panic - not syncing: forged\r\n"

_RUNS = (libvirt.VIR_DOMAIN_RUNNING, libvirt.VIR_DOMAIN_RUNNING_BOOTED)
_PANICKED = (libvirt.VIR_DOMAIN_CRASHED, libvirt.VIR_DOMAIN_CRASHED_PANICKED)
_SHUT_DOWN = (libvirt.VIR_DOMAIN_SHUTOFF, libvirt.VIR_DOMAIN_SHUTOFF_SHUTDOWN)
_CRASH_OFF = (libvirt.VIR_DOMAIN_SHUTOFF, libvirt.VIR_DOMAIN_SHUTOFF_CRASHED)
_DESTROYED = (libvirt.VIR_DOMAIN_SHUTOFF, libvirt.VIR_DOMAIN_SHUTOFF_DESTROYED)
_PAUSED = (libvirt.VIR_DOMAIN_PAUSED, libvirt.VIR_DOMAIN_PAUSED_USER)

_XML = owned_domain_xml(
    _SYSTEM,
    os=(
        "<qemu:commandline xmlns:qemu='http://libvirt.org/schemas/domain/qemu/1.0'>"
        "<qemu:arg value='-netdev'/>"
        "<qemu:arg value='user,id=n,hostfwd=tcp:127.0.0.1:2222-:22'/>"
        "</qemu:commandline>"
    ),
)


class _Host:
    """The host as libvirt and the forwarded SSH port show it."""

    def __init__(self, folder: Path) -> None:
        self.log = folder / "guest.log"
        self.status: tuple[int, int] = _RUNS
        self.ssh = True
        self.ssh_misses = 0
        self.xml = _XML
        self.shares = [0.003, 0.003]  # of the window, by virtual CPU
        self.times = [5_000_000_000, 7_000_000_000]
        self.fails = False
        self.port = LocalLibvirtGuestCrash(
            connect=lambda: self,
            ssh_answers=self.answers,
            console_log=lambda _system: self.log,
            sleep=self.sleep,
        )
        self.start(_LIVE)

    def start(self, text: bytes) -> None:
        self.log.write_bytes(text)
        console_boot_marker_path(self.log).write_text(uuid4().hex)

    def prints(self, text: bytes) -> None:
        with self.log.open("ab") as log:
            log.write(text)

    def answers(self, host: str, port: int) -> bool:
        assert (host, port) == ("127.0.0.1", 2222)
        if self.status != _RUNS:
            raise ConnectionRefusedError
        if self.ssh_misses:
            self.ssh_misses -= 1
            return False
        return self.ssh

    def sleep(self, seconds: float) -> None:
        self.times = [
            time + int(share * seconds * 1e9)
            for time, share in zip(self.times, self.shares, strict=True)
        ]

    def lookupByName(self, name: str) -> Any:  # noqa: N802 - libvirt's name
        assert name == _NAME
        if self.fails:
            raise libvirt.libvirtError("no answer")
        return self

    def XMLDesc(self, _flags: int) -> str:  # noqa: N802 - libvirt's name
        return self.xml

    def state(self) -> list[int]:
        return list(self.status)

    def vcpus(self) -> Any:
        return [(n, 1, time, 0) for n, time in enumerate(self.times)], []

    def close(self) -> int:
        return 0


@pytest.fixture
def host(tmp_path: Path) -> _Host:
    return _Host(tmp_path)


@pytest.mark.parametrize("text", [_PANIC, _KDUMP, _KDUMP_POWER, _FADUMP])
@pytest.mark.parametrize("state", [_PANICKED, _SHUT_DOWN, _CRASH_OFF])
def test_a_guest_that_ended_after_crash_text_crashed(
    host: _Host, text: bytes, state: tuple[int, int]
) -> None:
    mark = host.port.mark(_NAME)
    host.prints(text)
    host.status = state
    assert host.port.crashed_since(_NAME, mark) is CrashAnswer.CRASHED


@pytest.mark.parametrize("text", [_PANIC, _KDUMP, _KDUMP_POWER, _FADUMP])
def test_a_guest_whose_ssh_server_went_silent_after_crash_text_crashed(
    host: _Host, text: bytes
) -> None:
    mark = host.port.mark(_NAME)
    host.prints(text)
    assert host.port.crashed_since(_NAME, mark) is CrashAnswer.NOT_SEEN, "it still answers"
    host.ssh = False
    assert host.port.crashed_since(_NAME, mark) is CrashAnswer.CRASHED


def test_one_missed_answer_of_the_ssh_server_is_not_silence(host: _Host) -> None:
    mark = host.port.mark(_NAME)
    host.prints(_PANIC)
    host.ssh_misses = 1
    assert host.port.crashed_since(_NAME, mark) is CrashAnswer.NOT_SEEN


@pytest.mark.parametrize(
    ("text", "shares", "answer"),
    [
        (_PANIC, [1.0, 0.003], CrashAnswer.CRASHED),
        (_PANIC, [0.003, 0.6], CrashAnswer.CRASHED),
        (_PANIC, [0.003, 0.003], CrashAnswer.NOT_SEEN),  # idle
        (_PANIC, [1.0, 0.1], CrashAnswer.NOT_SEEN),
        (_KDUMP, [1.0, 0.003], CrashAnswer.NOT_SEEN),  # a crash kernel works, it does not spin
    ],
)
@pytest.mark.parametrize("xml", [_XML, owned_domain_xml(_SYSTEM)])
def test_without_ssh_the_virtual_cpus_are_the_second_sign(
    host: _Host, text: bytes, shares: list[float], answer: CrashAnswer, xml: str
) -> None:
    host.ssh, host.xml = False, xml
    mark = host.port.mark(_NAME)
    host.prints(text)
    host.shares = shares
    assert host.port.crashed_since(_NAME, mark) is answer


@pytest.mark.parametrize(
    ("state", "answer"), [(_RUNS, CrashAnswer.UNKNOWN), (_SHUT_DOWN, CrashAnswer.CRASHED)]
)
def test_a_guest_with_one_busy_cpu_needs_another_sign(
    host: _Host, state: tuple[int, int], answer: CrashAnswer
) -> None:
    host.ssh, host.shares, host.times = False, [1.0], [5_000_000_000]
    mark = host.port.mark(_NAME)
    assert host.port.crashed_since(_NAME, mark) is CrashAnswer.NOT_SEEN, "no crash text yet"
    host.prints(_PANIC)
    host.status = state
    assert host.port.crashed_since(_NAME, mark) is answer


def test_spinning_cpus_do_not_replace_an_ssh_server_that_still_answers(host: _Host) -> None:
    mark = host.port.mark(_NAME)
    host.prints(_PANIC)
    host.shares = [1.0, 0.0]
    assert host.port.crashed_since(_NAME, mark) is CrashAnswer.NOT_SEEN


@pytest.mark.parametrize("text", [b"", _NMI_IGNORED, _RESTARTED, _FORGED])
@pytest.mark.parametrize("state", [_RUNS, _SHUT_DOWN, _PANICKED])
def test_no_state_of_the_guest_counts_without_crash_text(
    host: _Host, text: bytes, state: tuple[int, int]
) -> None:
    mark = host.port.mark(_NAME)
    host.prints(text)
    host.status, host.ssh, host.shares = state, False, [1.0, 0.0]
    assert host.port.crashed_since(_NAME, mark) is CrashAnswer.NOT_SEEN


@pytest.mark.parametrize("state", [_DESTROYED, _PAUSED])
def test_a_guest_that_the_host_stopped_gives_no_second_sign(
    host: _Host, state: tuple[int, int]
) -> None:
    mark = host.port.mark(_NAME)
    host.prints(_PANIC)
    host.status = state
    assert host.port.crashed_since(_NAME, mark) is CrashAnswer.NOT_SEEN


def test_crash_text_from_before_the_mark_does_not_count(host: _Host) -> None:
    host.prints(_PANIC)
    mark = host.port.mark(_NAME)
    host.status = _SHUT_DOWN
    assert host.port.crashed_since(_NAME, mark) is CrashAnswer.NOT_SEEN


def test_nothing_is_known_after_the_host_started_the_guest_again(host: _Host) -> None:
    mark = host.port.mark(_NAME)
    host.start(_LIVE + _PANIC)
    host.status = _SHUT_DOWN
    assert host.port.crashed_since(_NAME, mark) is CrashAnswer.UNKNOWN


@pytest.mark.parametrize("state", [_PANICKED, _SHUT_DOWN, _PAUSED])
def test_a_guest_that_does_not_run_cannot_be_marked(host: _Host, state: tuple[int, int]) -> None:
    host.status = state
    with pytest.raises(CategorizedError) as refused:
        host.port.mark(_NAME)
    assert refused.value.details["reason"] == "guest_not_running"


@pytest.mark.parametrize(
    "text", [b"", b"kdive login: ", b"Linux version 6.19.10\r\nCommand line: ro\r\n"]
)
def test_a_guest_without_timed_kernel_messages_cannot_be_observed(host: _Host, text: bytes) -> None:
    host.start(text)
    with pytest.raises(CategorizedError) as refused:
        host.port.mark(_NAME)
    assert refused.value.terminal
    assert refused.value.details["reason"] == "crash_not_observable"
    assert "CONFIG_PRINTK_TIME" in str(refused.value)


def test_a_failing_libvirt_is_an_error_and_not_an_answer(host: _Host) -> None:
    mark = host.port.mark(_NAME)
    host.prints(_PANIC)
    host.fails = True
    for ask in (lambda: host.port.mark(_NAME), lambda: host.port.crashed_since(_NAME, mark)):
        with pytest.raises(CategorizedError) as failed:
            ask()
        assert failed.value.category is ErrorCategory.CONTROL_FAILURE


def test_only_the_guest_of_a_system_can_be_asked(host: _Host) -> None:
    with pytest.raises(CategorizedError, match="not the guest of a System"):
        host.port.mark("other")


def test_the_mark_names_the_boot_and_the_end_of_the_console(host: _Host) -> None:
    mark = json.loads(host.port.mark(_NAME))
    boot = console_boot_marker_path(host.log).read_text()
    assert mark == {"boot": boot, "size": len(_LIVE), "ssh": True}
