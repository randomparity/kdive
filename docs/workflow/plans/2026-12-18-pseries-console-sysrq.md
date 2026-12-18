# Diagnostic SysRq on pseries guests: plan (#3881)

Goal: `control.diagnostic_sysrq` works on a ppc64le local-libvirt guest.
Architecture: one `ArchTraits` field selects the injection path. `LocalLibvirtControl` sends
`^O` + trigger through `openConsole` for `hvc-console`, waits for the guest acknowledgement
on that stream, and keeps `sendKey` for `keyboard`.
Spec: `docs/workflow/specs/2026-12-18-pseries-console-sysrq-design.md`. Decision: ADR-0876.
Tech stack: Python 3.14, `uv`, `libvirt-python`, `pytest`, `ruff`, `ty`. The campaign lead
runs the two native functional cells after the task.

Expected implementation size: 450–550 changed lines (M) — one task: about 200 source lines and 290 test lines from the file map below; corrected after the build (498 measured), because the first estimate of 220–320 did not count docstrings, comments, the fake stream and the parametrized error-row tests.

## Global Constraints

- The stream carries exactly `b"\x0f"` + one key of `_SYSRQ_KEYCODES`, in one `send` call.
- `openConsole(None, stream, 0)`: no `VIR_DOMAIN_CONSOLE_FORCE`.
- Bound: 5 seconds from the `send`. Poll sleep: 50 ms. Read size: 4096 bytes.
- `ensure_event_loop` runs before the dedicated connection opens, and only in the
  `hvc-console` path. The dedicated connection closes on each exit path.
- The `Controller` port, `remote_libvirt`, the job handler logic and
  `supports_diagnostic_sysrq` do not change. Do not edit `src/kdive/providers/infra/libvirt_event_loop.py`.
- Absolute imports. Lines of 100 characters at most. `just lint` and `just type` must pass.
- A test module must not import another `test_*` module; shared fakes go in `fakes.py`.

## File map

| File | Now | After |
| --- | --- | --- |
| `src/kdive/domain/platform/arch_traits.py` | trait table | adds `sysrq_injection` |
| `src/kdive/providers/local_libvirt/lifecycle/control.py` | `sendKey` for each domain | path by trait; console injection with acknowledgement |
| `src/kdive/kernel_config/requirements.py` | names the x86 path | names both paths |
| `src/kdive/jobs/handlers/control/diagnostic_sysrq.py` | PS/2 remedy text | remedy names both paths |
| `tests/providers/local_libvirt/fakes.py` | fake domain and connection | adds `FakeConsoleStream`, `openConsole`, `newStream` |
| `tests/domain/platform/test_arch_traits.py`, `tests/providers/local_libvirt/test_control.py` | — | new cases |

No caller moves and no path becomes obsolete: this is a clean extension.

## Task 1: the trait and the provider injection path

Interfaces:

```python
type SysRqInjection = Literal["keyboard", "hvc-console"]   # arch_traits.py
ArchTraits.sysrq_injection: SysRqInjection                 # "keyboard" x86_64, "hvc-console" ppc64le
LocalLibvirtControl.__init__(..., ensure_event_loop: Callable[[], None] = ensure_libvirt_event_loop)
LocalLibvirtControl.diagnostic_sysrq(self, domain_name: str, trigger: str) -> None  # unchanged
```

Verification:

- Contract: trait values. Mode: focused-test. Test:
  `test_arch_traits.py::test_sysrq_injection_path_by_architecture`. Red: `AttributeError`
  for `sysrq_injection`. Green: `uv run python -m pytest tests/domain/platform/test_arch_traits.py -q`.
- Contract: path by architecture, the bytes, the acknowledgement wait, the event-loop order
  and the error rows of the spec. Mode: focused-test. Tests:
  `test_control.py::test_diagnostic_sysrq_pseries_*` and
  `test_diagnostic_sysrq_sends_alt_sysrq_keycombo`. Red: `TypeError` for the unknown
  `ensure_event_loop` keyword. Green:
  `uv run python -m pytest tests/providers/local_libvirt/test_control.py -q`.
- Contract: handler `no_console_output` remedy text. Mode: focused-test. Test: the existing
  remedy assertion in `tests/jobs/handlers/test_diagnostic_sysrq_handler.py`, updated to the
  new string. Red: string mismatch. Green: that file, run in the Linux test container
  (database-backed).
