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
2. Have the event loop read the inventory, unless a `document` was supplied, check the text, and
   commit an `attempted` audit entry.
3. Replace the file, as today.
4. Have the event loop record `applied` or `failed`.
5. Release the lock.

The thread owns the lock, so a canceled request releases nothing early, and its outcome is still
recorded. If the request is canceled before a thread starts, nothing happens. Reading under the lock
keeps an export that was delayed from restoring older database rows. An export without `document`
still replaces a file that came from a supplied document, including fields that the export omits. A
supplied document is written as is.

Steps 2 and 4 use their own pooled connections, not the request's. The thread waits at most 60
seconds for each. If the wait in step 2 ends early, for example because the pool is exhausted or the
event loop is closing, nothing is written. An entry that commits later cannot cause a write, because
only the waiting thread writes.

| Case | Result |
| --- | --- |
| Another export holds the lock | `conflict`, naming the file and saying nothing was written |
| The lock file cannot be opened, or the filesystem cannot lock | `configuration_error`, nothing written |
| Step 2 cannot finish in time | `infrastructure_failure`, nothing written |
| The replacement fails | today's error; the entry is `failed` |
| The file was replaced but `applied` cannot be recorded | `ok` with `persisted: true` and `audit_outcome: not_recorded`, and no suggested next action |

The last case is not a failure, because clients may repeat a failed call. If `failed` cannot be
recorded, the caller still gets the write error. The server logs an entry that it could not record,
because a canceled request has no caller left to tell.

**Audit format.** `args_digest` hashes all arguments, so it cannot be compared with a file. The
`scope` text therefore holds the outcome and the plain SHA-256 of the UTF-8 content:
`all-inventory-writeback:<attempted|applied|failed>:sha256:<hex>`. An operator compares it with
`sha256sum`. The requester is in `principal`, as today. No schema change is needed. A request
refused before `attempted` keeps today's single `all-inventory-writeback` entry, and as today a
failure to save that entry is raised in place of the refusal. If step 2 cannot finish in time, the
server adds no second entry. No code reads this table by `scope`. Operators who filter on the exact
value must now use a prefix, which the runbook says.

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
  - A write that hangs keeps the lock, so later exports are refused until it ends or the server
    restarts. Releasing it earlier would allow the overlap this work removes.
  - If the host loses power, the file may return to its old content after an `applied` entry. The
    digest shows this.
  - Servers that run as different users cannot share the lock file (mode 0600). The second one is
    refused and writes nothing.
  - The empty lock file stays, and nothing reads the directory as a whole. Deleting it would let two exports lock different files.
- **Covered elsewhere:** refusal of incomplete documents and the size limit (existing checks).

**Security.** The document is untrusted operator input. It reaches the audit trail only as a digest.
The lock path comes from server configuration, is opened without following a symbolic link, and is
created with mode 0600. Child processes do not inherit it, and it is never written or truncated. The role check stays first.

## Validation

Each test must fail when the behavior it protects is removed.

- Two overlapping exports: the second is refused, writes nothing, and the first completes.
- A canceled request whose thread still runs: the lock stays held, then `applied` is recorded.
- The `attempted` entry is visible from another connection before the file changes.
- A process killed just before and just after the replacement: only `attempted` exists, its digest
  tells the two apart, and a new request succeeds.
- A failed replacement records `failed` and keeps its error, even if `failed` cannot be recorded.
- An export delayed before the lock writes the inventory that a later export already wrote.
- Failure to record `attempted`, a late commit of it, and a closed event loop leave the file unchanged.
- Failure to record `applied` returns `ok` and says so.
- An incomplete or oversized document is refused for the file target and gets no `attempted` entry.
- The existing ConfigMap, fake-target and no-`persist` tests pass unchanged.
