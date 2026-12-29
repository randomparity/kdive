# System held by a debugger call

A gdb command that was cut off can still reach the virtual machine later: when it runs on after a hang,
or when another debugger lets go of it. KDIVE therefore holds the System until it has proved that this
cannot happen any more
([ADR-0902](../../adr/0902-claim-begin-settle-and-recover-job-work.md), amendment "the debugger on
local-libvirt"). Normally that takes less than a second. Use this runbook when the hold does not end.

## Symptom

Tools refuse the System with `system_held` and a `data.recovery` whose `operation` begins with `debug_`.
`systems.get` shows the same `data.recovery` when the server has ended or the call is older than five
minutes. The log of the server or reconciler names the cause, with `stays held`:

| The log says | What it means |
|---|---|
| `a debugger connection to port N is still open` | QEMU hangs, or somebody else has a debugger attached to it |
| `QEMU, process N, does not answer its monitor` | QEMU hangs |
| `QEMU process N is ending` | A QEMU was ended, and the kernel has not finished with it yet. It can be any QEMU of the host, because an ending process no longer shows its name. Look at it with `ps -fp N`, and repair what it waits for |
| `libvirt could not ask QEMU, process N` | Usually libvirt is down or busy. Check it with `virsh --connect URI domstate DOMAIN`, and repair it or wait. If libvirt does not know the domain or calls it `shut off`, process N does not belong to it: see the next row |
| `more than one process has the name of the domain`, `process N has the name of the domain, but no port` | A process with the arguments of this QEMU is there that does not belong to libvirt. Look at it, for example with `ps -fp N`, and end it |
| `the end of debugger change … was not saved` | The database did not save the end of the call or its audit entry. The server tries again every 30 seconds. Repair the database: the word in brackets names its error. The steps below about QEMU do not help |
| `the gdb process could not be ended` | The gdb of the server does not end |
| `the state of QEMU could not be read`, `cannot see the processes of the host` | The server or reconciler may not read `/proc`, or runs in a container |
| Nothing | The server that made the call has stopped, and nobody has recorded its end |

## Clear it

1. If the server has stopped, start it again on the same host. The start also records the missed end of
   the old one; see [recorded starts and ends](../systemd.md#recorded-starts-and-ends).
2. Look for a debugger that is not KDIVE's, with the port from the log. Run this as root on the host:

   ```bash
   ss -tnp state all "( sport = :N or dport = :N )"
   ```

   Close it. The hold ends within a minute.
3. If QEMU hangs, end it. This loses the state of the guest, but not its disk. Use the libvirt that
   `KDIVE_LIBVIRT_URI` names, and the domain name from `systems.get`:

   ```bash
   virsh --connect qemu:///system destroy DOMAIN
   ```

   This does not need the monitor of QEMU. The hold ends within a minute, because no QEMU is left that
   could carry out the call.
4. If the process of QEMU is still there afterwards, it waits in the kernel, usually for storage. Repair
   that, or reboot the host.

Then nobody knows what the call did to the guest. Start the guest again with `runs.boot` and
`force=true`, or use `systems.reprovision` or `systems.teardown`. Debug sessions from before are
outdated: end them and start new ones.

## Find who made the call

Each recorded debugger call names its caller and the debug session, also while it holds the System and if
its result is unknown. No tool shows this for a change. Ask the database, with the ID of the System:

```sql
SELECT e.begun_at, e.operation, e.result, e.requested_by, e.requested_agent_session,
       e.debug_session, a.principal AS entry_by, a.transition
FROM effects AS e
LEFT JOIN audit_log AS a ON a.change_id = e.id
WHERE e.system_id = 'SYSTEM_ID' AND e.operation LIKE 'debug\_%'
ORDER BY e.begun_at DESC
LIMIT 20;
```

- `requested_by` is the user whose call caused the change. For an attach that is the first user who
  needed gdb, and not always the one who started the session.
- It is empty for a `debug_detach` that the server made by itself: when it stopped, or because the session
  had ended without a user. It is empty too if a user of another project needed the port. It is also empty for changes from before migration 0233. `debug_session` is the `id` of the
  session in `debug_sessions`, whose `principal` started it. It is empty for changes from before the
  migration.
- `transition` ends with `:failed`, `:partial`, `:unknown` or `:nothing` if the call did not succeed;
  `:nothing` means that it was recorded but not made. If the server was lost, the reconciler wrote the
  entry: `entry_by` is then `system:reconciler`, `transition` is `held->recovered:` with the result, and
  `on_behalf_of` in `audit_log` names the caller too.
- There is no entry while the change is open (`result` is empty).

Admins of the project see the entries with `audit.query`, but not `on_behalf_of` or the change.

## A guest that starts late

`debug.continue` with `wait=false` holds the System only until gdb has answered `running`. If QEMU hangs at
that moment, the tool still answers `running`, but the guest starts only when QEMU works again, or not at
all. No hold and no message shows this. Call `debug.interrupt` in the same session to find out:

- If it succeeds, the guest is halted, and the earlier `debug.continue` cannot start it any more.
- If it gets no answer, the guest can still start when QEMU works again. The System is then held as
  described above, and the result is unknown.
