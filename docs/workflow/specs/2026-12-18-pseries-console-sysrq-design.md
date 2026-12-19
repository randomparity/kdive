# Diagnostic SysRq on pseries guests (#3881)

Decision record: [ADR-0880](../../adr/0880-pseries-console-sysrq-injection.md).

## Problem

`control.diagnostic_sysrq` fails with `no_console_output` on a native ppc64le local-libvirt
guest. `LocalLibvirtControl.diagnostic_sysrq` sends an Alt+SysRq chord with `sendKey`, and a
pseries domain has no keyboard device. The remedy text names a PS/2 keyboard driver, which
does not apply to pseries.

## Design

One trait selects the injection path. `ArchTraits` gets
`sysrq_injection: Literal["keyboard", "hvc-console"]`: `keyboard` for x86_64, `hvc-console`
for ppc64le.

**Provider** (`src/kdive/providers/local_libvirt/lifecycle/control.py`). `diagnostic_sysrq`
keeps its signature and its allowlist check, which runs before the first libvirt call. After
the lookup it reads `os/type@arch` from `domain.XMLDesc(0)` and resolves the trait.

- `keyboard`: the existing `sendKey` call on the same connection, unchanged.
- `hvc-console`, after the `close` call on the first connection:
  1. Call the injected `ensure_event_loop` (default `ensure_libvirt_event_loop`), then open
     a dedicated connection and look the domain up again. The connection closes when the
     method ends.
  2. Open a non-blocking stream with `domain.openConsole(None, stream, 0)`. Flag 0 makes
     libvirt refuse when a console session is active.
  3. Send `b"\x0f"` + the trigger character in one `send` call. A result other than 2 is a
     failure.
  4. Read the stream (4096 bytes for each read, a 50 ms sleep after a would-block result)
     until an acknowledgement marker shows, the stream ends, or 5 seconds pass. Match
     `sysrq: ` and the selected action through its line ending (CR or LF), ignoring case.
     The ADR-0292 refusal text acknowledges any trigger. Only `d` and `l` can lack a
     handler, so only those accept `sysrq: HELP : loglevel(0-9)`. Keep a tail one byte
     shorter than the longest marker between reads.
  5. Call `finish`. With a marker the method returns and the handler capture works as it
     does today (the ADR-0292 disabled marker included). With no marker it raises.

The clock and the sleep are the seams that `LocalLibvirtControl` has now. The `Controller`
port, the remote-libvirt provider and the capability flag do not change.

**Errors** (`details` holds the domain name):

| Condition | Category and message |
| --- | --- |
| `XMLDesc` fails or does not parse | `control_failure`, `libvirt error reading XML for domain` |
| `openConsole` fails | `control_failure`, `libvirt error opening the console of domain`; for `VIR_ERR_OPERATION_FAILED` (active console session) a `remediation` tells the operator to close the other session and try again |
| The second connect or the second lookup fails | `control_failure` with the existing `connecting to libvirt` or `looking up` message |
| The event-loop start, send or receive fails, or `send` does not take both bytes | `control_failure`, `libvirt error sending SysRq to domain`; after a successful `openConsole` the provider calls `abort` |
| No marker inside the bound, or the stream ends | `configuration_error`, `the guest did not acknowledge the SysRq on its console`, `reason=no_console_output`, pseries `remediation` |

A cleanup error in `finish`, `abort` or `close` leaves the result unchanged.

The pseries `remediation` names `CONFIG_MAGIC_SYSRQ=y`, `hvc0` as a kernel console
(`console=hvc0`) with a process that has it open, a `kernel.sysrq` value other than 0 and a
guest that answers inside 5 seconds, and says that an injection the guest did not read can
run at a later console open. A domain architecture outside the trait
table raises the existing `configuration_error` of `arch_traits`.

**Handler** (`src/kdive/jobs/handlers/control/diagnostic_sysrq.py`). The
`no_console_output` remedy names the input path of each architecture (a PS/2 keyboard
driver on x86_64, `hvc0` as a kernel console on local-libvirt ppc64le); the handler logic does not change.

