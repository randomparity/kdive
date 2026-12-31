"""LocalLibvirtControl provider tests — injected fake conn, no live host."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import libvirt
import pytest

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import PowerAction
from kdive.domain.operations.sysrq import SYSRQ_HEADERS
from kdive.providers.local_libvirt.lifecycle import control as control_module
from kdive.providers.local_libvirt.lifecycle.control import LocalLibvirtControl
from kdive.providers.local_libvirt.settings import LIBVIRT_TCG_DEADLINE_MULTIPLIER
from kdive.providers.shared.runtime_paths import domain_name_for
from tests.providers.local_libvirt.fakes import (
    FakeConsoleStream,
    FakeDomain,
    FakeLibvirtConn,
    libvirt_error,
    owned_domain_xml,
)

_SYSTEM_ID = uuid4()
_NAME = domain_name_for(_SYSTEM_ID)
_OWNER = str(_SYSTEM_ID)


def _xml(
    *,
    domain_type: str | None = "kvm",
    os: str = '<os><type arch="x86_64" machine="q35">hvm</type></os>',
) -> str:
    """The System's own definition, with the domain type and ``<os>`` the adapter reads."""
    opening = "<domain>" if domain_type is None else f'<domain type="{domain_type}">'
    return owned_domain_xml(_SYSTEM_ID, os=os).replace("<domain>", opening, 1)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _control(
    domain: FakeDomain | None, *, clock: _Clock | None = None
) -> tuple[LocalLibvirtControl, FakeDomain | None]:
    lookup = {domain.domain_name: domain} if domain is not None else {}
    conn = FakeLibvirtConn(lookup=lookup)
    # The ADR-0576 truncate is observable through the same call log the fake domain keeps.
    target = domain

    def _prepare(name: str) -> None:
        if target is not None:
            target.calls.append("prepare")

    seams: dict[str, Any] = {"sleep": clock.sleep, "clock": clock} if clock is not None else {}
    control = LocalLibvirtControl(
        connect=lambda: conn,
        prepare_console=_prepare,
        ensure_event_loop=lambda: target.calls.append("ensure") if target is not None else None,
        **seams,
    )
    return control, domain


@pytest.mark.parametrize(
    ("action", "expected_calls"),
    [
        # ADR-0576: a power-on that starts a stopped domain truncates its console first, so
        # the new boot window never carries the prior boot's bytes.
        (PowerAction.ON, ["prepare", "create"]),
        (PowerAction.OFF, []),  # already SHUTOFF is an achieved target state
        (PowerAction.RESET, ["reset"]),
        (PowerAction.CYCLE, ["reboot"]),
        # #1254: resume must call virDomainResume, NOT reboot (which would destroy paused state).
        (PowerAction.RESUME, ["resume"]),
    ],
)
def test_power_maps_to_libvirt_call(action: PowerAction, expected_calls: list[str]) -> None:
    domain = FakeDomain(domain_name=_NAME, system_id=_OWNER, xml_desc=_xml())
    control, domain = _control(domain)
    control.power(_NAME, action)
    assert domain is not None and domain.calls == expected_calls


def test_power_on_running_domain_never_truncates() -> None:
    # A no-op power-on of an already-running guest must not wipe its live boot window
    # (ADR-0576): the OPERATION_INVALID from create stays swallowed and no truncate ran.
    domain = FakeDomain(
        domain_name=_NAME,
        system_id=_OWNER,
        xml_desc=_xml(),
        active=True,
        raise_on={"create": libvirt.VIR_ERR_OPERATION_INVALID},
    )
    control, domain = _control(domain)
    control.power(_NAME, PowerAction.ON)  # no raise
    assert domain is not None and domain.calls == ["create"]


def test_power_off_running_guest_requests_clean_shutdown() -> None:
    domain = FakeDomain(domain_name=_NAME, system_id=_OWNER, xml_desc=_xml(), active=True)
    control, _ = _control(domain)
    control.power(_NAME, PowerAction.OFF)
    assert domain.calls == ["shutdown"]


