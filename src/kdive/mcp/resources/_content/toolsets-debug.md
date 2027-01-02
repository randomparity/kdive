# debug toolset

Use GDB to halt and inspect a live kernel. `debug.start_session` takes a **Run ID** and
`transport="gdbstub"`; subsequent operations take the returned **DebugSession ID**. Starting,
controlling, and ending a session require contributor access. Read each tool's schema for
its limits and returned fields.

In 0.6.0 the `drgn-live` transport and the `faultinject.*` tools are switched off for ppc64le
guests and remote-libvirt hosts (`capability_unsupported`). GDB over `gdbstub` is not affected.

Provision the System with `gdbstub: true` in the profile's `debug` mapping before this workflow. Attach requires a
completed build, a successful boot result, and a bound System in READY or PAUSED state;
a build's `succeeded` status alone is insufficient. A declared console-only crash is not a
live-debug target. A `crashed_halted_live` boot can instead permit GDB attachment. Only one
session per transport can occupy a System at a time.

If GDB support was omitted from the profile, reprovisioning a READY System with a changed
profile rebuilds the guest; preserve needed evidence first. See
resource://kdive/docs/guide/toolsets/systems.md for provision and snapshot constraints.

GDB-stub boots add `nokaslr` to disable KASLR so symbols match the running kernel. The
console line `Unknown kernel command line parameters "nokaslr", will be passed to user space`
is benign: the early-boot handler has already consumed the option.

## Session lifecycle

- `debug.start_session` — attach a GDB session to a booted system's stub.
- `debug.get_session` — read the status of a debug session.
- `debug.list_sessions` — list the debug sessions you can see.
- `debug.end_session` — detach and end a session when done.

At the end of a gdb session its breakpoints and watchpoints are removed and the guest runs on, also if
gdb had halted it. The guest of a paused System stays halted. `guest_execution` in the reply says how the
guest was left: `running`, `halted`, or `unknown` if gdb did not answer now or earlier, or if the
guest was powered off, installed, booted or replaced, or was already in an unknown state.

A gdb session has no time limit. **A session that you forget keeps its guest halted**, so end it when you
are done. Any contributor of the project can do that; `debug.list_sessions` lists the sessions. KDIVE ends
a gdb session by itself when

- the lease of the System ends or the System is torn down or reprovisioned,
- a kernel is installed in the System with `runs.install`; if the guest was not powered off for that, it
  stays halted, or keeps its breakpoints, until you boot it with `runs.boot`,
