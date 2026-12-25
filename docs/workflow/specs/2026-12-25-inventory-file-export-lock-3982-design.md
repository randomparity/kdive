# Lock and audit the inventory file export

Issue: #3982. Governing decision:
[ADR 0902](../../adr/0902-claim-begin-settle-and-recover-job-work.md), which keeps this file
outside the `effects` table and asks this work to verify that a lock and an audit entry are enough.
They are: the export makes one atomic replacement, and nothing repeats it.

## Problem

`ops.export_systems_toml(persist=true)` with `KDIVE_INVENTORY_WRITEBACK=file` replaces the file
first and audits afterwards. If the server exits in between, no record exists. The write runs in a
thread that outlives a canceled request, and nothing stops two exports from overwriting each other.

## Behavior

The write thread does these steps in order:

1. Take an exclusive `flock`, without waiting, on `.<name>.lock` beside the inventory file.
2. Have the server commit an `attempted` audit entry.
3. Replace the file, as today.
4. Have the server record `applied` or `failed`.
5. Release the lock.

The thread owns the lock, so a canceled request releases nothing early, and its outcome is still
recorded. If the request is canceled before a thread starts, nothing happens.

| Case | Result |
| --- | --- |
| Another export holds the lock | `conflict`, naming the file and saying nothing was written |
| The lock file cannot be opened, or the filesystem cannot lock | `configuration_error`, nothing written |
| The `attempted` entry cannot be committed | `infrastructure_failure`, nothing written |
| The replacement fails | today's error; the entry is `failed` |
| The file was replaced but `applied` cannot be recorded | `infrastructure_failure` saying the file was replaced |

If `failed` cannot be recorded, the caller still gets the write error. The server logs an entry
that it could not record, because a canceled request has no caller left to tell. The size and
placeholder checks run before the lock, as today.

**Audit format.** `args_digest` hashes all arguments, so it cannot be compared with a file. The
`scope` text therefore holds the outcome and the plain SHA-256 of the UTF-8 content:
`all-inventory-writeback:<attempted|applied|failed>:sha256:<hex>`. An operator compares it with
`sha256sum`. The requester is in `principal`, as today. No schema change is needed. A request
refused before step 2 keeps today's single `all-inventory-writeback` entry, and as today a failure
to save that entry is raised in place of the refusal. If step 2 itself fails,
the server adds no second entry, because the database has just refused one.

**After a crash** the kernel drops the lock. A server that stops during an export can also lose the
outcome entry, so it reads the same way. An `attempted` entry with no later outcome means the
result is unknown. A matching digest means the file holds the intended content, although an earlier
export may have written the same bytes. Nothing retries. A new request is a new write.

**Why not a database lock.** It belongs to a pooled connection, which can close or return to the
pool while the thread still runs. It would also miss a server that uses another database but the
same file.

ConfigMap exports and exports without `persist` do not change.

## Failure model

- **Actors and deployments:** a platform operator through the server; one or more server processes
  on one host, or replicas that share a writable volume with working `flock`.
- **At stake:** the inventory file that the reconciler reads, and the record of who changed it.
- **Accepted:**
  - An editor or other program that ignores the lock can still change the file.
  - Some network mounts keep `flock` local to one node, and separate copies of the file have
    separate locks. The server cannot detect either, so the runbook states it.
  - The lock covers the write, not the inventory read before it. An export that read earlier can
    write later, and then holds the older inventory. Its digest identifies it.
  - A write that hangs keeps the lock, so later exports are refused until it ends or the server
    restarts. Releasing it earlier would allow the overlap this work removes.
  - If the host loses power, the file may return to its old content after an `applied` entry. The
    digest shows this.
  - The empty lock file stays. Deleting it would let two exports lock different files.
- **Covered elsewhere:** refusal of incomplete documents and the size limit (existing checks).

**Security.** The document is untrusted operator input. It reaches the audit trail only as a digest.
The lock path comes from server configuration, is opened without following a symbolic link, and is
created with mode 0600. The role check stays first.

## Validation

Each test must fail when the behavior it protects is removed.

- Two overlapping exports: the second is refused, writes nothing, and the first completes.
- A canceled request whose thread still runs: the lock stays held, then `applied` is recorded.
- The `attempted` entry is visible from another connection before the file changes.
- A process killed just before and just after the replacement: only `attempted` exists, its digest
  tells the two apart, and a new request succeeds.
- A failed replacement records `failed` and keeps its error, even if `failed` cannot be recorded.
- Failure to record `attempted` leaves the file unchanged; failure to record `applied` says so.
- An incomplete or oversized document is refused for the file target and gets no `attempted` entry.
- The existing ConfigMap, fake-target and no-`persist` tests pass unchanged.