- Contract: SysRq feature description. Mode: task-test-not-applicable. Surface: one prose
  sentence in `requirements.py`. Reason: the text is agent-facing prose with no parser; a
  test would only search for wording. Run `just docs-check` and regenerate on drift.

Steps:

1. Add the fakes of step 5 and the tests of step 6, run the two green commands, see the
   red results.
2. In `arch_traits.py` add `Literal` to the `typing` import, add the `SysRqInjection` alias,
   add the field after `fadump_capture` with this comment, and set it in both rows:

   ```python
   #: How the provider injects a magic SysRq: an Alt+SysRq key chord (ADR-0285), or ``^O`` and
   #: the trigger on the hvc kernel console where the machine has no keyboard (ADR-0876).
   sysrq_injection: SysRqInjection
   ```

3. In `control.py` add `Any` to the `typing` import, import `arch_traits` and
   `ensure_libvirt_event_loop` (`kdive.providers.infra.libvirt_event_loop`), and add:

   ```python
   # hvc console SysRq (ADR-0876): ``^O`` then the trigger on the kernel console.
   _HVC_SYSRQ_PREFIX = b"\x0f"
   # Lower-case header text the kernel prints for each trigger (drivers/tty/sysrq.c action_msg).
   _SYSRQ_ACK_TEXT: dict[str, bytes] = {
       "t": b"show state",
       "w": b"show blocked state",
       "m": b"show memory",
       "d": b"show locks held",
       "p": b"show regs",
       "l": b"show backtrace of all active cpus",
       "q": b"show clockevent devices",
   }
   # The kernel.sysrq refusal (ADR-0292) and the help line for a key with no handler.
   _SYSRQ_COMMON_ACKS = (b"this sysrq operation is disabled", b"help : loglevel")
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
   ```

   Add `def openConsole(self, dev_name: Any, st: Any, flags: int) -> int: ...` to
   `_LibvirtDomain` and `def newStream(self, flags: int = 0) -> Any: ...` to `_LibvirtConn`
   (both with the `# noqa: N802` comment that the file uses). `Any` is needed because the
   libvirt stubs type the stream as the concrete `virStream`. Add the keyword parameter
   `ensure_event_loop` to `__init__` and store it as `self._ensure_event_loop`.

4. Replace the body of `diagnostic_sysrq` after the allowlist check, and add the helpers:

   ```python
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

       def _inject_console_sysrq(self, domain_name: str, trigger: str) -> None:
           # A non-blocking stream is read by the libvirt event loop, and only on a connection
           # opened after the registration (ADR-0182), so this path owns its connection.
           try:
               self._ensure_event_loop()
           except libvirt.libvirtError as exc:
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
               domain.openConsole(None, stream, 0)
           except libvirt.libvirtError as exc:
               details = {"domain": domain_name}
               if exc.get_error_code() == libvirt.VIR_ERR_OPERATION_FAILED:
                   details["remediation"] = _CONSOLE_BUSY_REMEDIATION
               raise CategorizedError(
                   "libvirt error opening the console of domain",
                   category=ErrorCategory.CONTROL_FAILURE,
                   details=details,
               ) from exc
           return stream

       def _await_sysrq_ack(self, stream: _ConsoleStream, trigger: str) -> bool:
           markers = (_SYSRQ_ACK_TEXT[trigger], *_SYSRQ_COMMON_ACKS)
           keep = max(len(marker) for marker in markers) - 1
           deadline = self._clock() + _CONSOLE_ACK_BOUND_S
           tail = b""
           while True:
               chunk = stream.recv(_CONSOLE_READ_BYTES)
               if isinstance(chunk, bytes):
                   if not chunk:
                       return False
                   window = tail + chunk.lower()
                   if any(marker in window for marker in markers):
                       return True
                   tail = window[-keep:]
               if self._clock() >= deadline:
                   return False
               if not isinstance(chunk, bytes):
                   self._sleep(_CONSOLE_POLL_S)
   ```

   `_inject_keyboard_sysrq(self, domain, domain_name, keycode)` holds the existing `sendKey`
   block with no change. Module functions beside `_close`: `_abort_stream` calls `stream.abort()`;
   `_finish_stream` calls `stream.finish()` and on `libvirt.libvirtError` calls
   `_abort_stream`. Each one logs a warning for a `libvirt.libvirtError` and does not raise,
   as `_close` does. Update the method docstring (add the `CONFIGURATION_ERROR` no
   acknowledgement case) and the module docstring to name ADR-0876.