@pytest.mark.parametrize(("domain_type", "expected_s"), [("kvm", 60.0), ("qemu", 120.0)])
def test_power_off_timeout_uses_domain_accel_and_destroys(
    domain_type: str, expected_s: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(LIBVIRT_TCG_DEADLINE_MULTIPLIER.name, "2.0")
    clock = _Clock()
    domain = FakeDomain(
        domain_name=_NAME,
        system_id=_OWNER,
        active=True,
        honours_shutdown=False,
        xml_desc=_xml(domain_type=domain_type),
    )
    control, _ = _control(domain, clock=clock)
    control.power(_NAME, PowerAction.OFF)
    assert clock.now == expected_s
    assert domain.calls[0] == "shutdown"
    assert domain.calls[-1] == "destroy"


def test_power_off_refused_shutdown_destroys() -> None:
    domain = FakeDomain(
        domain_name=_NAME,
        system_id=_OWNER,
        xml_desc=_xml(),
        active=True,
        raise_on={"shutdown": libvirt.VIR_ERR_OPERATION_FAILED},
    )
    control, _ = _control(domain)
    control.power(_NAME, PowerAction.OFF)
    assert domain.calls == ["shutdown", "destroy"]


def test_power_off_already_shutoff_does_not_need_a_domain_type() -> None:
    domain = FakeDomain(domain_name=_NAME, system_id=_OWNER, xml_desc=_xml(domain_type=None))
    control, _ = _control(domain)
    control.power(_NAME, PowerAction.OFF)
    assert domain.calls == []


@pytest.mark.parametrize("domain_type", [None, "unknown"])
def test_power_off_active_without_a_known_type_is_control_failure(domain_type: str | None) -> None:
    xml = _xml(domain_type=domain_type)
    domain = FakeDomain(domain_name=_NAME, system_id=_OWNER, active=True, xml_desc=xml)
    control, _ = _control(domain)
    with pytest.raises(CategorizedError) as exc:
        control.power(_NAME, PowerAction.OFF)
    assert exc.value.category is ErrorCategory.CONTROL_FAILURE
    assert domain.calls == []


def test_power_off_unreadable_xml_is_control_failure() -> None:
    class UnreadableDomain(FakeDomain):
        def XMLDesc(self, flags: int = 0) -> str:  # noqa: N802
            raise libvirt_error(libvirt.VIR_ERR_INTERNAL_ERROR)

    domain = UnreadableDomain(domain_name=_NAME, system_id=_OWNER, xml_desc=_xml(), active=True)
    control, _ = _control(domain)
    with pytest.raises(CategorizedError) as exc:
        control.power(_NAME, PowerAction.OFF)
    assert exc.value.category is ErrorCategory.CONTROL_FAILURE
    assert domain.calls == []


def test_power_off_failed_destroy_is_control_failure() -> None:
    domain = FakeDomain(
        domain_name=_NAME,
        system_id=_OWNER,
        xml_desc=_xml(),
        active=True,
        run_state=libvirt.VIR_DOMAIN_PAUSED,
        raise_on={"destroy": libvirt.VIR_ERR_INTERNAL_ERROR},
    )
    control, _ = _control(domain)
    with pytest.raises(CategorizedError) as exc:
        control.power(_NAME, PowerAction.OFF)
    assert exc.value.category is ErrorCategory.CONTROL_FAILURE
    assert domain.calls == ["destroy"]


def test_power_on_already_running_swallowed() -> None:
    domain = FakeDomain(
        domain_name=_NAME,
        system_id=_OWNER,
        xml_desc=_xml(),
        raise_on={"create": libvirt.VIR_ERR_OPERATION_INVALID},
    )
    control, _ = _control(domain)
    control.power(_NAME, PowerAction.ON)  # no raise


def test_power_off_not_running_swallowed() -> None:
    domain = FakeDomain(
        domain_name=_NAME,
        system_id=_OWNER,
        xml_desc=_xml(),
        raise_on={"destroy": libvirt.VIR_ERR_OPERATION_INVALID},
    )
    control, _ = _control(domain)
    control.power(_NAME, PowerAction.OFF)  # no raise


def test_power_absent_domain_is_control_failure() -> None:
    control, _ = _control(None)
    with pytest.raises(CategorizedError) as exc:
        control.power("kdive-gone", PowerAction.ON)
    assert exc.value.category is ErrorCategory.CONTROL_FAILURE
    # The lookup-failure error names the looked-up domain and the lookup verb.
    assert str(exc.value) == "libvirt error looking up domain"
    assert exc.value.details == {"domain": "kdive-gone"}


def test_power_other_libvirt_error_is_control_failure() -> None:
    domain = FakeDomain(
        domain_name=_NAME,
        system_id=_OWNER,
        xml_desc=_xml(),
        raise_on={"reset": libvirt.VIR_ERR_INTERNAL_ERROR},
    )
    control, _ = _control(domain)
    with pytest.raises(CategorizedError) as exc:
        control.power(_NAME, PowerAction.RESET)
    assert exc.value.category is ErrorCategory.CONTROL_FAILURE
    # The apply-power failure verb is derived from the action value and the domain is named.
    assert str(exc.value) == "libvirt error reset-ing domain"
    assert exc.value.details == {"domain": _NAME}


def test_force_crash_injects_nmi() -> None:
    domain = FakeDomain(domain_name=_NAME, system_id=_OWNER, xml_desc=_xml())
    control, domain = _control(domain)
    control.force_crash(_NAME)
    assert domain is not None and domain.calls == ["injectNMI"]


def test_force_crash_absent_domain_is_control_failure() -> None:
    control, _ = _control(None)
    with pytest.raises(CategorizedError) as exc:
        control.force_crash("kdive-gone")
    assert exc.value.category is ErrorCategory.CONTROL_FAILURE
    assert str(exc.value) == "libvirt error looking up domain"
    assert exc.value.details == {"domain": "kdive-gone"}


def test_force_crash_libvirt_error_is_control_failure() -> None:
    domain = FakeDomain(
        domain_name=_NAME,
        system_id=_OWNER,
        xml_desc=_xml(),
        raise_on={"injectNMI": libvirt.VIR_ERR_INTERNAL_ERROR},
    )
    control, _ = _control(domain)
    with pytest.raises(CategorizedError) as exc:
        control.force_crash(_NAME)
    assert exc.value.category is ErrorCategory.CONTROL_FAILURE
    # The NMI-injection failure names the inject-NMI verb and the domain.
    assert str(exc.value) == "libvirt error injecting NMI into domain"
    assert exc.value.details == {"domain": _NAME}


_ALT = 56
_SYSRQ = 99


@pytest.mark.parametrize(
    ("trigger", "keycode"),
    [("t", 20), ("w", 17), ("m", 50), ("d", 32), ("p", 25), ("l", 38), ("q", 16)],
)
def test_diagnostic_sysrq_sends_alt_sysrq_keycombo(trigger: str, keycode: int) -> None:
    domain = FakeDomain(domain_name=_NAME, system_id=_OWNER, xml_desc=_xml())
    control, domain = _control(domain)
    control.diagnostic_sysrq(_NAME, trigger)
    assert domain is not None
    assert domain.sent_keys == [(libvirt.VIR_KEYCODE_SET_LINUX, [_ALT, _SYSRQ, keycode])]
    # The keyboard path opens no console and never starts the libvirt event loop (ADR-0880).
    assert domain.console_opens == []
    assert domain.calls == ["sendKey"]


def test_diagnostic_sysrq_absent_domain_is_control_failure() -> None:
    control, _ = _control(None)
    with pytest.raises(CategorizedError) as exc:
        control.diagnostic_sysrq("kdive-gone", "w")
    assert exc.value.category is ErrorCategory.CONTROL_FAILURE
    assert str(exc.value) == "libvirt error looking up domain"
    assert exc.value.details == {"domain": "kdive-gone"}


def test_diagnostic_sysrq_libvirt_error_is_control_failure() -> None:
    domain = FakeDomain(
        domain_name=_NAME,
        system_id=_OWNER,
        xml_desc=_xml(),
        raise_on={"sendKey": libvirt.VIR_ERR_INTERNAL_ERROR},
    )
    control, _ = _control(domain)
    with pytest.raises(CategorizedError) as exc:
        control.diagnostic_sysrq(_NAME, "w")
    assert exc.value.category is ErrorCategory.CONTROL_FAILURE
    assert str(exc.value) == "libvirt error sending SysRq to domain"
    assert exc.value.details == {"domain": _NAME}


def test_diagnostic_sysrq_unknown_trigger_is_configuration_error() -> None:
    domain = FakeDomain(domain_name=_NAME, system_id=_OWNER, xml_desc=_xml())
    control, _ = _control(domain)
    with pytest.raises(CategorizedError) as exc:
        control.diagnostic_sysrq(_NAME, "z")
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR


_PSERIES_XML = _xml(os='<os><type arch="ppc64le" machine="pseries">hvm</type></os>')
_SYSRQ_HEADERS = {
    "t": b"sysrq: Show State\n",
    "w": b"sysrq: Show Blocked State\n",
    "m": b"sysrq: Show Memory\n",
    "d": b"sysrq: Show Locks Held\n",
    "p": b"sysrq: Show Regs\n",
    "l": b"sysrq: Show backtrace of all active CPUs\n",
    "q": b"sysrq: Show clockevent devices & pending hrtimers (no others)\n",
}


class _Pseries:
    """A pseries domain behind a control whose connect/event-loop seams log their call order."""

    def __init__(
        self,
        recv_script: list[bytes | int] | None = None,
        *,
        xml: str = _PSERIES_XML,
        domain_raise_on: dict[str, int] | None = None,
        stream: FakeConsoleStream | None = None,
        ensure_error: Exception | None = None,
    ) -> None:
        self.domain = FakeDomain(
            domain_name=_NAME, system_id=_OWNER, xml_desc=xml, raise_on=domain_raise_on or {}
        )
        self.lookup_domain = FakeDomain(
            domain_name=_NAME, system_id=_OWNER, xml_desc=xml, raise_on=domain_raise_on or {}
        )
        self.lookup_conn = FakeLibvirtConn(lookup={_NAME: self.lookup_domain})
        self.fail_second_connect = False
        self.stream = stream or FakeConsoleStream(recv_script=list(recv_script or []))
        self.conn = FakeLibvirtConn(lookup={_NAME: self.domain}, stream=self.stream)
        self.clock = _Clock()
        self.events: list[str] = []
        self._ensure_error = ensure_error
        self.control = LocalLibvirtControl(
            connect=self._connect,
            prepare_console=lambda name: None,
            ensure_event_loop=self._ensure,
            sleep=self.clock.sleep,
            clock=self.clock,
        )

    def _connect(self) -> FakeLibvirtConn:
        self.events.append("connect")
        if len(self.events) == 1:
            return self.lookup_conn
        if self.fail_second_connect:
            raise libvirt_error(libvirt.VIR_ERR_INTERNAL_ERROR)
        return self.conn

    def _ensure(self) -> None:
        assert self.lookup_conn.closes == 1
        self.events.append("ensure")
        if self._ensure_error is not None:
            raise self._ensure_error

    def inject(self, trigger: str = "m") -> None:
        self.control.diagnostic_sysrq(_NAME, trigger)

    def inject_error(self, trigger: str = "m") -> CategorizedError:
        with pytest.raises(CategorizedError) as exc:
            self.inject(trigger)
        return exc.value


@pytest.mark.parametrize("trigger", sorted(_SYSRQ_HEADERS))
def test_diagnostic_sysrq_pseries_writes_ctrl_o_and_trigger(trigger: str) -> None:
    # ADR-0880: a pseries domain has no keyboard, so the SysRq is ^O + trigger on the hvc
    # console, and the call returns once the guest printed the header of that trigger.
    pseries = _Pseries([_SYSRQ_HEADERS[trigger]])
    pseries.inject(trigger)
    assert pseries.stream.sent == [b"\x0f" + trigger.encode()]
    assert pseries.lookup_domain.sent_keys == pseries.domain.sent_keys == []
    # Flag 0: never VIR_DOMAIN_CONSOLE_FORCE, so an operator's console session is not cut.
    assert pseries.domain.console_opens == [(None, 0)]
    assert pseries.conn.stream_flags == [libvirt.VIR_STREAM_NONBLOCK]
    assert pseries.stream.closed == ["finish"]


def test_diagnostic_sysrq_pseries_registers_event_loop_before_stream_connection() -> None:
    # libvirt reads a non-blocking stream only on a connection opened after the event-loop
    # registration (ADR-0182), so the console stream owns a second connection.
    pseries = _Pseries([_SYSRQ_HEADERS["m"]])
    pseries.inject()
    assert pseries.events == ["connect", "ensure", "connect"]
    assert pseries.lookup_conn.stream_flags == []
    assert pseries.lookup_domain.console_opens == []
    assert pseries.conn.stream_flags == [libvirt.VIR_STREAM_NONBLOCK]
    assert pseries.domain.console_opens == [(None, 0)]
    assert pseries.lookup_conn.closes == pseries.conn.closes == 1


@pytest.mark.parametrize("failure", ["connect", "lookup", "newStream"])
def test_diagnostic_sysrq_second_connection_failure_closes_acquired_connections(
    failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    pseries = _Pseries()

    def fail_stream(flags: int) -> FakeConsoleStream:
        raise libvirt_error(libvirt.VIR_ERR_INTERNAL_ERROR)

    if failure == "connect":
        pseries.fail_second_connect = True
    elif failure == "lookup":
        pseries.conn.lookup.clear()
    else:
        monkeypatch.setattr(pseries.conn, "newStream", fail_stream)
    assert pseries.inject_error().category is ErrorCategory.CONTROL_FAILURE
    assert pseries.events == ["connect", "ensure", "connect"]
    assert pseries.lookup_conn.closes == 1
    assert pseries.conn.closes == (0 if failure == "connect" else 1)
    assert pseries.stream.sent == []


def test_diagnostic_sysrq_pseries_waits_for_marker_split_across_reads() -> None:
    pseries = _Pseries([-2, b"[ 12.5] sysrq: Show Mem", b"ory\r\nMem-Info:\n"])
    pseries.inject()
    assert pseries.clock.now == pytest.approx(0.05)  # one would-block poll, then two data reads
    assert pseries.stream.closed == ["finish"]


def test_diagnostic_sysrq_pseries_keeps_a_full_marker_tail_between_reads() -> None:
    # The longest marker split one byte before its end needs all but one of its bytes kept.
    pseries = _Pseries([_SYSRQ_HEADERS["q"][:-1], b"\n"])
    pseries.inject("q")
    assert pseries.stream.closed == ["finish"]
    assert set(pseries.stream.recv_sizes) == {4096}


@pytest.mark.parametrize(
    "line",
    [
        b"sysrq: Show State\n",
        b"monitor: show memory usage\n",
        b"monitor: this sysrq operation is disabled.\n",
        b"sysrq: Show Memory usage\n",
        b"sysrq: HELP : loglevel(0-9) reboot(b) crash(c)\n",
        b"sysrq: Show Memory",
    ],
)
def test_diagnostic_sysrq_pseries_unrelated_output_is_not_an_ack(line: bytes) -> None:
    pseries = _Pseries([line[:12], line[12:]])
    error = pseries.inject_error("m")
    assert error.category is ErrorCategory.CONFIGURATION_ERROR
    assert str(error) == "the guest did not acknowledge the SysRq on its console"
    assert error.details["domain"] == _NAME
    assert error.details["reason"] == "no_console_output"
    assert "console=hvc0" in str(error.details["remediation"])
    assert pseries.clock.now == 5.0
    assert pseries.stream.closed == ["finish"]
    assert pseries.lookup_conn.closes == pseries.conn.closes == 1


def test_diagnostic_sysrq_pseries_rejects_late_ack() -> None:
    class LateStream(FakeConsoleStream):
        clock: _Clock

        def recv(self, nbytes: int) -> bytes:
            self.clock.now += 5.01
            return _SYSRQ_HEADERS["m"]

    stream = LateStream()
    pseries = _Pseries(stream=stream)
    stream.clock = pseries.clock
    assert pseries.inject_error().details["reason"] == "no_console_output"


def test_diagnostic_sysrq_pseries_continuous_output_ends_at_the_bound() -> None:
    # A guest that prints without a pause gives no would-block result, so no sleep moves the
    # clock: the deadline check after a data read is the only thing that ends the wait.
    class _FloodStream(FakeConsoleStream):
        clock: _Clock

        def recv(self, nbytes: int) -> bytes | int:
            self.clock.now += 0.01
            assert self.clock.now < 6.0, "the wait did not end at the bound"
            return b"systemd[1]: Started a unit.\n"

    stream = _FloodStream()
    pseries = _Pseries(stream=stream)
    stream.clock = pseries.clock
    error = pseries.inject_error()
    assert error.details["reason"] == "no_console_output"
    assert 5.0 <= pseries.clock.now < 5.1
    assert stream.closed == ["finish"]


def test_diagnostic_sysrq_pseries_accepts_split_handler_refusal_marker() -> None:
    pseries = _Pseries([b"This sysrq ", b"operation is disabled.\n"])
    pseries.inject("m")
    assert pseries.stream.closed == ["finish"]


@pytest.mark.parametrize(
    "line",
    [
        b"sysrq: This sysrq operation is disabled.\n",  # ADR-0292: the handler reports it
        b"sysrq: HELP : loglevel(0-9) reboot(b) crash(c)\n",  # a key with no handler
    ],
)
@pytest.mark.parametrize("trigger", ["d", "l"])
def test_diagnostic_sysrq_pseries_refusal_and_help_are_acks(line: bytes, trigger: str) -> None:
    pseries = _Pseries([line])
    pseries.inject(trigger)
    assert pseries.stream.closed == ["finish"]


def test_diagnostic_sysrq_pseries_stream_end_is_not_an_ack() -> None:
    pseries = _Pseries([b""])
    error = pseries.inject_error()
    assert error.category is ErrorCategory.CONFIGURATION_ERROR
    assert error.details["reason"] == "no_console_output"
    assert pseries.clock.now == 0.0


def test_diagnostic_sysrq_pseries_short_send_is_control_failure() -> None:
    pseries = _Pseries(stream=FakeConsoleStream(send_result=1))
    error = pseries.inject_error()
    assert error.category is ErrorCategory.CONTROL_FAILURE
    assert str(error) == "libvirt error sending SysRq to domain"
    assert pseries.stream.closed == ["abort"]
    assert pseries.lookup_conn.closes == pseries.conn.closes == 1


@pytest.mark.parametrize(
    ("code", "has_remediation"),
    [(libvirt.VIR_ERR_OPERATION_FAILED, True), (libvirt.VIR_ERR_INTERNAL_ERROR, False)],
)
def test_diagnostic_sysrq_pseries_console_open_error_is_control_failure(
    code: int, has_remediation: bool
) -> None:
    # VIR_ERR_OPERATION_FAILED is libvirt's "Active console session exists for this domain".
    pseries = _Pseries(domain_raise_on={"openConsole": code})
    error = pseries.inject_error()
    assert error.category is ErrorCategory.CONTROL_FAILURE
    assert str(error) == "libvirt error opening the console of domain"
    assert ("remediation" in error.details) is has_remediation
    assert error.details["domain"] == _NAME
    assert pseries.stream.sent == []
    assert pseries.lookup_conn.closes == pseries.conn.closes == 1


@pytest.mark.parametrize("op", ["send", "recv"])
def test_diagnostic_sysrq_pseries_stream_error_aborts(op: str) -> None:
    stream = FakeConsoleStream(raise_on={op: libvirt.VIR_ERR_INTERNAL_ERROR})
    pseries = _Pseries(stream=stream)
    error = pseries.inject_error()
    assert error.category is ErrorCategory.CONTROL_FAILURE
    assert str(error) == "libvirt error sending SysRq to domain"
    assert stream.closed == ["abort"]


def test_diagnostic_sysrq_pseries_cleanup_error_preserves_timeout() -> None:
    stream = FakeConsoleStream(
        raise_on={"finish": libvirt.VIR_ERR_INTERNAL_ERROR, "abort": libvirt.VIR_ERR_INTERNAL_ERROR}
    )
    error = _Pseries(stream=stream).inject_error()
    assert error.details["reason"] == "no_console_output"
    assert stream.closed == ["abort"]


def test_diagnostic_sysrq_pseries_finish_error_does_not_fail_an_acknowledged_call() -> None:
    stream = FakeConsoleStream(
        recv_script=[_SYSRQ_HEADERS["m"]], raise_on={"finish": libvirt.VIR_ERR_INTERNAL_ERROR}
    )
    _Pseries(stream=stream).inject()
    assert stream.closed == ["abort"]


@pytest.mark.parametrize(
    "ensure_error",
    [libvirt_error(libvirt.VIR_ERR_INTERNAL_ERROR), RuntimeError("can't start new thread")],
)
def test_diagnostic_sysrq_pseries_event_loop_error_is_control_failure(
    ensure_error: Exception,
) -> None:
    pseries = _Pseries(ensure_error=ensure_error)
    error = pseries.inject_error()
    assert str(error) == "libvirt error sending SysRq to domain"
    assert error.category is ErrorCategory.CONTROL_FAILURE
    assert pseries.events == ["connect", "ensure"]
    assert pseries.lookup_domain.console_opens == pseries.domain.console_opens == []


def test_diagnostic_sysrq_xml_lost_after_the_ownership_read_is_control_failure() -> None:
    class ReadableOnce(FakeDomain):
        def XMLDesc(self, flags: int = 0) -> str:  # noqa: N802
            xml = super().XMLDesc(flags)
            self.raise_on["XMLDesc"] = libvirt.VIR_ERR_INTERNAL_ERROR
            return xml

    pseries = _Pseries()
    domain = ReadableOnce(domain_name=_NAME, system_id=_OWNER, xml_desc=_PSERIES_XML)
    pseries.lookup_conn = FakeLibvirtConn(lookup={_NAME: domain})
    error = pseries.inject_error()
    assert error.category is ErrorCategory.CONTROL_FAILURE
    assert str(error) == "libvirt error reading XML for domain"
    assert pseries.events == ["connect"]
    assert pseries.lookup_conn.closes == 1


def test_diagnostic_sysrq_domain_without_arch_is_configuration_error() -> None:
    pseries = _Pseries(xml=_xml(os="<os><type>hvm</type></os>"))
    error = pseries.inject_error()
    assert error.category is ErrorCategory.CONFIGURATION_ERROR
    assert pseries.lookup_domain.sent_keys == pseries.domain.sent_keys == []
    assert pseries.lookup_domain.console_opens == pseries.domain.console_opens == []


def test_diagnostic_sysrq_pseries_unknown_trigger_opens_nothing() -> None:
    pseries = _Pseries()
    error = pseries.inject_error("c")  # crash is not in the ADR-0285 allowlist
    assert error.category is ErrorCategory.CONFIGURATION_ERROR
    assert pseries.events == []


def test_sysrq_tables_have_the_same_triggers() -> None:
    # A trigger in one table only would send bytes with no acknowledgement text to wait for.
    assert set(SYSRQ_HEADERS) == set(control_module._SYSRQ_KEYCODES)
    assert set(SYSRQ_HEADERS) == set(_SYSRQ_HEADERS)


def test_from_env_connect_opens_configured_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    # from_env reads KDIVE_LIBVIRT_URI and wires a connect that opens exactly that URI; it does
    # not connect eagerly (the lambda is only invoked here).
    import kdive.providers.local_libvirt.lifecycle.control as control_module

    monkeypatch.setenv("KDIVE_LIBVIRT_URI", "qemu+ssh://buildhost/system")
    opened: list[str] = []

    domain = FakeDomain(domain_name=_NAME, system_id=_OWNER, xml_desc=_xml())

    def _fake_open(uri: str) -> FakeLibvirtConn:
        opened.append(uri)
        return FakeLibvirtConn(lookup={_NAME: domain})

    monkeypatch.setattr(control_module.libvirt, "open", _fake_open)
    # from_env wires the real name-keyed truncate; record instead of touching the host's
    # /var/lib/kdive/console in a unit test.
    prepared: list[str] = []
    monkeypatch.setattr(
        control_module, "prepare_console_for_domain", lambda name: prepared.append(name)
    )

    control = LocalLibvirtControl.from_env()
    assert prepared == []  # the seam is wired but not invoked until the start
    assert opened == []  # not connected yet
    control.power(_NAME, PowerAction.ON)  # triggers the connect lambda

    assert opened == ["qemu+ssh://buildhost/system"]
    assert prepared == [_NAME]  # the stopped domain was truncated before its create
