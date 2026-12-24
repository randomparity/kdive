# Does restarting the libvirt daemon end old requests? (#3988)

**No.** A restart is certain to end only the requests that no worker thread has picked up yet.
Later stages can still act: an old destroy killed a guest that the new daemon had just reported as
running, and an old memory dump ran to completion under the new daemon. KDIVE cannot tell which
stage a dead client's request had reached, so a host reboot stays the only accepted proof ([ADR
0902](../../adr/0902-claim-begin-settle-and-recover-job-work.md)).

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
- **No worker thread yet:** `virt-admin` cut the thread pool to one ordinary worker and no priority
  workers, because destroy is a high-priority call that would otherwise skip the queue. A query to
  a third guest, whose QEMU was stopped with SIGSTOP, blocked that worker. `jobQueueDepth` was 1
  before and after the client died.
- **Waiting for the guest:** a query and a reset to the same guest each had a worker thread. The
  reset waited for the query, and the query for a stopped QEMU.
- **Sent to QEMU:** the target's QEMU was stopped with SIGSTOP, so it had received the monitor
  command or SIGTERM but had not reacted. It was resumed after the restart. SIGSTOP stands in for a
  QEMU that is slow to respond.
- **Slow create:** the guest's emulator was a script that waited 6 s before it started QEMU. That
  guest ran without an SELinux label.
- **Dump:** a memory-only dump of an 8 GiB guest, the call KDIVE uses. In the killed runs nothing
  was slowed down.

## Results

Runs in which the old request acted after the restart:

| Request when the daemon went away | Control | Killed | Clean |
|---|---|---|---|
| No worker thread yet: destroy, create, reset, NMI | 20 of 20 | 0 of 40 | 0 of 32 |
| Queued in `virtproxyd`, only `virtqemud` restarted | 6 of 6 | 0 of 10 | 0 of 6 |
| Reset waiting for the guest, QEMU still stopped | 5 of 5 | 0 of 15 | 0 of 3 |
| Same, QEMU resumed while the daemon was stopping | n/a | n/a | 0 of 10, done before |
| Destroy, SIGTERM sent | 5 of 5 | **20 of 20** | 0 of 5, done before |
| Reset, sent to QEMU | 5 of 5 | **3 of 54** | 0 of 6 |
| NMI, sent to QEMU | 5 of 5 | **22 of 54** | **1 of 6** |
| Dump, finishing within 30 s | 3 of 3 | **16 of 16** | 0 of 3, done before |
| Dump, taking longer than 30 s | not run | not run | **5 of 5** |
| Slow create | 3 of 3 | 0 of 10, see below | 0 of 3, done before |

"Done before" means that the request finished while the old daemon was stopping. In 20 of the 32
clean runs in the first row, the blocking request finished during the stop; the daemon still
dropped the waiting one.

**Waiting for the guest.** A clean stop lets running calls finish, and a call that waits for its
guest counts as running. Once QEMU responded, the stopping daemon issued the reset in all 10 runs,
although its client was dead. The daemon stopped in about a second, well inside its 30 s limit, so
the reset itself came before the new daemon; only the guest's boot output appeared later.

**Destroy.** After the restart the new daemon listed the guest as running. When QEMU resumed, it
exited. In the 10 runs that checked, QEMU's log named the dead daemon's process as the sender of
the signal. In 20 runs with a stopped QEMU and no request, the guest always survived.

**Dump.** On a clean stop the daemon waits 30 s for running calls, then gives up. After that, or
after SIGKILL, QEMU keeps writing the core file and a `libvirt_iohelper` process from the old
service run stays in the unit's control group. Libvirt still listed the guest as paused after the
dump ended. For the clean runs over 30 s, the helper was stopped with SIGSTOP to slow the dump.

**Slow create.** The emulator process outlived the daemon and still went on to start QEMU. libvirt
starts QEMU with the guest paused, and the new daemon killed it about 5 s after the restart, when
QEMU came up. So the guest never ran, but the old request's process existed until then.

**Do running guests survive?** Bystanders did in all 318 restart runs that checked one. The guest
that the old request was sent to did not always. It was lost in 14 of the 54 killed reset runs, 20
of the 54 killed NMI runs and 3 of the 12 clean ones. Where the new daemon's log was checked, all
but one of these losses came with `Unexpected JSON reply`: QEMU had answered the old command, and
the new daemon then killed the guest. The same happened after a harmless status query. A lost guest
also hides whether a reset had acted. An earlier version of the probe made 24 of each 54 runs; all
three late resets and 12 of the 22 late NMIs came from it.

**Ordinary timing.** The daemon was also killed at varying moments inside normal calls. All 72
interrupted destroys and 87 of 88 interrupted creates had settled by the time the new daemon
answered; the last create was still being shut down by the new daemon. None left a QEMU process
that libvirt did not list. Interrupted creates left files behind, and five later creates failed
with `Setting different SELinux label on ... which is already in use`. Up to four of the 88 may be
such failures rather than interruptions.

The libvirt 12.0.0 source agrees: a stopping [thread pool][pool] frees waiting jobs without running
them, the [daemon][daemon] stops waiting after 30 s, and [reconnecting][process] kills a guest that
was still starting or whose monitor fails.

## What this means for recovery

- A new `virtqemud` service run (a changed systemd `InvocationID`) is not proof that the provider
  is idle, so the witness has nothing to record for that purpose. An empty control group does not
  help: QEMU runs outside it.
- "Running" from a new daemon is not proof that an old destroy has ended.
- After a restart interrupted a destroy, the guest was reported as shut off for reason "unknown",
  "crashed" or "daemon", never "destroyed".

## Repeat it

[`reproduce.py`](libvirt-daemon-restart-3988/reproduce.py) covers three cases: a destroy with no
worker thread, a destroy whose SIGTERM was sent, and a dump. It does not depend on the CPU
architecture. On this host it gave the same answers in 5 control, 15 killed and 5 clean runs of
each case. The other rows came from a longer x86-only probe that is not kept here.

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
