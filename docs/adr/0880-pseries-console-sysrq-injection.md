# 0880 — Inject the diagnostic SysRq through the hvc console on pseries guests

## Status

Accepted (2026-12-18)

This decision extends ADR-0285 for local-libvirt pseries guests. ADR-0280 stays in force.

## Context

ADR-0285 injects the diagnostic SysRq as an Alt+SysRq key chord with `sendKey`. A pseries
domain has no keyboard device, so the chord reaches no input driver and
`control.diagnostic_sysrq` fails with `no_console_output` on a native ppc64le guest (#3881).
The pseries console is `hvc0`. The Linux `hvc_console` driver treats the byte `^O` (0x0f)
and then one character on the kernel console as a magic SysRq (`CONFIG_MAGIC_SYSRQ=y`), and
`kernel.sysrq` governs that path as it governs the keyboard path.

ADR-0280 records that no console input path exists and rejects an agent-driven console
write path. ADR-0285 keeps the destructive SysRq keys out of the `SysRqCommand` enum.

## Decision

For a local-libvirt domain whose architecture has the `hvc-console` SysRq injection trait
(ppc64le), `LocalLibvirtControl.diagnostic_sysrq` opens the first console of the domain with
`openConsole` and writes exactly two bytes: `^O` and the allowlisted trigger character.
An architecture with the `keyboard` trait (x86_64) keeps the `sendKey` chord unchanged.

This is the first console write path on the worker side. Its limits are part of the
decision:

- The two bytes come only from the constant `^O` and the ADR-0285 trigger table of the
  provider. No tool argument, job payload text or guest output reaches the stream.
- The path stays out of the MCP surface. ADR-0280 still governs: KDIVE has no interactive
  console tool and no agent-driven console input.
- The provider opens the console without `VIR_DOMAIN_CONSOLE_FORCE`. An active console
  session on the domain makes the injection fail with `control_failure`; KDIVE does not
  disconnect that session.
- Delivery is observed. QEMU reads pty input only after its connect poll (a 1000 ms timer in
  `chardev/char-pty.c`) finds the stream open, so the provider keeps the stream open and
  reads it until the guest prints the acknowledgement, for at most 5 seconds. The
  provider matches the complete action header (for example `sysrq: Show Memory`) through
  the line ending, or the ADR-0292 refusal text. It accepts the SysRq HELP header only
  for `d` and `l`, whose handlers depend on LOCKDEP and SMP respectively (Linux v6.19,
  `drivers/tty/sysrq.c`). HELP acknowledges input but provides no dump.
  With no acknowledgement the call fails with `configuration_error`
  (`reason=no_console_output`) and a remedy for the pseries path; it does not report success.
- The provider reads console bytes only to find that text, keeps a tail shorter than the
  longest marker, and stores or logs none of them. Capture, redaction and the artifact stay
  with the ADR-0285 handler.
- A non-blocking libvirt stream needs the libvirt event loop (ADR-0182). The pseries path
  calls `ensure_libvirt_event_loop()` and then opens a dedicated connection for the stream,
  which it closes after the call. A worker that injects no pseries SysRq does not start the
  event loop.

## Consequences

- A ppc64le guest needs `CONFIG_MAGIC_SYSRQ=y`, `hvc0` as a kernel console (`console=hvc0`,
  which KDIVE renders), a process that has `hvc0` open (the driver reads input only then),
  a `kernel.sysrq` value other than 0, and an answer inside 5 seconds. If `hvc0` is not a
  kernel console, the two bytes are console input for the process on `hvc0`, no header
  returns and the job fails with `no_console_output`.
- If the stream ends before QEMU reads the bytes (a worker that stops, or a QEMU that does
  not poll inside the bound), the two bytes stay in the pty and the guest runs that
  allowlisted SysRq at a later console open. The acknowledgement names the trigger, so the
  action header of another trigger does not match. Identical queued or guest-written
  headers and shared refusal or HELP text cannot establish which input the guest consumed.
  A failed send or receive gives a retryable `control_failure` (ADR-0285 accepts an extra
  dump). Cleanup errors preserve the observed outcome.
- A kernel whose header text differs from the provider table is not acknowledged, and the
  job fails after the dump occurred.
- The 5 second bound comes from a native KVM guest (acknowledgement in 0.26 s to 1.03 s).
  No TCG measurement exists, and the bound does not use the TCG deadline multiplier. A TCG
  guest that answers later fails the job after the dump occurred.
- A `virsh console` session of an operator, or a second SysRq job for the same System at the
  same time, makes one injection fail with `control_failure`. A retry after the session
  ends succeeds.
- A pseries injection adds about 1 second (the QEMU poll) before the capture poll starts.
- After the first pseries SysRq in a worker process, libvirt connections that the process
  opens later have their incoming data read by the event-loop thread. Synchronous calls on
  those connections do not change. KDIVE sets no client keepalive; the daemon can send
  keepalive requests on those connections, and the event-loop thread answers them. The
  remote-libvirt console hosting runs in this mode now (ADR-0182).
- libvirt counts references on a connection. It releases each connection of the call when
  the last domain or stream object of that connection is freed, which is at the end of the
  call and not at the `close` call.
- Remote-libvirt keeps `sendKey`, so the tool still fails on a remote-libvirt ppc64le guest.
  Its console collector holds the console session, so this decision does not transfer to
  it without a new decision.

## Considered & rejected

- **Add a USB keyboard to the pseries domain and keep `sendKey`.** verified: the pinned
  ppc64le kernel fixture has `CONFIG_USB_HID=y` and no `CONFIG_USB_XHCI_HCD` (issue #3881
  evidence at `46ad2e2bd`), so the default pseries USB controller has no guest driver.
- **Make the capability architecture-aware and not advertise it for ppc64le.** judgment:
  fit — the tool then does not exist on the architecture where a wedged guest has the
  fewest other diagnostics, and the operator selected injection (Q-3881-DESIGN = A).
- **Open the console with `VIR_DOMAIN_CONSOLE_FORCE`.** judgment: cost — a diagnostic must
  not disconnect the console session of an operator.
- **Write the bytes and call `finish` at once.** verified: on a pseries guest (kernel 6.19,
  system daemon, 2026-12-18) 10 injections of `send(b"\x0fm"); finish()` added 0 headers to
  the guest log, and the 10 queued pairs ran at a later console open.
- **Hold the stream open for a fixed 2 seconds, with no read.** judgment: fit — a sleep
  tied to a QEMU constant does not observe delivery, and a late QEMU poll leaves a queued
  injection with a success result.
- **Poll the non-blocking stream with no event loop.** verified: ADR-0182 measured 0 bytes
  from that read (each read returns would-block).
- **Read a blocking stream with no event loop.** judgment: fit — ADR-0182 shows that the
  read returns data, but it has no timeout, so the bound needs a second thread that aborts
  the stream.
- **Start the event loop for each worker at composition.** judgment: cost — it changes the
  libvirt connections of workers that never inject a pseries SysRq.
- **Do nothing.** verified: the two native `control.diagnostic_sysrq` functional cells fail
  at `46ad2e2bd` (issue #3881), and epic #2818 closes only when its cells pass.
