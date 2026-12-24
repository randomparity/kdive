# Does restarting the libvirt daemon end old requests? (#3988)

**No.** A restart drops requests that are still waiting in the daemon. It does not stop work the
daemon has already passed to QEMU. An old destroy killed a guest that the new daemon had just
reported as running, and an old memory dump ran to completion under the new daemon. So for a
request whose stage is unknown, a host reboot stays the only accepted proof
([ADR 0902](../../adr/0902-claim-begin-settle-and-recover-job-work.md)).

## Setup

Date: 2026-12-23. Host: a disposable Fedora 44 x86_64 host with hardware KVM and no other guests.

| Component | Version |
|---|---|
| libvirt | 12.0.0-5.fc44, modular daemons |
| QEMU | 10.2.2-1.fc44 |
| systemd | 259.10-1.fc44 |
| Kernel | 6.19.10-300.fc44 |

`virtqemud` runs the requests for `qemu:///system`, so it is the daemon to restart. Its unit has
`KillMode=process`: systemd stops only the main process and leaves its children running.

## Method

Each run started a target guest and an unrelated bystander guest, sent one request from a separate
client process, killed that client with SIGKILL while its call was pending, then restarted
`virtqemud`. A run counts as "acted after" only if the effect appeared after a new service run had
answered a call. The guest was a boot sector that writes one character to its serial port at each
boot, one at each NMI and a steady heartbeat, so late effects are visible.

- **Clean** is `systemctl restart`. **Killed** is SIGKILL to the daemon, which systemd then starts
  again. The control has no restart.
- **Waiting in the daemon:** the thread pool was cut to one worker with `virt-admin`, and that
  worker was blocked by a query to a third guest whose QEMU was stopped with SIGSTOP.
  `jobQueueDepth` was 1 before and after the client died.
- **Sent to QEMU:** the target's QEMU was stopped with SIGSTOP, so it had received the monitor
  command or SIGTERM but had not reacted. It was resumed after the restart. SIGSTOP stands in for a
  QEMU that is slow to respond.
- **Dump:** a memory-only dump of an 8 GiB guest, the call KDIVE uses. In the killed runs nothing
  was slowed down.

## Results

Runs in which the old request acted after the restart:

| Request when the daemon went away | Control | Killed | Clean |
|---|---|---|---|
| Waiting in the daemon: destroy, create, reset, NMI | 20 of 20 | 0 of 40 | 0 of 32 |
| Same, waiting in `virtproxyd`: destroy, reset | 6 of 6 | 0 of 10 | 0 of 6 |
| Destroy, SIGTERM sent | 5 of 5 | **20 of 20** | 0 of 5: finished before the restart returned |
| Reset, sent to QEMU | 5 of 5 | **3 of 54** | 0 of 6 |
| NMI, sent to QEMU | 5 of 5 | **22 of 54** | **1 of 6** |
| Dump, finishing within 30 s | 3 of 3 | **16 of 16** | 0 of 3: finished before the restart returned |
| Dump, taking longer than 30 s | not run | not run | **5 of 5** |
| Create, emulator taking 6 s to start | 3 of 3 | 0 of 10, but see below | 0 of 3: finished before the restart returned |

The waiting-in-daemon clean runs include 20 in which the blocking request finished while the daemon
was stopping. The daemon still dropped the waiting request.

**Destroy.** After the restart the new daemon listed the guest as running. When QEMU resumed, it
exited. In the 10 runs that checked, QEMU's log named the dead daemon's process as the sender of
the signal. In 20 runs with a stopped QEMU and no request, the guest always survived.

**Dump.** On a clean stop the daemon waits 30 s for running calls, then gives up. After that, or
after SIGKILL, QEMU keeps writing the core file and a `libvirt_iohelper` process from the old
service run stays in the unit's control group. Libvirt still
listed the guest as paused after the dump ended. For
the clean runs over 30 s, the helper was stopped with SIGSTOP to make the dump slow.

**Create.** The guest never ran, but its emulator process was still there when the new daemon
answered. The new daemon killed it about 5 s later.

**Do running guests survive?** Bystanders did in all 290 restart runs that checked one. The guest
that the old request was sent to did not always: if QEMU answered an old monitor command after the
restart, the new daemon logged `Unexpected JSON reply` and killed the guest. This happened even
with a harmless status query. The guest was lost in 14 of the 54 killed reset runs, 20 of the 54
killed NMI runs and 3 of the 12 clean ones. In the reset runs that hid whether the reset itself had
acted.

**Ordinary timing.** The daemon was also killed at varying moments inside normal calls. Of 88
interrupted creates, one still changed state after the new daemon answered; none left an unlisted
QEMU process. Interrupted creates also left files behind, and once a later create failed with
`Setting different SELinux label on ... which is already in use`. All 72 interrupted destroys had
finished by the time the new daemon answered.

The libvirt 12.0.0 source agrees: a stopping [thread pool][pool] frees waiting jobs without running
them, the [daemon][daemon] stops waiting after 30 s, and [reconnecting][process] kills a guest that
was still starting or whose monitor fails.

## What this means for recovery

- A new `virtqemud` service run (a changed systemd `InvocationID`) proves only that requests
  waiting in the old one are gone. It is not proof that the provider is idle, so the witness has
  nothing to record for that purpose. An empty control group does not help: QEMU runs outside it.
- "Running" from a new daemon is not proof that an old destroy has ended.
- After a restart interrupted a destroy, the guest was reported as shut off for reason "unknown",
  "crashed" or "daemon", never "destroyed".

## Repeat it

[`reproduce.py`](libvirt-daemon-restart-3988/reproduce.py) covers the waiting, destroy and dump rows
and does not depend on the CPU architecture. Its final version gave the same answers on this host: 5
control, 15 killed and 5 clean runs of each case. The other rows came from a longer x86-only probe
that is not kept here.

## Not proven

- ppc64le, other libvirt or QEMU versions, the monolithic `libvirtd`, and `qemu:///session`.
- Snapshot, revert, device hot-plug and guest agent calls.
- How often a real QEMU is slow enough for a late destroy, reset or NMI. The dump needs no such
  delay.
- Whether ending the target's QEMU process as well as restarting the daemon would be enough. No
  request acted on a guest after its old QEMU process had gone, but this test was not designed to
  prove that.

All test guests and files were removed, and the libvirt services were left as they were found.

[pool]: https://github.com/libvirt/libvirt/blob/v12.0.0/src/util/virthreadpool.c
[daemon]: https://github.com/libvirt/libvirt/blob/v12.0.0/src/rpc/virnetdaemon.c
[process]: https://github.com/libvirt/libvirt/blob/v12.0.0/src/qemu/qemu_process.c
