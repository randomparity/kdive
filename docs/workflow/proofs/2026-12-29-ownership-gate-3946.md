# Does the ownership backend keep its guarantees? (#3946)

**Yes, together with PR #4099.** Each guarantee that was broken on purpose made a test fail, after
tests were added for the checks that no test protected, with one exception in traffic capture, an
action that records nothing in the ownership record. One discrepancy with [ADR
0902](../../adr/0902-claim-begin-settle-and-recover-job-work.md) was found:
[#4096](https://github.com/randomparity/kdive/issues/4096), a debugger runtime that could make a call
without recording it. PR #4099 fixes it. No discrepancy is open. #3934 stays blocked until PR #4099
and the tests of this record are on `main`.

## Revision

`main` at `7476a63e1` with PR #4099 at `c96a02958`, plus the tests of the pull request that adds this
record, which changes no production code. The first faults ran on `7979b3379`; those for files that
a later merge changed ran again on `55e62206c`. The debugger faults ran again with PR #4099 at
`c04f6a549`, from which `c96a02958` differs only in a test helper. The merge of #4098 changed only
docstrings in two faulted files; it moved the on-demand pass into the reconciler, and no fault ran on
that pass.

## Method

Each fault removed or weakened one check in production code or in a migration, in a separate
worktree. The tests then ran against real Postgres and SeaweedFS until the first failure, and the
file was restored. A fault counts as caught if a test failed because of the missing check; the
failure message was read. Where no test failed, the check was sorted:

- **redundant**: another check or database rule refuses the same case, shown by removing both;
- **unprotected**: a test was added, which fails under the fault and passes without it.

234 faults ran; the pull request of this record lists them. The ownership suite alone
passed (721 tests) on `7979b3379` before the first fault. The cases for host IDs and lost database
replies were added after the first round.

A fault that a test caught is known to have changed the running code. For each redundant check, a
probe in the place of the check wrote to a file while the tests ran, or the tests failed once the
other check was removed too.

With PR #4099 merged in, 28 debugger faults ran: 20 again and eight on its new code. All were caught
except the debugger's own hold check, which is redundant as before.

## Guarantees

| Guarantee | What was broken | Result |
|---|---|---|
| No change without ownership | claim number, lease, worker and state in the claim functions; which job, kind and target may begin; write grants; service runs; role gates of forced actions | caught |
| An ended or superseded actor acts no more | the claim of a return, a requeue and a settlement; ended workers and services; guest, session and project of a debugger call; console and SysRq claims; a claim lost before a publication | caught |
| A held System takes no other change | the claim query for each job kind; the check of each handler, repair and reaper | caught |
| No effect happens twice | repeats after completed, partial and unknown results, for provision, reprovision, SSH keys, power, crash and SysRq; a second end of a change | caught |
| A hold ends only with its proofs | worker ended, same daemon, boot, running call, wrong target, unknown result, reboot taken for the end of the caller; the witness's checks of its caller | caught |
| Capacity is not released early | slot occupancy, leaked domains, rows of one machine, settlement of ended jobs, billing | caught |
| Clean-up removes only what it may | leaked domains, upload and artifact reapers, vmcore leftovers, dump files, builds that an install reads | caught |
| Only the owner publishes | vmcore keys, version, digest and execution; download links; a replaced upload window | caught |
| A lost database reply loses nothing | the save of a change and of its end, with the commit done | caught |
| A replaced or unread host gets no new guest (ADR 0903) | the refusal of a new guest, accepting an ID, the listing that a pass may use | caught |
| Each debugger change is audited with its caller (#4088) | the saved caller and session, the entry of the reconciler, its result, the project check | caught |
| No debugger change is made without a record (#4096) | the refusal before gdb, the recording of a call and of an attach, the end of a session, the wiring of the recorder | caught |

The tests of the host rules use several resource rows and host IDs on one machine.

## Checks that no test protected

| Violation that passed before | Test added |
|---|---|
| Another worker begins a change for a job | `tests/services/test_effects.py::test_a_worker_that_lost_its_job_cannot_start_a_change` |
| A terminated worker begins a change | same test |
| A superseded claim returns a held job to the queue | `tests/services/test_effects.py::test_only_the_claim_that_holds_a_job_gives_it_back_to_the_queue` |
| The server kills gdb on a held System that is being reprovisioned | `tests/services/debug/test_changes.py::test_gdb_does_not_leave_the_guest_of_a_held_system` |
| An older completed teardown marks a rebuilt System torn down | `tests/reconciler/test_held_system_repairs.py::test_only_the_last_change_says_that_a_system_is_torn_down` |
| A change saved after a repair chose its System is ignored | `tests/reconciler/test_held_system_repairs.py::test_a_repair_looks_again_under_the_system_lock` |
| The orphan sweep deletes the objects of a recorded capture | `tests/reconciler/test_upload_orphan_sweep.py::test_the_objects_of_a_recorded_capture_are_not_orphans` |
| A core of another version or capture is published | `tests/integration/ownership/test_converted_capture.py::test_a_core_that_is_not_the_one_of_this_capture_is_not_published` |
| The witness serves a caller that exited while it was checked | `tests/processes/lifecycle/systemd/test_service_witness.py::test_a_caller_that_exits_while_it_is_checked_gets_nothing` |
| A handler calls the provider for a System that was held after its first check | `tests/integration/ownership/test_late_hold.py::test_a_hold_saved_after_the_first_check_stops_the_call` |
| A call on an attached gdb starts although the server began to shut down | `tests/mcp/debug/test_shutdown_check_thread.py::test_a_shutdown_that_begins_while_a_call_waits_for_a_thread_refuses_it` |
| A settlement keeps its state change although a later write failed | `tests/reconciler/test_held_system_repairs.py::test_a_settlement_that_fails_saves_none_of_its_changes` |

The issue of this record also asked for two cases that no test made: an ended job that is queued
again while a repair waits, now a case of `test_a_repair_looks_again_under_the_system_lock`, and a
return saved again after a lost reply
(`tests/services/test_effects.py::test_a_lost_reply_to_the_end_does_not_change_what_was_saved`).

## Redundant checks

- The handlers of capture, power, SysRq, forced crash and install check the hold again under the
  System lock. `services.effects.begin` checks it in the same transaction, and the unique index
  `effects_one_hold_per_system` refuses a second unfinished row. With a hold saved after the entry
  check of the handler, the provider was called only when all three were removed. No test saved a
  hold at that point before this work. Boot has such a check too; a race test catches its removal,
  so it is not in this list.
- The debugger's own hold check before a call, `begin_for_service` and the same index: with both
  checks removed, the index refused the call.
- The key check of the vmcore handler and the one in `publish_vmcore`: an object under another key
  was published only when both were removed.

## Pull requests and their tests

The merged pull requests of #3938 to #3945, #3989, #3943, #4082, #4074, #4088 and #4090 were
compared with their diffs for skips, xfails, test-only production branches, hidden defaults,
weakened assertions and removed tests without a successor.

- The optional recorder of the debugger runtime was #4096. The test changes of PR #4099 agree with
  its table; two assertions that its diff removes moved earlier in the same test.
- An SSH key job from before an upgrade may carry no guest. ADR 0902 states this.
- #4023 and #4072 have no table of changed tests. Neither do #4092 and #4093, which removed
  assertions; their successors assert the new behavior.
- #4057 removed `test_concurrent_same_run_capture_writes_one_core` without a row. Under ADR 0902
  the hold allows one unfinished capture of a System.
- #4088 changed `test_losing_every_database_session_during_the_call`. It now asks for one entry
  with its caller for each debugger change, which is stricter than before.

The deliberate faults of #3945 removed whole proofs. None of the unprotected checks above was
among them.

## What this does not prove

- Real providers (#3934, #3949, #3950). All provider work ran on the fault-injecting provider, or on
  unit fakes of local libvirt.
- ppc64le.
- A host restart. A new boot is a new boot ID in the database.
- The actions that record no change: snapshots, attached devices, traffic capture, `drgn-live` calls
  and `resume`.
- An ended worker in traffic capture. `capture_authenticated_worker` refuses a worker that is not
  active. With that check removed, no test that ran against it failed (the capture suites were not
  among them). This work neither added a test nor looked for a second check. The 0.6.0 design (#3920)
  removes traffic capture, and #3951 carries that out; until then the check has no test.
- A lost database reply at the network level. The tests raise after the commit, or end the database
  sessions.
- Faults that were not built: splitting the transaction in which the reconciler closes a change, and
  moving each handler's audit entry out of its settlement one by one.
- Conditions that no fault touched. The faults were chosen from the guarantees and the checks in the
  code, and are not a full mutation run.