5. In `fakes.py` add a `FakeConsoleStream` dataclass (`recv_script: list[bytes | int]`,
   `send_result: int | None`, `sent: list[bytes]`, `closed: list[str]`,
   `raise_on: dict[str, int]`). `send` records the data and returns `send_result`, or
   `len(data)`. `recv` returns the next scripted item, or `-2`. `finish` and `abort` append
   their name to `closed`. Add `FakeDomain.console_opens: list[tuple[object, int]]` with
   `openConsole` (records `(dev_name, flags)`, honours `raise_on`), make `XMLDesc` honour
   `raise_on`, and add
   `FakeLibvirtConn.stream`, `stream_flags` and `closes` with `newStream` and a counted
   `close`. In `requirements.py`, after the sentence that names the PS/2 keyboard driver,
   add that a ppc64le (pseries) guest gets the SysRq on its `hvc0` console and needs `hvc0`
   as a kernel console. In the handler, change the `no_output` remediation to: "build the
   guest kernel with CONFIG_MAGIC_SYSRQ=y (see resource://kdive/contracts/external-build)
   and the SysRq input path of its architecture (a PS/2 keyboard driver, i8042/atkbd, on
   x86_64; hvc0 as a kernel console on ppc64le), and enable kernel.sysrq in the guest for
   this command", and name both paths in the handler docstring.

6. Tests in `test_control.py`. A helper builds a pseries `FakeDomain`
   (`xml_desc='<domain><os><type arch="ppc64le" machine="pseries">hvm</type></os></domain>'`),
   a `_Clock`, and a control whose `connect` and `ensure_event_loop` append to one event list:

   - `..._pseries_writes_ctrl_o_and_trigger` (7 triggers, script = the header of the trigger
     in mixed case): `stream.sent == [b"\x0f" + trigger]`, `sent_keys == []`,
     `console_opens == [(None, 0)]`, non-blocking flag, `closed == ["finish"]`.
   - `..._pseries_registers_event_loop_before_stream_connection`: events are
     `["connect", "ensure", "connect"]` and each connection closes.
   - `..._pseries_waits_for_marker_split_across_reads`: script `[-2, b"sysrq: Show Mem",
     b"ory\n"]`; one 50 ms sleep.
   - `..._pseries_other_trigger_header_is_not_an_ack`: trigger `m`, script
     `[b"sysrq: Show State\n"]`; `CONFIGURATION_ERROR`, `reason == "no_console_output"`,
     `remediation` present, clock at or after 5.0 s and below 5.1 s, `closed == ["finish"]`.
   - `..._pseries_disabled_marker_is_an_ack` and `..._pseries_help_line_is_an_ack`.
   - `..._pseries_stream_end_is_not_an_ack`: script `[b""]`; `CONFIGURATION_ERROR`, no sleep.
   - `..._pseries_short_send_is_control_failure`: `send_result=1`; `closed == ["abort"]`.
   - `..._pseries_active_console_is_control_failure`: `raise_on={"openConsole":
     VIR_ERR_OPERATION_FAILED}` has `remediation`; `VIR_ERR_INTERNAL_ERROR` has none;
     nothing is sent and the connection closes.
   - `..._pseries_stream_error_aborts`: `raise_on={"recv": VIR_ERR_INTERNAL_ERROR}`.
   - `..._unreadable_xml_is_control_failure`: `xml_desc="<domain"`, and `raise_on={"XMLDesc":
     VIR_ERR_INTERNAL_ERROR}`. `..._domain_without_arch_is_configuration_error`.
   - `..._event_loop_error_is_control_failure`; `test_sysrq_tables_have_the_same_triggers`
     (`_SYSRQ_ACK_TEXT` and `_SYSRQ_KEYCODES` keys are equal).
   - `..._unknown_trigger_opens_nothing`: trigger `z` on pseries; no connection opens.
   - Extend `test_diagnostic_sysrq_sends_alt_sysrq_keycombo`: `console_opens == []` and the
     event list has no `ensure`.

7. Run both green commands, `tests/test_test_module_dependencies.py`, `just lint`,
   `just type`, `just docs-check`. Commit:
   `fix(control): inject SysRq through the hvc console on pseries`.

Acceptance: the spec Success items 1 to 3. Rollback: revert the commit.
