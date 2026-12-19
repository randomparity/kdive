"""Local-libvirt Control plane: power, force_crash and SysRq for a tagged domain (ADR-0028).

`LocalLibvirtControl` looks a domain up by name over an injected connection factory and
drives libvirt — `power(domain_name, action)` (`on->create`, `off->clean shutdown`, `reset->reset`,
`cycle->reboot`) and `force_crash(domain_name)` (`injectNMI`). DB-free: it owns no Postgres;
the `control.*` handlers drive the state machine. It implements the current
`kdive.providers.ports.Controller` typed port, keyed on the libvirt domain name
(row-first ordering, ADR-0028 §1). Unit tests inject a fake connection; the real
`libvirt.open` adapter is `live_vm`-only.

`power on`/`power resume` swallow the "already in the target state" libvirt error
(`VIR_ERR_OPERATION_INVALID`); `power off` accepts SHUTOFF and uses the ADR-0679 bounded
clean-shutdown helper. An absent domain or
any other libvirt error is `CONTROL_FAILURE` — distinct from teardown's idempotent
absent-is-success, because you cannot power or crash a System whose domain is gone.

`diagnostic_sysrq` picks its injection path from the domain architecture: the Alt+SysRq
`sendKey` chord where the machine has a keyboard (ADR-0285), or `^O` + trigger written to the
hvc kernel console of a pseries guest, held open until the guest acknowledges it (ADR-0880).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from typing import Any, Protocol, assert_never

import libvirt
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import ParseError, fromstring

import kdive.config as config
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import PowerAction
from kdive.domain.platform.arch_traits import arch_traits
from kdive.providers.infra.libvirt_event_loop import ensure_libvirt_event_loop
from kdive.providers.local_libvirt.lifecycle.power import clean_shutdown_bound_s, power_off
from kdive.providers.local_libvirt.lifecycle.storage import prepare_console_for_domain
from kdive.providers.local_libvirt.settings import LIBVIRT_URI
from kdive.providers.ports.lifecycle import Controller as Controller

_log = logging.getLogger(__name__)


# Linux input-event keycodes for the magic-SysRq combination (VIR_KEYCODE_SET_LINUX), as
# `virsh send-key <dom> --codeset linux KEY_LEFTALT KEY_SYSRQ KEY_<X>` sends them (ADR-0285).
_KEY_LEFTALT = 56
_KEY_SYSRQ = 99
_SYSRQ_KEYCODES: dict[str, int] = {
    "t": 20,  # KEY_T
    "w": 17,  # KEY_W
    "m": 50,  # KEY_M
    "d": 32,  # KEY_D
    "p": 25,  # KEY_P
    "l": 38,  # KEY_L
    "q": 16,  # KEY_Q
}
# Hold the Alt+SysRq+key chord briefly so the guest input layer registers the combination.
_SYSRQ_HOLDTIME_MS = 100

# hvc console SysRq (ADR-0880): ``^O`` then the trigger on the kernel console.
_HVC_SYSRQ_PREFIX = b"\x0f"
# Lower-case header text the kernel prints for each trigger (drivers/tty/sysrq.c action_msg).
_SYSRQ_ACK_TEXT: dict[str, bytes] = {
    "t": b"show state",
    "w": b"show blocked state",
    "m": b"show memory",
    "d": b"show locks held",
    "p": b"show regs",
    "l": b"show backtrace of all active cpus",
    "q": b"show clockevent devices & pending hrtimers (no others)",
}
# The kernel.sysrq refusal (ADR-0292) and the help line for a key with no handler.
_SYSRQ_DISABLED = b"This sysrq operation is disabled."
_SYSRQ_HELP = b"sysrq: help : loglevel(0-9)"
# QEMU reads pty input only after its 1000 ms connect poll finds the stream open, so the
# acknowledgement normally arrives about one second after the send.
_CONSOLE_ACK_BOUND_S = 5.0
_CONSOLE_POLL_S = 0.05
_CONSOLE_READ_BYTES = 4096
_CONSOLE_BUSY_REMEDIATION = (
    "close any other console session on the domain (for example `virsh console`) and retry"
)
_HVC_NO_ACK_REMEDIATION = (
    "build the guest kernel with CONFIG_MAGIC_SYSRQ=y (see "
    "resource://kdive/contracts/external-build), keep hvc0 as a kernel console "
    "(console=hvc0 on the kernel command line) with a process such as a getty on it, "
    "and set kernel.sysrq to a value other than 0; a guest that does not answer in 5 "
    "seconds also gives this result, and an injection that the guest did not read can "
    "run at a later console open"
)


class _ConsoleStream(Protocol):
    def send(self, data: bytes) -> int: ...
    def recv(self, nbytes: int) -> bytes | int: ...
    def finish(self) -> int: ...
    def abort(self) -> int: ...


class _LibvirtDomain(Protocol):
    def XMLDesc(self, flags: int) -> str: ...  # noqa: N802 - mirrors the libvirt binding name
    def create(self) -> int: ...
    def isActive(self) -> int: ...  # noqa: N802 - mirrors the libvirt binding name
    def destroy(self) -> int: ...
    def shutdown(self) -> int: ...
    def state(self, flags: int = 0) -> Sequence[object]: ...
    def reset(self, flags: int) -> int: ...
    def reboot(self, flags: int) -> int: ...
    def resume(self) -> int: ...
    def injectNMI(self, flags: int) -> int: ...
    def sendKey(  # noqa: N802 - mirrors the libvirt binding name
        self, codeset: int, holdtime: int, keycodes: list[int], nkeycodes: int, flags: int
    ) -> int: ...

    # ``Any``: the libvirt stubs type the stream as the concrete ``virStream``.
    def openConsole(self, dev_name: Any, st: Any, flags: int) -> int: ...  # noqa: N802


class _LibvirtConn(Protocol):
    def lookupByName(self, name: str) -> _LibvirtDomain: ...
    def newStream(self, flags: int = 0) -> Any: ...  # noqa: N802 - mirrors the binding name
    def close(self) -> int: ...


type Connect = Callable[[], _LibvirtConn]


def _close(conn: _LibvirtConn) -> None:
    """Close a libvirt connection, swallowing a close-time error (best-effort cleanup)."""
    try:
        conn.close()
    except libvirt.libvirtError:
        _log.warning("libvirt connection close failed; continuing", exc_info=True)


def _abort_stream(stream: _ConsoleStream) -> None:
    """Abort a console stream, swallowing an abort-time error (best-effort cleanup)."""
    try:
        stream.abort()
    except libvirt.libvirtError:
        _log.warning("console stream abort failed; continuing", exc_info=True)


def _finish_stream(stream: _ConsoleStream) -> None:
    """Finish a console stream whose bytes the guest already acknowledged or ignored."""
    try:
        stream.finish()
    except libvirt.libvirtError:
        _log.warning("console stream finish failed; aborting it", exc_info=True)
        _abort_stream(stream)


class LocalLibvirtControl:
    """The `Controller` for the local libvirt host (power + force_crash)."""

    def __init__(
        self,
        *,
        connect: Connect,
        prepare_console: Callable[[str], None],
        ensure_event_loop: Callable[[], None] = ensure_libvirt_event_loop,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._connect = connect
        # Started only by the hvc console SysRq path, which reads a non-blocking stream
        # (ADR-0880); a worker that never injects a pseries SysRq never starts it.
        self._ensure_event_loop = ensure_event_loop
        # Identity-checked per-start console truncate (ADR-0576, #1940): a power-on that
        # starts a stopped domain must not append to the prior boot's window.
        self._prepare_console = prepare_console
        self._sleep = sleep
        self._clock = clock

    @classmethod
    def from_env(cls) -> LocalLibvirtControl:
        """Build from ``KDIVE_LIBVIRT_URI`` (default ``qemu:///system``); does not connect."""
        host_uri = config.require(LIBVIRT_URI)
        # The bound `virConnect` structurally satisfies the narrow `_LibvirtConn` Protocol
        # (only `lookupByName`/`close`), so no suppression is needed at this seam (ADR-0025).
        return cls(
            connect=lambda: libvirt.open(host_uri),
            prepare_console=prepare_console_for_domain,
        )

    def power(self, domain_name: str, action: PowerAction) -> None:
        """Drive power; OFF requests clean shutdown with an accelerator-scaled hard fallback.

        Raises:
            CategorizedError: ``CONTROL_FAILURE`` if the domain is absent or a
                non-idempotent libvirt error occurs.
        """
        conn = self._open()
        try:
            domain = self._lookup(conn, domain_name)
            self._apply_power(domain, domain_name, action)
        finally:
            _close(conn)

    def force_crash(self, domain_name: str) -> None:
        """Panic the guest via NMI (``injectNMI``).

        Raises:
            CategorizedError: ``CONTROL_FAILURE`` if the domain is absent or libvirt errors.
        """
        conn = self._open()
        try:
            domain = self._lookup(conn, domain_name)
            try:
                domain.injectNMI(0)
            except libvirt.libvirtError as exc:
                raise self._control_failure("injecting NMI into", domain_name) from exc
        finally:
            _close(conn)

    def diagnostic_sysrq(self, domain_name: str, trigger: str) -> None:
        """Inject one allowlisted magic SysRq by the path of the domain architecture.

        A machine with a keyboard gets the Alt+SysRq+<trigger> chord via ``sendKey``
        (ADR-0285). A pseries guest gets ``^O`` + trigger on its hvc console, and the call
        returns only after the guest acknowledged it there (ADR-0880).

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` if ``trigger`` is not an allowlisted
                SysRq character (a programming error — the tool validates it), if the domain
                architecture is unknown, or if a pseries guest did not acknowledge the SysRq
                (``reason=no_console_output``); ``CONTROL_FAILURE`` if the domain is absent,
                its console is busy, or libvirt errors.
        """
        keycode = _SYSRQ_KEYCODES.get(trigger)
        if keycode is None:
            raise CategorizedError(
                f"unsupported SysRq trigger {trigger!r}",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={"domain": domain_name, "trigger": trigger},
            )
        conn = self._open()
        try:
            domain = self._lookup(conn, domain_name)
            injection = arch_traits(self._domain_arch(domain, domain_name)).sysrq_injection
            if injection == "keyboard":
                self._inject_keyboard_sysrq(domain, domain_name, keycode)
        finally:
            _close(conn)
        if injection == "hvc-console":
            self._inject_console_sysrq(domain_name, trigger)

    def _domain_arch(self, domain: _LibvirtDomain, domain_name: str) -> str:
        try:
            os_type = fromstring(domain.XMLDesc(0)).find("os/type")
        except (libvirt.libvirtError, DefusedXmlException, ParseError) as exc:
            raise self._control_failure("reading XML for", domain_name) from exc
        return "" if os_type is None else os_type.get("arch", "")

    def _inject_keyboard_sysrq(
        self, domain: _LibvirtDomain, domain_name: str, keycode: int
    ) -> None:
        keycodes = [_KEY_LEFTALT, _KEY_SYSRQ, keycode]
        try:
            domain.sendKey(libvirt.VIR_KEYCODE_SET_LINUX, _SYSRQ_HOLDTIME_MS, keycodes, 3, 0)
        except libvirt.libvirtError as exc:
            raise self._control_failure("sending SysRq to", domain_name) from exc

    def _inject_console_sysrq(self, domain_name: str, trigger: str) -> None:
        # A non-blocking stream is read by the libvirt event loop, and only on a connection
        # opened after the registration (ADR-0182), so this path owns its connection.
        try:
            self._ensure_event_loop()
        except (libvirt.libvirtError, RuntimeError) as exc:  # RuntimeError: no thread start
            raise self._control_failure("sending SysRq to", domain_name) from exc
        conn = self._open()
        try:
            stream = self._open_console(conn, self._lookup(conn, domain_name), domain_name)
            payload = _HVC_SYSRQ_PREFIX + trigger.encode("ascii")
            try:
                sent = stream.send(payload) == len(payload)
                acknowledged = sent and self._await_sysrq_ack(stream, trigger)
            except libvirt.libvirtError as exc:
                _abort_stream(stream)
                raise self._control_failure("sending SysRq to", domain_name) from exc
            if not sent:
                _abort_stream(stream)
                raise self._control_failure("sending SysRq to", domain_name)
            _finish_stream(stream)
        finally:
            _close(conn)
        if not acknowledged:
            raise CategorizedError(
                "the guest did not acknowledge the SysRq on its console",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={
                    "domain": domain_name,
                    "reason": "no_console_output",
                    "remediation": _HVC_NO_ACK_REMEDIATION,
                },
            )

    def _open_console(
        self, conn: _LibvirtConn, domain: _LibvirtDomain, domain_name: str
    ) -> _ConsoleStream:
        try:
            stream: _ConsoleStream = conn.newStream(libvirt.VIR_STREAM_NONBLOCK)
            # Flag 0, never VIR_DOMAIN_CONSOLE_FORCE: an active console session is refused
            # rather than disconnected (ADR-0880).
            domain.openConsole(None, stream, 0)
        except libvirt.libvirtError as exc:
            details: dict[str, object] = {"domain": domain_name}
            if exc.get_error_code() == libvirt.VIR_ERR_OPERATION_FAILED:
                details["remediation"] = _CONSOLE_BUSY_REMEDIATION
            raise CategorizedError(
                "libvirt error opening the console of domain",
                category=ErrorCategory.CONTROL_FAILURE,
                details=details,
            ) from exc
        return stream

    def _await_sysrq_ack(self, stream: _ConsoleStream, trigger: str) -> bool:
        """Read the console until the guest acknowledges ``trigger`` or the bound ends.

        The bytes read are scanned for the acknowledgement text only; none is kept past the
        marker-length tail, logged, or returned.
        """
        header = b"sysrq: " + _SYSRQ_ACK_TEXT[trigger]
        markers = [header + b"\n", header + b"\r"]
        # Linux omits these handlers without CONFIG_LOCKDEP and CONFIG_SMP respectively.
        if trigger in {"d", "l"}:
            markers.append(_SYSRQ_HELP)
        keep = max(len(marker) for marker in (*markers, _SYSRQ_DISABLED)) - 1
        deadline = self._clock() + _CONSOLE_ACK_BOUND_S
        tail = b""
        while self._clock() < deadline:
            chunk = stream.recv(_CONSOLE_READ_BYTES)
            remaining = deadline - self._clock()
            if remaining <= 0:
                return False
            if not isinstance(chunk, bytes):
                self._sleep(min(_CONSOLE_POLL_S, remaining))
                continue
            if not chunk:
                return False
            window = tail + chunk
            folded = window.lower()
            if _SYSRQ_DISABLED in window or any(marker in folded for marker in markers):
                return True
            tail = window[-keep:]
        return False

    def _open(self) -> _LibvirtConn:
        try:
            return self._connect()
        except libvirt.libvirtError as exc:
            raise self._control_failure("connecting to libvirt for", "control") from exc

    def _lookup(self, conn: _LibvirtConn, domain_name: str) -> _LibvirtDomain:
        try:
            return conn.lookupByName(domain_name)
        except libvirt.libvirtError as exc:
            raise self._control_failure("looking up", domain_name) from exc

    def _apply_power(self, domain: _LibvirtDomain, domain_name: str, action: PowerAction) -> None:
        try:
            if action is PowerAction.ON:
                # Truncate only when this call actually starts the domain: a no-op power-on of
                # an already-running guest must never wipe its live boot window (ADR-0576).
                if not domain.isActive():
                    self._prepare_console(domain_name)
                self._idempotent(domain.create, "starting", domain_name)
            elif action is PowerAction.OFF:
                if domain.state()[0] == libvirt.VIR_DOMAIN_SHUTOFF:
                    return
                try:
                    root = fromstring(domain.XMLDesc(0))
                except (DefusedXmlException, ParseError) as exc:
                    raise self._control_failure("reading XML for", domain_name) from exc
                if root.tag != "domain" or root.get("type") not in {"kvm", "qemu"}:
                    raise self._control_failure("reading XML for", domain_name)
                accel = "kvm" if root.get("type") == "kvm" else "tcg"
                power_off(
                    domain,
                    domain_name,
                    clean_shutdown_bound_s(accel),
                    self._sleep,
                    self._clock,
                )
            elif action is PowerAction.RESET:
                domain.reset(0)
            elif action is PowerAction.RESUME:
                # Idempotent like on/off: resuming an already-running domain (a completion-window
                # redelivery after the resume already landed) raises OPERATION_INVALID, the
                # achieved post-state, and is treated as success.
                self._idempotent(domain.resume, "resuming", domain_name)
            elif action is PowerAction.CYCLE:
                domain.reboot(0)
            else:
                # Explicit exhaustiveness: a new PowerAction can never silently fall through to a
                # guest reboot (ADR-0378). ``assert_never`` fails type-check if a member is missed.
                assert_never(action)
        except libvirt.libvirtError as exc:
            raise self._control_failure(f"{action.value}-ing", domain_name) from exc

    @staticmethod
    def _idempotent(call: Callable[[], int], verb: str, domain_name: str) -> None:
        """Run an on/resume call, swallowing the achieved-state error as success."""
        try:
            call()
        except libvirt.libvirtError as exc:
            if exc.get_error_code() != libvirt.VIR_ERR_OPERATION_INVALID:
                raise
            _log.info("%s domain %s: already in target state; treating as ok", verb, domain_name)

    @staticmethod
    def _control_failure(verb: str, domain_name: str) -> CategorizedError:
        return CategorizedError(
            f"libvirt error {verb} domain",
            category=ErrorCategory.CONTROL_FAILURE,
            details={"domain": domain_name},
        )