- the guest is booted, powered on or off, power-cycled, reset or crashed by KDIVE, or
- the server stops or restarts. At a normal stop gdb leaves each guest as at `debug.end_session`, and the
  reconciler ends the sessions afterwards. If the server is lost while gdb is attached, nobody knows how gdb
  left the guest. The guest is then refused with `debugger_result_unknown`, see [below](#recorded-calls).
  The same holds if the server restarts, also normally, after an install has ended the session and before the
  guest is booted: boot it, or power it off with `control.power` if the install failed. If nobody knows what
  the install did, only `systems.reprovision` and `systems.teardown` are left.

A `drgn-live` session still ends about two minutes after its start, even if it is in use. Calls to a session
that has ended are refused with `not_live`. Start a new session then.

## Run control

- `debug.continue` — resume a halted kernel and wait for a stop event; with `wait=false` it
  returns `running` at once and leaves the kernel running between calls. While it runs, other
  debug tools refuse with `inferior_running` until `debug.interrupt` or `debug.continue`. If the
  virtual machine hangs at that moment, the guest may start later, or not at all. A `debug.interrupt`
  that succeeds rules out a late start; one that gets no answer does not.
- `debug.interrupt` — halt a running kernel to inspect it; `halted_by` says what halted it.
- `debug.advance` — advance a stopped kernel by one step; `mode` picks the unit:
  - `into` — one source line, into called functions.
  - `over` — one source line, over called functions.
  - `instruction` — one machine instruction (works without debug symbols).
  - `out` — resume until the current function returns; it needs a frame that can return.

Inspect the returned stop reason and `data.timed_out` before assuming the intended stop
was reached. A ppc64le guest under KVM cannot single-step: `into`, `over` and `instruction`
return `not_implemented` with `data.code` `single_step_unsupported` and leave the guest
halted. Use `out`, or a breakpoint and `debug.continue`, there. End the session with
`debug.end_session` when inspection is complete.

## Recorded calls

Each call that changes the guest is recorded: the attach, run control, breakpoints, watchpoints and the
end of the session. The first call of a session attaches gdb, so it is recorded even if it only reads.

The audit log names the user of each recorded call that a user made, also if the call fails. The `transition` of its entry then
ends with `:failed`, `:partial`, `:unknown` or `:nothing`. If the server is lost during a call, the entry is
written later by `system:reconciler`, and `audit.query` does not show the user. The host operator can find
them; the runbook "System held by a debugger call" says how.

A call can be refused:

| `code` or `reason` | What happened | What to do |
|---|---|---|
| `not_live` | The session has ended | `debug.start_session` |
| `session_outdated` | A kernel was installed, or the guest was restarted, crashed or replaced, after the session had started, or the server was restarted | `debug.end_session`, then `debug.start_session` |
| `system_not_ready` | The System is not ready or paused, or is about to be torn down | `systems.get` |
| `debugger_result_unknown` | An earlier call was cut off because gdb did not answer, or the server was lost while gdb was attached, and nobody can tell what happened to the guest | `runs.boot` with `force=true`, `control.power` with `off`, `systems.reprovision` or `systems.teardown` |
| `change_result_unknown` | Nobody can tell what an install, boot, power action or SysRq command did | `systems.reprovision` or `systems.teardown` |
| `service_run_missing` | Nobody recorded the start of this server | The host operator must run it as a systemd service |
| `service_run_refused` | The database refuses the recorded start of this server | The host operator must check that the database login of the server has the role `kdive_server`, and restart the server |
| `provider_change_not_recoverable` | The provider is remote-libvirt | Not possible in 0.6.0, which switches remote-libvirt off; `drgn-live` is refused there too |
| `transport_stall` | gdb did not answer, or died, and was ended. If it dies while `debug.continue` waits, the error comes only at the end of the wait | `debug.end_session`, then `debug.start_session` |
| `debugger_lost` | gdb was ended after an earlier `transport_stall` | `debug.end_session`, then `debug.start_session` |
| `change_not_saved` | The database did not confirm the record, so gdb was not called | Call again |
| `audit_not_saved` | The audit entry of a call that changes no guest could not be saved, so its answer is withheld | Call again |

After a `transport_stall` of a call that changes the guest, the System is held until KDIVE has proved that
the virtual machine will not carry out the call later. That usually takes less than a second. The result
of the call is then unknown, so the next session is refused with `debugger_result_unknown` until one of
the actions in that row has completed. After a read, or if gdb had not connected to the guest yet, nothing
is unknown and a new session can start while this server runs. The guest stays halted until then if it was halted.

If the System stays held (`system_held`), the virtual machine hangs, another debugger is attached to
it (the message then names the port), or the database does not save the end of the call. The host operator
can end the hold without a reboot of the host; the runbook "System held by a debugger call" says how.

## Breakpoints and watchpoints

- `debug.set_breakpoint` — set a breakpoint at a symbol (a bare C function or variable name; not an address).
- `debug.list_breakpoints` — list each breakpoint and watchpoint with its number, kind and location.
- `debug.clear_breakpoint` — remove a breakpoint.
- `debug.set_watchpoint` — trap a write to a data address. A ppc64le guest under KVM cannot
  insert one; the call returns `not_implemented` with `watchpoint_unsupported` and arms
  nothing. A stub that refuses the insert itself returns the same code under
  `debug_attach_failure`. gdb inserts watchpoints on resume, so one it cannot insert (a
  refusing stub, or too many armed watchpoints) fails the next resume, where gdb
  reports it as the resume's error, with `debug_attach_failure` and `watchpoint_insert_failed`
  (`data.verb`, `data.watchpoint`); remove a watchpoint with `debug.clear_watchpoint`, then retry. A watchpoint the stub accepts
  but never traps shows as a `debug.continue` timeout.
- `debug.list_watchpoints` — list the current watchpoints.
- `debug.clear_watchpoint` — remove a watchpoint.

## Inspecting state

- `debug.list_threads` — list the guest CPUs (gdbstub threads) and which one reads use.
- `debug.select_thread` — choose the CPU that register and stack reads act on, or clear the choice.
- `debug.read_registers` — read the CPU registers at the halt; `data.thread_id` names the CPU read.
- `debug.read_memory` — read kernel memory at an address. A ppc64le guest under KVM reads only
  ranges inside `0xc000000000000000` (included) to `0xc0003d0000000000` (excluded); any other range
  returns `not_implemented` with `address_outside_linear_map`. An address in that window above the
  guest's RAM is not refused and reads physical address space, which can be a device. In 0.6.0 you
  cannot read other memory of a live ppc64le guest.
- `debug.resolve_symbol` — resolve a symbol name to an address.
- `debug.backtrace` — unwind the call stack at the halt; `data.thread_id` names the CPU walked.
  On a ppc64le guest under KVM, the frames of a stop in user mode can be wrong (read from the code,
  not observed).
- `debug.read_frame` — read one stack frame with its arguments and locals. On a ppc64le guest
  under KVM a value that points to user memory can be wrong (read from the code, not observed).
- `debug.disassemble` — disassemble instructions around an address. A ppc64le guest under KVM has
  the same range limit as `debug.read_memory` for the `instruction_count` * 16 bytes that gdb reads.

`debug.resolve_symbol` yields an address; it does not evaluate member, array, or type-aware
expressions. For typed reads such as a struct field, use `introspect.script` on a separate
`drgn-live` session (not available for ppc64le guests in 0.6.0). That path requires a running guest and its own transport/debug-info
prerequisites: resource://kdive/docs/guide/toolsets/introspect.md.

## Guest fault injection

- `faultinject.inspect` — read the `failslab` and `fail_page_alloc` knobs of a ready
  local-libvirt System: whether each exists, whether it is armed, and its current
  probability and times. It needs no debug session and only viewer access.
- `faultinject.set` — arm one knob (contributor). `probability` is 1 to 100 percent and `times` is
  a finite count of injected failures (1 to 1000000; -1 and 0 are refused), so a fault ends by
  itself even if the guest can no longer be reached. `interval`, `space`, `verbose` and, for
  `fail_page_alloc`, `min_order` are optional and keep the guest value when omitted. The result is
  the state read back from the guest.
- `faultinject.reset` — write the kernel defaults to one knob, or to every knob the kernel has
  (contributor). `faultinject.inspect` suggests it while a knob is armed.

## Modules

- `debug.list_modules` — list the loaded kernel modules and their base addresses.
- `debug.load_module_symbols` — load a module's debug symbols so its frames resolve.

A ppc64le guest under KVM refuses both with `not_implemented` and `module_memory_unsupported`,
because its gdbstub cannot read module memory. Live drgn is switched off there in 0.6.0. After a
crash and a capture, `introspect.from_vmcore` lists the loaded modules, and `postmortem.crash` can
read module memory from the core (`mod`, `rd`).
