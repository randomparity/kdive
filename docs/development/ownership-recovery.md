# Replaying provider ownership failures

Issue #3925 covers representative parts of cases 4, 7 and 9 of the
[0.6.0 decision](../workflow/specs/2026-12-20-minimum-architecture-3920-design.md#verification-and-release).
Use these experiments before each #3921 production change. The earlier
[decision exhibit](ownership-interruption/README.md) remains a separately runnable record.

## Run the checks

Use the [developer setup](../operating/install.md#development-and-ci-toolchain)
and a disposable Docker daemon on Linux. These commands need Postgres and a
versioned S3 backend. The fixtures supply both through Docker. Use only disposable
test backend overrides. Keep short tracebacks to avoid printing function arguments.
A skipped case provides no evidence.

```sh
export KDIVE_REQUIRE_DOCKER=1
just test-verbose --tb=short tests/integration/ownership
```

A setup error, absent worker, missed live claim, unexpected failure or timeout
invalidates an observation. On macOS use the
[Linux container](cross-platform.md#macos-run-the-suite-in-a-linux-container)
with committed inputs, for example
`just test-linux HEAD tests/integration/ownership`.
For one failure select its function by path, for example

```sh
just test-verbose --tb=short tests/integration/ownership/test_converted_capture.py::test_an_undisturbed_capture
```

## Which test covers which case

This map leads from the nine cases of the
[0.6.0 decision](../workflow/specs/2026-12-20-minimum-architecture-3920-design.md#effect-and-test-inventory),
the rules of [ADR 0902](../adr/0902-claim-begin-settle-and-recover-job-work.md) and the failures of
#3925 to the tests. It names the main tests, not all of them. Paths start at `tests/`. A name without
a directory is in `tests/integration/ownership/`. `tests/guards/test_ownership_map.py` checks that each
named test exists and belongs to the ordinary tests of CI. It cannot check that a test proves what the
map says.

All of these tests use fakes or the fault-inject provider. They say nothing about a real host.

The [verification of this backend](../workflow/proofs/2026-12-29-ownership-gate-3946.md) (#3946)
broke each guarantee on purpose and records the result.

Not covered:

- Snapshots and restore, attached devices, traffic capture, `drgn-live` calls and the power action
  `resume` do not record their changes. 0.6.0 refuses them on ppc64le guests and remote-libvirt
  hosts, and traffic capture everywhere. On x86_64 local hosts the others stay available, not
  covered and not verified in 0.6.0. The refusals are tested in `tests/providers/core/` and beside
  each entry point; see
  [what 0.6.0 does not ship](../operating/platform-support.md#what-060-does-not-ship).
- Real providers: #3934, #3949 and #3950.

### Case 1: host and operator

| What is checked | Tests |
|---|---|
| The witness records the end of a service or worker, also one that was missed, and never the end of one that still runs | `processes/lifecycle/systemd/test_service_witness.py::test_a_start_makes_up_for_an_end_that_was_missed`, `processes/lifecycle/systemd/test_service_witness.py::test_a_run_stays_open_while_one_of_its_processes_is_left`, `processes/lifecycle/systemd/test_systemd_worker_lifecycle.py::test_same_boot_successor_invocation_retires_the_retained_incarnation` |
| A wrong unit or credential proves nothing | `processes/lifecycle/systemd/test_systemd_worker_lifecycle.py::test_foreign_unit_observation_is_refused_without_evidence`, `services/test_service_runs.py::test_only_the_credential_of_a_running_service_in_its_own_role_starts_a_change` |
| Two rows for one machine never open together; a machine that was replaced gets no new guest | `reconciler/test_host_ids.py::test_of_two_rows_for_one_machine_one_is_open_and_stays_open`, `test_new_guest_on_lost_host.py::test_the_job_fails_before_any_call`, `test_new_guest_on_lost_host.py::test_a_host_that_closes_between_the_calls_gets_no_new_guest` |
| A change to a host and a placement on it wait for each other, in both orders | `adversarial/test_scheduling_races.py::test_a_placement_decides_on_the_host_after_the_change_before_it`, `adversarial/test_scheduling_races.py::test_a_change_waits_for_the_placement_before_it` |
| Each operator action needs its own grant | `mcp/ops/test_resources_mutation.py::test_non_admin_register_denied`, `mcp/ops/test_resources_mutation.py::test_non_admin_deregister_and_renew_denied`, `mcp/ops/test_reconcile_systems.py::test_operator_is_denied_reconcile_systems`, `mcp/catalog/test_resources_tools.py::test_drain_passive_denied_for_admin_only_token`, `mcp/catalog/test_resources_tools.py::test_drain_force_release_operator_denied` |

### Case 2: admission and billing

| What is checked | Tests |
|---|---|
| Two contenders cannot spend a budget or a slot twice | `adversarial/test_admission_fault_inject_races.py::test_concurrent_request_no_budget_overspend`, `adversarial/test_admission_fault_inject_races.py::test_concurrent_request_no_capacity_double_book` |
| A repeated request, or a server killed around the commit, gives one grant and one debit | `services/test_admission_budget_quota.py::test_replayed_idempotency_key_returns_original_no_double_charge`, `integration/test_m1_allocation_accounting.py::test_c1_replayed_idempotency_key_no_second_grant_or_debit`, `test_server_killed.py::test_a_server_killed_while_it_grants_an_allocation` |
| A refused request leaves no row and no debit | `integration/test_m1_allocation_accounting.py::test_c1_over_budget_denied_no_durable_row`, `integration/test_m1_allocation_accounting.py::test_c2_alloc_quota_denied`, `integration/test_m1_allocation_accounting.py::test_c5_over_budget_renew_denied_window_unchanged` |
| Renewal, release and expiry meet | `adversarial/test_lease_expiry_renew_race.py::test_expire_one_skips_a_renewed_lease`, `adversarial/test_lease_expiry_renew_race.py::test_renew_durable_against_concurrent_sweep`, `reconciler/test_expiry_sweep.py::test_concurrent_release_vs_sweep_reconciles_once` |
| A canceled queued request is neither charged nor promoted | `reconciler/test_promotion_sweep.py::test_released_while_queued_is_not_promoted`, `test_metered_hosts.py::test_a_competitor_that_left_the_queue_is_neither_charged_nor_promoted` |
| Release, expiry, idle reclaim and forced release each settle the bill once, for the time used | `test_metered_cleanup.py::test_the_slot_outlives_the_bill_until_the_teardown_is_saved`, `integration/test_m1_allocation_accounting.py::test_c3_reconciliation_nets_to_actual_and_usage_matches`, `integration/test_m1_allocation_accounting.py::test_c3_release_from_granted_credits_full_reservation`, `integration/test_m1_allocation_accounting.py::test_c4_idle_lease_expiry_sweeps_and_credits` |
| Another project gets a slot only once it is free, also while the host changes or has two rows | `test_metered_hosts.py::test_a_slot_added_during_a_cleanup_is_the_only_one_granted`, `test_metered_hosts.py::test_a_slot_removed_during_a_cleanup_is_not_the_one_that_it_frees`, `test_metered_hosts.py::test_the_slot_stays_held_when_the_machine_moves_to_another_resource`, `services/test_slot_occupancy.py::test_two_rows_for_one_machine_share_its_slots_and_devices` |
| Links of an Investigation, notes on the outcome of a Run and shapes are saved and read back; another project or role is refused | `mcp/lifecycle/test_investigations_tools.py::test_link_then_unlink_round_trip`, `mcp/lifecycle/test_investigations_tools.py::test_link_unlink_set_cross_project_not_found_carries_raw_id`, `mcp/lifecycle/test_runs_tools.py::test_set_run_records_and_surfaces_outcome_note`, `mcp/lifecycle/test_runs_tools.py::test_set_run_requires_contributor`, `mcp/catalog/test_shapes_tools.py::test_set_upserts_existing_shape`, `mcp/catalog/test_shapes_tools.py::test_set_denied_for_auditor_but_audited` |
| A report on one project is audited if it gives download links | `mcp/tools/reports/test_generate.py::test_a_single_project_report_is_audited_only_for_its_links` |

### Case 3: build and access

| What is checked | Tests |
|---|---|
| A server lost around the commit, and a lost reply | `services/runs/test_complete_build_interrupted.py::test_a_server_lost_before_the_commit_leaves_the_upload_to_the_next_one`, `services/runs/test_complete_build_interrupted.py::test_a_server_lost_after_the_commit_leaves_only_the_chunks_to_the_reaper`, `services/runs/test_complete_build_interrupted.py::test_a_lost_reply_of_the_commit_is_answered_by_the_recorded_result` |
| A late object, a replaced window or a second server never changes the published build | `services/runs/test_complete_build_interrupted.py::test_a_late_object_never_replaces_the_checked_version`, `services/runs/test_complete_build_interrupted.py::test_a_chunked_finalize_refuses_a_window_replaced_before_its_locks`, `adversarial/test_complete_build_concurrency.py::test_replica_finalizes_race_to_one_ledger_row` |
| Cleanup spares an upload that is still being written, and a build that is used | `reconciler/test_upload_reaper_race_guard.py::test_a_write_lease_taken_mid_sweep_spares_its_owners_keys`, `adversarial/test_investigation_build_races.py::test_real_install_wins_and_queued_job_pins_generation`, `adversarial/test_investigation_build_races.py::test_reclaim_wins_and_real_install_rejects_reclaiming_reference` |
| A download link is given only once its protection is saved, and outlasts a removal | `artifacts/test_downloads.py::test_a_lost_transaction_gives_no_link`, `artifacts/test_downloads.py::test_a_removal_waits_for_a_valid_link_and_says_until_when` |

### Case 4: provision, reprovision and key changes

| What is checked | Tests |
|---|---|
| The four interruptions (worker killed, late completion, cancel, unknown result) | `test_converted.py::test_case_that_a_real_provider_requires`, `test_converted_reprovision.py::test_case_that_a_real_provider_requires`, `test_converted_ssh_keys.py::test_case_that_a_real_provider_requires` |
| A server killed around the commit, and a repeated request, give one System and one job | `test_server_killed.py::test_a_server_killed_while_it_accepts_a_provision`, `mcp/lifecycle/test_systems_tools.py::test_provision_keyed_retry_replays_one_system` |
| A provision or reprovision that was overtaken makes no further call | `test_converted.py::test_a_system_torn_down_before_its_provision_call_is_not_provisioned`, `test_converted.py::test_a_provision_that_a_teardown_overtook_makes_no_call`, `test_converted_reprovision.py::test_a_teardown_takes_the_system_between_the_calls`, `test_converted_reprovision.py::test_a_worker_that_lost_its_claim_between_the_calls_makes_no_second_call` |
| A guest with the right name but another owner is not adopted | `providers/contract/test_work_status_contract.py::test_a_name_taken_over_by_another_system_is_refused`, `providers/contract/test_work_status_contract.py::test_a_change_recorded_for_another_target_is_refused` |
| A late key change cannot reach the next guest | `test_converted_ssh_keys.py::test_a_late_call_cannot_reach_the_guest_that_replaced_the_old_one`, `test_converted_ssh_keys.py::test_no_key_is_added_to_a_guest_in_an_unknown_state` |

### Case 5: install and boot

| What is checked | Tests |
|---|---|
| The four interruptions | `test_converted_install.py::test_case_that_a_real_provider_requires`, `test_converted_boot.py::test_case_that_a_real_provider_requires` |
| A call that was cut off after any of its steps is repeated | `test_converted_install.py::test_an_install_cut_off_after_any_step_is_repeated`, `test_converted_boot.py::test_a_boot_cut_off_after_any_step_is_repeated` |
| The build is kept while an install may use it | `test_converted_install.py::test_a_retirement_waits_for_an_install_that_begins`, `test_converted_install.py::test_an_install_does_not_begin_after_its_build_was_retired` |
| A boot counts only for the kernel that its Run installed in this guest | `test_current_install.py::test_a_boot_is_refused_after_the_guest_changed`, `test_current_install.py::test_a_queued_boot_is_refused_after_the_guest_changed`, `test_converted_boot.py::test_a_boot_of_another_kernel_does_not_count` |
| A boot meets an install or a reprovision, in both orders | `test_current_install_races.py::test_a_boot_and_another_change_meet` |
| A late worker saves no console text of a boot | `test_boot_console.py::test_a_late_worker_saves_no_evidence_and_the_next_attempt_waits_for_it` |

### Case 6: control, console and debugger

| What is checked | Tests |
|---|---|
| The four interruptions of a power action, forced crash and SysRq command | `test_converted_power.py::test_case_that_a_real_provider_requires`, `test_converted_crash.py::test_case_that_a_real_provider_requires`, `test_converted_sysrq.py::test_case_that_a_real_provider_requires` |
| A reset, crash or command whose result is uncertain is not repeated | `test_converted_power.py::test_after_a_failed_call_only_on_and_off_are_repeated`, `test_converted_crash.py::test_a_failed_call_is_not_repeated`, `test_converted_sysrq.py::test_a_failed_call_is_not_repeated` |
| A crash counts only if it was seen, and in the guest that was asked | `test_converted_crash.py::test_a_returned_call_does_not_prove_a_crash`, `test_converted_crash.py::test_a_waiting_crash_cannot_reach_the_next_guest`, `reconciler/test_guest_crashes.py::test_an_answer_about_a_replaced_guest_is_not_used` |
| Console text belongs to one boot and one attempt | `jobs/handlers/test_console_rotate.py::test_a_late_attempt_changes_nothing`, `jobs/handlers/test_console_rotate.py::test_a_boot_that_begins_during_a_rotation_does_not_get_the_older_text` |
| A debugger call of a killed server holds the System until both proofs exist | `test_converted_debugger.py::test_a_killed_servers_call_holds_the_system_until_it_has_ended`, `test_converted_debugger.py::test_a_stalled_gdb_holds_the_system_until_the_provider_is_done`, `test_service_changes.py::test_a_killed_services_change_waits_for_both_proofs` |
| After a lost gdb or an unknown result, only an action that ends the process of the guest is allowed | `test_converted_debugger.py::test_after_an_unknown_result_only_ending_the_process_helps`, `test_converted_debugger.py::test_after_an_unknown_result_the_guest_can_be_booted_again`, `services/runs/test_guest_kernel.py::test_a_gdb_that_was_lost_with_its_server_leaves_the_guest_unknown` |
| A debugger call belongs to one session, guest and server start | `services/debug/test_changes.py::test_a_refused_call_is_neither_made_nor_saved`, `services/debug/test_changes.py::test_a_session_ends_with_the_guest_that_it_was_started_for`, `mcp/debug/test_recorded_calls.py::test_only_a_new_gdb_session_belongs_to_the_start_of_the_server` |
| The end of a session lets gdb leave as the System needs it, also at a server stop; a held System keeps its gdb | `services/debug/test_changes.py::test_gdb_leaves_the_guest_as_its_system_needs_it`, `services/debug/test_changes.py::test_gdb_does_not_leave_the_guest_of_a_held_system`, `mcp/debug/test_recorded_calls.py::test_the_end_of_a_session_is_recorded_once`, `mcp/debug/test_debug_ops.py::test_end_session_leaves_a_held_systems_guest_alone`, `processes/test_server_stop.py::test_at_the_stop_signal_gdb_leaves_every_guest` |
| The audit entry of a debugger call is saved together with its end, once, also after a loss of all database sessions | `test_lost_sessions_and_witness.py::test_losing_every_database_session_during_the_call`, `services/debug/test_changes.py::test_a_change_stays_open_as_long_as_its_audit_entry_is_not_saved`, `services/debug/test_changes.py::test_a_lost_reply_to_the_end_does_not_repeat_the_audit_entry` |
| The reconciler ends only sessions whose server or guest is gone | `reconciler/test_debug_session_repair.py::test_a_gdb_session_ends_with_its_server_or_its_guest_and_not_by_its_age` |

### Case 7: kdump and analysis

| What is checked | Tests |
|---|---|
| The four interruptions, before the first object, between the two and after both | `test_converted_capture.py::test_case_that_a_real_provider_requires` |
| Only the attempt that wrote a pair publishes it, completely or not at all | `test_converted_capture.py::test_a_core_is_published_completely_or_not_at_all`, `test_converted_capture.py::test_a_claim_lost_before_the_publication_bars_it`, `test_converted_capture.py::test_a_core_that_was_published_meanwhile_is_not_replaced` |
| A new request returns the published core, or captures again only after the earlier call has ended | `test_capture_again.py::test_a_published_core_is_returned_although_the_worker_did_not_learn_of_it`, `test_capture_again.py::test_a_canceled_capture_is_made_again_after_its_call_has_ended`, `test_capture_again.py::test_a_system_that_is_no_longer_crashed_is_not_captured_again` |
| A refused request captures nothing | `test_kdump.py::test_admission_refusals_are_not_execution` |
| Leftovers go only once their call has ended, and a published pair stays | `reconciler/test_vmcore_leftovers.py::test_a_capture_whose_call_may_still_run_is_not_a_leftover`, `reconciler/test_vmcore_leftovers.py::test_a_published_pair_outlives_its_system`, `integration/test_vmcore_retention_write_fence.py::test_uploads_still_running_after_a_lost_capture_leave_no_core`, `reconciler/test_vmcore_retention.py::test_pair_guards_defer_retirement` |
| Analysis is refused to another project and while the System is held | `mcp/debug/test_introspect_tools.py::test_from_vmcore_cross_project_is_not_found`, `mcp/debug/test_introspect_tools.py::test_a_held_system_refuses_live_introspection` |

### Case 8: cancellation and recovery

| What is checked | Tests |
|---|---|
| A cancel stops new changes and not the running one | `test_converted.py::test_a_canceled_handler_does_not_end_the_call`, `test_converted_reprovision.py::test_a_repeated_request_canceled_before_its_first_call_leaves_the_guest`, `test_converted_capture.py::test_a_cancel_before_the_publication_bars_it`, `test_converted_capture.py::test_a_cancel_during_the_publication_comes_too_late` |
| An earlier holder of a job can only record that its own call returned | `test_recycled_claim.py::test_recycled_job_refuses_its_earlier_holder`, `services/test_effects.py::test_a_worker_whose_lease_expired_may_only_record_its_own_return`, `services/test_effects.py::test_a_later_claim_shuts_out_the_earlier_one` |
| The last attempt was used | `test_converted.py::test_a_change_recovered_after_the_last_attempt`, `test_converted.py::test_an_unknown_teardown_after_the_last_attempt_waits_for_an_admin`, `adversarial/test_reconciler_atomicity.py::test_zombie_with_run_fails_both_job_and_run` |
| A forced action needs its role and does not skip a hold | `test_converted.py::test_a_forced_teardown_does_not_skip_a_hold`, `mcp/ops/test_breakglass.py::test_force_teardown_operator_denied`, `mcp/ops/test_breakglass.py::test_force_teardown_cross_project_success` |

### Case 9: teardown and reuse

| What is checked | Tests |
|---|---|
| The four interruptions of a teardown | `test_converted.py::test_case_that_a_real_provider_requires` |
| A teardown after each recorded change of cases 4 to 7. Case 3 changes no guest | `test_teardown_after_changes.py::test_a_teardown_waits_for_both_proofs_of_the_change_before_it`, `test_teardown_after_changes.py::test_a_teardown_removes_a_guest_in_an_unknown_state`, `test_converted_reprovision.py::test_case_that_a_real_provider_requires`, `test_converted_reprovision.py::test_a_teardown_takes_the_system_between_the_calls` |
| The slot is free only once the teardown is saved | `test_slot_return.py::test_the_slot_outlives_the_lease_until_the_teardown_is_saved`, `test_metered_cleanup.py::test_the_slot_outlives_the_bill_until_the_teardown_is_saved`, `test_metered_cleanup.py::test_a_reboot_during_a_witness_outage_keeps_the_billed_slot`, `test_metered_cleanup.py::test_an_unknown_teardown_keeps_the_billed_slot_until_it_is_repeated` |
| A failed or canceled provision is cleaned up before its slot is reused | `test_metered_provision.py::test_a_provision_that_ends_badly_is_free_and_holds_the_slot_until_its_cleanup`, `reconciler/test_ended_job_settlement.py::test_an_ended_provision_fails_the_system_and_queues_its_removal` |
| Only a leaked domain that is certainly KDIVE's own is removed, and once | `test_leaked_domains.py::test_an_exact_match_is_removed_once_and_then_the_host_opens`, `test_leaked_domains.py::test_the_domain_of_a_running_change_is_not_leaked`, `reconciler/test_leaked_domains.py::test_anything_else_is_reported_once_and_left_alone` |
| Unfinished console rows survive the teardown | `jobs/handlers/test_console_rotate_teardown.py::test_teardown_retains_only_incomplete_console_and_sysrq_rows` |

### The rules of ADR 0902

| What is checked | Tests |
|---|---|
| Each claim has a number, and only the current claim may act | `services/test_effects.py::test_a_worker_that_lost_its_job_cannot_start_a_change`, `test_recycled_claim.py::test_recycled_job_refuses_its_earlier_holder` |
| A change is saved before it is made; without a confirmed save there is no call | `test_converted.py::test_an_unconfirmed_begin_makes_no_call_and_leaves_no_hold`, `services/debug/test_changes.py::test_a_lost_reply_to_the_save_makes_no_call_and_leaves_no_hold` |
| The end of a change is saved together with its settlement | `services/test_effects.py::test_a_change_holds_its_system_until_it_is_finished_with_its_settlement`, `services/test_effects.py::test_a_failed_settlement_leaves_the_change_unfinished` |
| An unfinished change holds its System against every other one | `mcp/test_held_system_responses.py::test_a_hold_refuses_every_operation_that_changes_the_system`, `services/test_effects.py::test_every_job_kind_that_changes_a_system_waits`, `reconciler/test_held_system_repairs.py::test_a_repair_waits_until_the_hold_is_released` |
| The hold names the operation, the missing proof and the next step | `mcp/test_held_system_responses.py::test_a_refusal_the_waiting_job_and_the_system_all_show_the_recovery` |
| Both proofs are needed, in either order | `test_teardown_after_changes.py::test_a_teardown_waits_for_both_proofs_of_the_change_before_it`, `reconciler/test_effect_recovery.py::test_finished_work_does_not_release_a_hold_whose_worker_may_still_act` |
| A reboot proves only that a provider on that host is idle; it does not end the caller | `test_lost_sessions_and_witness.py::test_a_reboot_during_a_witness_outage_keeps_the_hold`, `reconciler/test_effect_recovery.py::test_a_reboot_proves_only_a_provider_on_the_workers_host_idle` |
| A missing or wrong target keeps the hold | `reconciler/test_effect_recovery.py::test_a_target_that_cannot_be_reached_stays_held`, `reconciler/test_effect_recovery.py::test_a_missing_domain_proves_nothing_when_another_daemon_was_asked` |
| Completed: the found result is adopted without another call | `reconciler/test_effect_recovery.py::test_a_finished_change_is_closed_with_what_the_provider_found`, `test_converted.py::test_case_that_a_real_provider_requires[teardown-worker_killed]` |
| Nothing or partly done: a repeat within the limits of the job, if the call is safe to repeat | `test_converted.py::test_a_call_that_ended_without_effect_after_its_worker_died`, `test_converted.py::test_a_failure_after_the_lease_expired_repeats_only_a_teardown` |
| Unknown: never repeated by itself | `reconciler/test_ended_job_settlement.py::test_an_unknown_change_is_not_repeated_by_a_later_claim`, `test_service_changes.py::test_an_unknown_result_ends_the_hold_and_repeats_nothing` |
| A loss of all database sessions, or a reply that cannot be saved, loses no change | `test_lost_sessions_and_witness.py::test_losing_every_database_session_during_the_call`, `test_converted.py::test_losing_every_database_session_during_the_call`, `test_converted.py::test_a_reply_is_saved_after_the_database_was_read_only` |
| Accepted work that ends after the death of its worker is still seen | `test_delayed.py::test_effect_finishes_after_observed_worker_death`, `providers/contract/test_work_status_contract.py::test_work_that_outlives_its_worker_runs_until_it_finishes` |
| A real provider may run an operation only after its four cases passed here | `test_converted.py::test_every_operation_claims_every_case`, `jobs/handlers/test_change_guard.py::test_a_real_provider_waits_for_every_case_on_the_fake` |

### The 20 failures of #3925

| What is checked | Tests |
|---|---|
| Six silent faults: both transport opens, power, SysRq, forced crash and capture | `test_faults.py::test_pre_effect_failure[gdbstub]`, `test_faults.py::test_pre_effect_failure[drgn-live]`, `test_faults.py::test_pre_effect_failure[power]`, `test_faults.py::test_pre_effect_failure[diagnostic_sysrq]`, `test_faults.py::test_pre_effect_failure[force_crash]`, `test_faults.py::test_pre_effect_failure[capture]` |
| Three unsafe replays of a create: a late return before or after it, and a death after it. No operation is repeated while its change is open; in cases of the last two tests the effect is in place before the recovery runs; they use a teardown | `test_converted.py::test_case_that_a_real_provider_requires[provision-late_completion]`, `test_converted.py::test_case_that_a_real_provider_requires[provision-worker_killed]`, `reconciler/test_effect_recovery.py::test_finished_work_does_not_release_a_hold_whose_worker_may_still_act`, `reconciler/test_effect_recovery.py::test_a_finished_change_is_closed_with_what_the_provider_found` |
| One unsafe replay of a capture after both writes | `test_converted_capture.py::test_case_that_a_real_provider_requires[late_completion-2]` |
| Three unsafe replays of a destroy: a late return before or after it, and a death after it | `test_converted.py::test_case_that_a_real_provider_requires[teardown-late_completion]`, `test_converted.py::test_case_that_a_real_provider_requires[teardown-worker_killed]`, `reconciler/test_effect_recovery.py::test_finished_work_does_not_release_a_hold_whose_worker_may_still_act`, `reconciler/test_effect_recovery.py::test_a_finished_change_is_closed_with_what_the_provider_found` |
| Four unresolved cleanups: the slot was free before or after the destroy, with the worker dead or late | `test_metered_cleanup.py::test_a_worker_lost_during_the_destroy_keeps_the_billed_slot`, `test_metered_cleanup.py::test_a_destroy_that_returns_late_does_not_free_the_billed_slot` |
| Two unresolved cleanups: the cleanup duty ended too early, with the worker dead or late | `test_converted.py::test_case_that_a_real_provider_requires[teardown-worker_killed]`, `test_converted.py::test_case_that_a_real_provider_requires[teardown-late_completion]` |
| One stale cleanup: an earlier worker went on after its replacement | `test_converted.py::test_case_that_a_real_provider_requires[teardown-late_completion]`, `test_recycled_claim.py::test_recycled_job_refuses_its_earlier_holder` |

## What the controller observes

A fresh database snapshot and versioned bucket isolate each case. The controller
owns the domain map and ordered history through a separate manager process.
The workers start in separate processes with distinct identities, database pools,
store clients and bindings to the fault Resource. The first attempt waits at a
named effect or acknowledgement. The next renewal stops. The controller observes
the same running job, worker, attempt and deadline first live and then expired
on the Postgres clock. It verifies process death or keeps the first worker blocked
through replacement, then releases it and checks settlement again.

The ordinary cases require a single authorized creation or destruction, or a
published capture from the current worker. They compare stored versions with the
journal, artifact rows, content and result reference. Retention retires abandoned
writes and preserves the published pair. The authority control checks a release
refusal, retained owner, admin teardown action and same-slot denial. A separate
teardown control checks admission after cleanup. This is a seeded one-slot fixture
with a funded second project. It supplies no native or billing qualification.

## Recorded changes: provision, reprovision, teardown and install

Provision, reprovision, teardown and kernel install record each provider call before they make it
([ADR-0902](../adr/0902-claim-begin-settle-and-recover-job-work.md)). `test_converted.py` runs them
on the fake with real workers, database roles and reconciler passes. In a call that the test ends
when it chooses, the worker is killed, loses its lease, is canceled, loses its database sessions, or
leaves no usable result. A real provider refuses an operation unless `PROVED_ON_FAKE` in
`jobs/handlers/change_guard.py` lists all four required cases for it, and each listed case runs in
one of these modules. To convert another operation, add its cases there first.

A reprovision makes two calls, a teardown and then a provision. `test_converted_reprovision.py` runs
each case during each call, and also ends the job between the calls.

`test_converted_install.py` runs the cases for an install. It also cuts the call after each of the
fake's steps, repeats it, and checks that exactly the requested kernel is staged and installed, and
that the build is kept for as long as the hold.

`test_converted_capture.py` runs the cases for a vmcore capture, and cuts the call before its first
object, between the two, and after both. It checks that only the attempt that wrote a pair publishes it.

Two modules run their tests over the recorded operations that keep the guest.
`test_teardown_after_changes.py` requests a teardown during an interrupted change. It checks that
nothing destroys the guest before both proofs, whichever comes first; an SSH key change needs only
the end of its worker. It also requests a teardown or a reprovision after a change with an unknown
result, which an SSH key change never has. The guest is destroyed once, and the artifact of its Run
remains. `test_current_install.py` has the reprovision after an install and a boot, and a System that
crashed for a capture cannot be reprovisioned.

`test_lost_sessions_and_witness.py` ends every database session during the call, and restarts the
host while the witness is out. It also covers both calls of a reprovision. After a loss of the
sessions, each recorded change of the debugger still has exactly one audit entry with its caller. If a
server is lost while its gdb is attached, the state of the guest is unknown, so an install that waited
for the debugger is refused.

## Metered capacity

`test_slot_return.py` checks the slot of a seeded Allocation. `test_metered_cleanup.py`,
`test_metered_provision.py` and `test_metered_hosts.py` check one that came through normal admission
and is billed (#3944). The lease ends with one final charge, and the project's quota with it. The slot
does not while a guest may be left: another project asks before the destroy and after it, and gets
nothing until the save is committed. Unless the worker is lost or late, it also asks while the end is
being saved. If no provider call was ever made for the System, there is nothing to wait for, and the
slot is free without a teardown.

`test_metered_hosts.py` changes something else during the cleanup: a queued request is canceled, the
host's cap changes, or the machine moves or is replaced. A slot that a higher cap adds is granted
during the cleanup.

`metered.py` computes the expected charge from the saved interval and the saved rate, without the
product's pricing code. A stop that the product never reaches fails the test after 30 seconds.

`test_metered_cleanup.py` also has a teardown with an unknown result, and a host that restarts while the
witness is out. The slot stays held in both.

`test_server_killed.py` stops a server while `allocations.request` or `systems.provision` writes, or
while it commits, and kills it there. The same request to another server then gives one Allocation with
one debit, or one System with one job.

## Observations for #3921

The table below records historical failures at the named revision. All are fixed, so `reproduce.py`
is gone. The missing-fault family moved to `test_faults.py`, the create, destroy, duty and
stale-cleanup cases to `test_converted.py`, the slot released during a teardown to
`test_slot_return.py`, and the capture cases to `test_converted_capture.py`.

On production revision `fd8173b37` with Linux arm64, Python 3.14 and Docker,
the explicit selection exposed the following gaps. In the parameterized replay
cases `True` means the controller killed the first worker and verified exit.
`False` means the predecessor returned late.

| Former selection in reproduce.py | Observation | Required check with the repair |
|---|---|---|
| `test_missing_fault` | Both transport opens, power, diagnostic SysRq, forced crash and core capture returned normally at 100%. | Verify the matching seeded category and zero effects for each method. |
| `test_unsafe_replay` before or after create | A late return on either side of creation or death after creation produced two creates under one name. | Count calls, prove quiescence and adopt a verified domain or stop. |
| `test_unsafe_replay` after write | Attempt two published its pair while the predecessor was still held after both writes. The stale attempt stayed private. | Block conflicting publication until writer authority and source identity are resolved. |
| `test_unsafe_replay` before or after destroy | A late return on either side of destruction or death after destruction produced two destroy calls. | Resume only a remaining owned step. |
| `test_stale_cleanup` | The predecessor entered teardown with a live claim. It resumed inside `forget` after replacement and attempted to remove an already absent domain. | Check the acting attempt against its live owner and duty at the effect. |
| `test_unresolved_cleanup` early and late | Release let a second project acquire the same Resource on both sides of destruction, including after replacement while the predecessor waited. | Retain occupancy while a prior actor can still act. |
| `test_unresolved_cleanup` duty | The successor discharged the protected mutation obligation before the predecessor returned. | Require quiescence before discharge and preserve the unrelated Run artifact. |

If the new behavior stops, verify the retained
owner, reason, safe action and withheld effect at the stop before proceeding.
Keep unresolved slots drained. Adapt the success-specific observations when the
approved recovery path changes. The tests witness process death externally.
They cannot establish deployment-specific termination or provider quiescence on a
real host. The historical synthetic `host_dump` path gave retrieval/publication evidence
only. `test_kdump.py` now checks admitted fake kdump with faults on/off and counts
admission refusals separately (#3938). #3932 owns the remaining backend recovery
regressions; #3922 owns native proof.

## Accepted work after actual worker death

`test_execution.py` and `test_delayed.py` extend the fixture with one controller-owned
spawned executor per case. Its inventory and ordered history survive the submitting worker.
Actual assembled-fake calls submit the job invocation, attempt, worker, System, operation,
target generation and capture execution identity. Acceptance, physical effects, individual
object versions, completion and reply receipt are distinct observations. The generation
is fixture data; it adds no production database or provider interface.

The controller observes the live claim after renewal stops, kills and joins the worker,
verifies SIGKILL and non-liveness, then observes the unchanged expired deadline on the
database clock. Before releasing effects it checks actual inventory or exact stored
versions. A raw-only capture has one raw object and no redacted object. A held destroy
retains its original target and generation until one matching removal is released.

A second capture no longer begins while the first can still write, so the cases for that are gone.
A completed effect can remain observable with no reply to the dead worker. Driver
adoption checks exact completion and physical evidence without replay. A separate hold
retains the original owner, names missing completion evidence, offers `inspect-executor`,
and withholds replay, publication and cleanup. These driver assertions provide no production
recovery or deployment-witness qualification; #3931/#3932 retain that work.

On macOS, a focused committed run is:

```sh
just test-linux HEAD tests/integration/ownership/test_execution.py \
  tests/integration/ownership/test_delayed.py
```

Stage/acceptance waits use a 35-second monotonic wall-clock limit per observation. A missed
observation fails the experiment; inspect the named operation and rerun after correcting the
fixture. A worker waits at most 90 seconds on its monotonic clock per reply; expiry fails
the experiment and requires inspection and correction before rerunning. Cleanup stops and reaps
owned workers and executor before manager shutdown and versioned bucket deletion. Failed
cleanup fails the test. No shared container or host cleanup is performed.