**Agent text** (`src/kdive/kernel_config/requirements.py`). The SysRq feature description
adds one sentence for the local-libvirt ppc64le path.

**Named conditions.**

- `hvc0` is not a kernel console, and the event-loop effect on later connections: see
  ADR-0880, Consequences.
- A console session is active: `openConsole` fails; the job fails with `control_failure`.
- Console that libvirt also logs to a file (each KDIVE domain, `xml.py`): QEMU writes the
  log through a separate descriptor (`chardev/char.c`), so the pty behaves as in the probe.
  The two native functional cells are the proof on a KDIVE-made domain.

## Failure model

1. **Actors and deployments**
   - A worker process on a local-libvirt host: native ppc64le KVM, x86_64 KVM, and ppc64le
     TCG on x86_64.
   - A contributor who calls `control.diagnostic_sysrq`.
   - A local operator with `virsh` access.
2. **Invariants and assets at stake**
   - Only `^O` and one ADR-0285 trigger character reach the guest console.
   - The x86_64 injection stays the `sendKey` chord and does not start the event loop.
   - The pseries call returns only after an acknowledgement.
   - No console byte that the provider reads is stored or logged.
3. **Accepted failure classes**
   - Bytes that QEMU did not read before the stream ended run later (ADR-0880). The
     allowlist bounds the effect to one non-destructive dump.
   - The console carries no request ID. A queued matching response or identical guest
     text can acknowledge a call early and leave its input pending.
   - `send` takes only `^O` (not seen for 2 bytes): the next console byte is a SysRq key,
     and the `^O` of a later KDIVE injection cancels it, so that injection fails with
     `no_console_output`. The console is reachable by the host operator only.
   - A kernel with other header text fails the job after the dump.
   - Two SysRq jobs for one System at the same time: one fails with `control_failure`.
   - A guest that floods the console keeps one worker thread busy for at most 5 seconds.
4. **Covered elsewhere**
   - Native run results: #3848.
   - Capture, redaction, artifact format and the `kernel.sysrq` marker: ADR-0285, ADR-0292.

## Threat model

1. **Boundaries.** Added: worker to guest console input (two bytes). Added: guest console
   output to worker memory (marker scan). Added: the domain XML read that selects the
   injection path. Added: the start of the process-wide libvirt event loop. Widened: none.
2. **Actors.** The contributor controls only the `command` enum value. The guest controls
   the console output. The operator is trusted on the host.
3. **Controls.** The trigger must be a key of the provider trigger table before the first
   libvirt call, and the stream bytes are built from that table. Each read is at most 4096
   bytes, the wait has the 5 second bound, the kept tail is shorter than one marker, and no
   read byte leaves the method. The console opens without `VIR_DOMAIN_CONSOLE_FORCE`.
   The domain XML comes from the host libvirt daemon, the provider parses it with
   defusedxml, and the architecture resolves through the closed trait table (an unknown
   value fails). The event-loop registration is idempotent, adds no credential and no
   listener, and starts only for an allowlisted pseries SysRq.
4. **Out of scope.** A host operator who writes to the guest console directly (trusted
   actor). Remote-libvirt injection (unchanged).

## Success

- On a pseries local-libvirt domain, `diagnostic_sysrq` sends exactly `^O` + trigger for
  each of the 7 allowlisted triggers, does not call `sendKey`, and returns only after an
  acknowledgement marker (the action, the refusal or HELP for an optional handler).
- With no marker it raises `configuration_error` with `reason=no_console_output`.
- On an x86_64 domain it sends the same `sendKey` chord as before, opens no console and does
  not start the event loop.
- The two native `control.diagnostic_sysrq` functional cells pass on ppc64le (run by the
  campaign lead; results owned by #3848).

## Validation

Unit tests in `tests/providers/local_libvirt/test_control.py`,
`tests/domain/platform/test_arch_traits.py` and
`tests/jobs/handlers/test_diagnostic_sysrq_handler.py` cover the trait, both paths, the acknowledgement
wait, the event-loop order and each error row. The plan lists each contract.
