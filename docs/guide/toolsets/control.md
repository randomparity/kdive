# control toolset

Use these tools for console observation, diagnostics, power actions, and packet capture.
Each operation returns a job handle. Poll with `jobs.wait` and inspect terminal status and
`refs.result`; a successful job does not always mean the guest reached the state you expected.
For parameters and limits, read the tool's current schema.

## Check state and ownership

`control.force_crash`, `control.diagnostic_sysrq`, `control.watch_for_crash`, and
`control.capture_traffic` require a READY System. `control.power` requires READY for
`on`, `off`, `cycle`, or `reset`, and PAUSED for `resume`. Every tool requires contributor
access except `control.force_crash`, which requires the project's admin role and the
profile's destructive-operation opt-in. Provider capabilities also apply.

A READY System can still be restricted by an external boot activation. Power and diagnostic
SysRq are refused while that restriction exists. Force-crash and watch requests must name
the owning `run_id`; traffic capture already takes a Run ID. Other activation states can
refuse these operations too. Follow the returned state/recovery guidance; changing tools
or omitting the Run does not bypass the restriction.

## Crash and diagnostic evidence

- **`control.force_crash`** crashes the guest through the provider. Its job succeeds, and the System
  becomes CRASHED, only when the provider saw the crash. It does not capture a vmcore or prove that
  the guest produced one. If no crash was seen, see [below](#when-no-crash-was-seen).
  Wait for its job, check System state and console evidence, then use `vmcore.fetch` when
  the System is CRASHED. Wait for capture success before analysis. See
  resource://kdive/docs/guide/toolsets/postmortem.md.
- **`control.diagnostic_sysrq`** sends an allowed diagnostic command and collects console
  output. Local-libvirt supports it; remote-libvirt refuses it for now. On job success,
  `refs.result` is the redacted console artifact ID; read it with `artifacts.get`. Guest
  configuration can reject the command or prevent output, so inspect failures rather than assuming
  a dump. See [below](#when-a-sysrq-command-fails).
- **`control.watch_for_crash`** observes console signatures while your workload runs.
  After its job succeeds, parse the `refs.result` JSON for `fired`, `not_fired` or
  `boot_ended`; a match can be a non-fatal diagnostic. The watch does not mark the System
  CRASHED. For observation windows, concurrent reproduction, and repeat requests, read
  resource://kdive/docs/operating/race-debugging.md.

## Packet capture

Traffic capture is switched off in 0.6.0; needs a redesign before it returns.
`control.capture_traffic` is refused `capability_unsupported` on every provider and guest
architecture. The rest of this section describes the retained tool.

`control.capture_traffic` takes a Run bound to a READY, capture-capable System. Local-libvirt
captures its SSH-forward netdev; remote-libvirt captures the first aliased guest interface.
Neither selects every interface on a multi-interface guest. Run the traffic-producing
workload while capture is active, then wait for the job to finish.

The worker stops after its duration, an observed size threshold, or cancellation. `snaplen`
limits bytes retained per packet; it does not guarantee that packet payloads are excluded.
The optional BPF `capture_filter` is applied after collection, so it does not limit which
traffic is initially captured. Check the schema for bounds and repeat with a new request
when another capture is needed.

On success, `refs.result` is the Run-owned pcap artifact ID. Fetch it with
`artifacts.fetch_raw(run_id, asset="pcap", artifact_id=<refs.result>)`; packet captures are
sensitive and URL-only, so `artifacts.get` will not return them inline. An empty pcap can be
a successful capture with no matching packets. Cancellation does not promise a usable pcap.

## Recovering a guest

For an unrestricted READY System, `control.power(action="reset")` can recover a hung guest;
`resume` returns a PAUSED System to READY after a paused restore. Preserve needed evidence
before either action. Power job success alone does not prove guest boot or SSH readiness.
On libvirt, `cycle` only asks the guest to reboot, and a hung guest can ignore it: use `reset`.

A failed `cycle` or `reset` is not repeated by itself, because the guest may have restarted. Its
job fails with `power_not_repeated`. Look at the console, then call `control.power` again if needed.
If nobody can tell what the last install, boot, power action or SysRq command did, every action except
`resume` is refused with `change_result_unknown`. Call `systems.reprovision` or `systems.teardown` then.
After a debugger call with an unknown result, or if the server was lost while gdb was attached, `off` is
allowed too, because it ends the process that runs the guest. The other actions except `resume` are refused with `debugger_result_unknown`.
Remote-libvirt refuses every action except `resume` for now (`provider_change_not_recoverable`).
0.6.0 refuses `resume` there too (`capability_unsupported`).

### When no crash was seen

A second request could damage a dump. So KDIVE sends one only if the first did not reach the guest
and it sees no sign of a crash. After the request it
looks for the crash for 60 seconds. If it sees none, the job fails and the System stays CRASHING:

| `reason` of the job | Meaning |
|---|---|
| `crash_not_observed` | No crash was seen. The guest may have ignored the request, or the crash takes longer |
| `crash_unknown` | The provider cannot tell |
| `crash_check_failed` | The provider could not be asked |
| `crash_not_repeated` | The request did not reach the guest, and KDIVE did not ask again, because the guest may have crashed by itself. After an upgrade: nobody knows whether it reached the guest. Read the message of the job |

The job also fails, with `system_not_ready`, if the System is torn down while it waits.

KDIVE goes on looking, so check `systems.get` again after a few minutes. Read the console before you give
up. `systems.reprovision` and `systems.teardown` are the ways out, and **both destroy all evidence in
the guest**, including a dump that is still being written.

`control.force_crash` is refused with `guest_not_running` if the guest is off or has stopped. A guest
that crashed by itself can still count as running. It is not refused, but a crash from before the request
does not count, so the System stays CRASHING. If the guest no longer answers, read its console first.

It is refused with `crash_not_observable` if the provider cannot see a crash, as remote-libvirt for now. On
local-libvirt the serial console must have kernel messages with a time, so the kernel needs
`CONFIG_PRINTK_TIME=y` or the boot argument `printk.time=1`.

Local-libvirt needs the panic, or the start of the kernel that saves the dump, on the serial console. A
guest that ignores the NMI, for example without `kernel.unknown_nmi_panic=1`, does not crash. A root user
in the guest can make a running guest look crashed, so CRASHED is no proof against a hostile guest.

A guest with one virtual CPU whose SSH server did not answer before the request, and that saves no dump,
is not seen to crash. Give it a second CPU if you need the crash.

A guest with several virtual CPUs can be called CRASHED although it still runs, if all of this is true:
its SSH server did not answer before the request, a root user in the guest wrote a panic line to the
kernel log after the request, and one program keeps one CPU busy while the others are idle.

If the host rotates the console log between the request and the crash, KDIVE may not see the crash. The
System then stays CRASHING, and `systems.reprovision` or `systems.teardown` is the way out.

### When a SysRq command fails

KDIVE sends each command only once, because the guest may have run it. The output counts only from the
line with which the kernel names the command, for example `sysrq: Show Memory`.

| `reason` of the job | Meaning | What to do |
|---|---|---|
| `sysrq_not_repeated` | The call failed, an earlier attempt did not save the output, or the console names the command more than once | Read the message and the console, correct the cause, then call again if needed. On ppc64le this includes a guest that did not answer the call |
| `no_console_output` | The kernel did not name the command on the console within about ten seconds | Check the kernel configuration that the error names |
| `sysrq_disabled` | `kernel.sysrq` in the guest forbids the command | Allow it in the guest |
| `system_changed_state` | Something else changed the System while the output was read | Check `systems.get`, then call again |
| `sysrq_in_progress` | Another SysRq command was still being read for a minute | Wait for its job, then call again |
| `change_result_unknown` | Nobody can tell whether the guest got the command | `systems.reprovision` or `systems.teardown` |
| `provider_change_not_recoverable` | The provider is remote-libvirt | Not possible for now |

After a command that was canceled, that failed with `no_console_output`, or whose call failed on
ppc64le with `sysrq_not_repeated`, the output of the next identical command may belong to the earlier
one, because the guest can answer late. Read the console before you send the command again. If it does
not show the earlier answer, that answer can still arrive. The same holds for `show_locks` and
`show_backtrace_all_cpus`: a kernel without them prints the same help for both.

The output can contain other console text that the guest printed at the same time. A root user in the
guest can print the same line, so the output is no proof against a hostile guest.

### Other states

For a CRASHED System, capture evidence before teardown. For other states,
inspect `systems.get` and the failed job's recovery guidance. Reinstalling and booting is not
a universal recovery path; state and external-boot gates still apply. A FAILED System can
be torn down with `systems.teardown`, which deletes its disk, and stays FAILED. After its allocation
ends, KDIVE normally does this once by itself, but never after a teardown whose result is unknown.
The teardown job can be refused, and its error then says why: remote-libvirt refuses it for now,
unless a provider-host authority owns the System. See
resource://kdive/docs/guide/toolsets/systems.md for lifecycle operations.
