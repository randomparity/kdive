"""Migration 0091 persists fair scan positions for rowless System objects (ADR-0524, #1751)."""

from __future__ import annotations

import re

import psycopg
import pytest

from kdive.db import migrate


def test_latest_migrations_are_discovered_in_order() -> None:
    migrations = migrate.discover_migrations()

    assert [(item.version, item.filename) for item in migrations[-126:]] == [
        ("0103", "0103_worker_incarnations.sql"),
        ("0104", "0104_worker_fence_roles.sql"),
        ("0105", "0105_worker_fence_functions.sql"),
        ("0106", "0106_worker_fence_protocol_claim.sql"),
        ("0107", "0107_process_role_data_access.sql"),
        ("0108", "0108_worker_fence_runtime_paths.sql"),
        ("0109", "0109_kubernetes_credential_envelopes.sql"),
        ("0110", "0110_idempotent_worker_termination.sql"),
        ("0111", "0111_restrict_pinned_job_deletion.sql"),
        ("0112", "0112_capture_operation_supervision.sql"),
        ("0113", "0113_capture_publication_fence.sql"),
        ("0114", "0114_host_dump_volume_leases.sql"),
        ("0115", "0115_capture_reap_state.sql"),
        ("0116", "0116_capture_claimable_queue_depth.sql"),
        ("0117", "0117_worker_bootstrap_key_insert.sql"),
        ("0118", "0118_worker_audit_log_insert.sql"),
        ("0119", "0119_drop_obsolete_build_gc_cursors.sql"),
        ("0120", "0120_system_root_provenance.sql"),
        ("0121", "0121_external_boot_activations.sql"),
        ("0122", "0122_external_boot_authority.sql"),
        ("0123", "0123_external_boot_authority_journal.sql"),
        ("0124", "0124_external_boot_activation_binding.sql"),
        ("0125", "0125_external_boot_authority_head_inventory.sql"),
        ("0126", "0126_remote_module_attempt_obligations.sql"),
        ("0127", "0127_reopen_external_boot_claim_lane.sql"),
        ("0128", "0128_external_boot_reentry_failures.sql"),
        ("0130", "0130_external_boot_cmdline_failure_diagnostics.sql"),
        ("0131", "0131_remote_module_volume_reap_job_kind.sql"),
        ("0132", "0132_external_boot_terminal_mutation_discharge.sql"),
        ("0133", "0133_remote_module_recovery_geometry.sql"),
        ("0134", "0134_remote_module_worker_evidence.sql"),
        ("0135", "0135_external_boot_authority_preparation.sql"),
        ("0136", "0136_external_boot_conflict_observation.sql"),
        ("0137", "0137_jobs_payload_run_id_index.sql"),
        ("0138", "0138_external_boot_recovery_quarantine.sql"),
        ("0140", "0140_external_boot_release_dispatch.sql"),
        ("0142", "0142_external_boot_reservation_worker_debit.sql"),
        ("0143", "0143_external_boot_release_phases.sql"),
        ("0144", "0144_external_boot_recovery_orphan_authority.sql"),
        ("0145", "0145_remote_module_cleanup_evidence.sql"),
        ("0146", "0146_external_boot_remote_module_attempt.sql"),
        ("0147", "0147_external_boot_system_teardown.sql"),
        ("0148", "0148_acknowledged_authority_retry.sql"),
        ("0149", "0149_authority_owned_system_provisioning.sql"),
        ("0150", "0150_exhausted_acknowledged_authority_claim.sql"),
        ("0151", "0151_fix_exhausted_acknowledged_retry_attempt_id.sql"),
        ("0152", "0152_worker_system_mutation_discharge.sql"),
        ("0153", "0153_system_tearing_down_state.sql"),
        ("0154", "0154_worker_image_catalog_insert.sql"),
        ("0155", "0155_recoverable_worker_incarnation_read.sql"),
        ("0156", "0156_reconciler_audit_log_insert.sql"),
        ("0157", "0157_external_boot_local_timing_journal.sql"),
        ("0158", "0158_audit_log_insert_columns.sql"),
        ("0159", "0159_runs_system_id_index.sql"),
        ("0160", "0160_external_boot_teardown_failure_commit.sql"),
        ("0161", "0161_external_boot_teardown_takeover.sql"),
        ("0162", "0162_dead_letter_unowned_external_boot_jobs.sql"),
        ("0163", "0163_retained_teardown_requeue_clears_category.sql"),
        ("0164", "0164_dead_letter_exhausted_retained_teardown.sql"),
        ("0165", "0165_bound_acknowledged_retry_grant.sql"),
        ("0166", "0166_reprovision_incomplete_category.sql"),
        ("0167", "0167_unrouted_preparing_teardown_route.sql"),
        ("0168", "0168_tearing_down_authority_teardown.sql"),
        ("0169", "0169_ended_allocation_authority_teardown.sql"),
        ("0170", "0170_repeated_provider_conflict_terminal.sql"),
        ("0171", "0171_authority_system_discharge.sql"),
        ("0172", "0172_settled_install_build_use_release.sql"),
        ("0175", "0175_capture_publication_upload_fence.sql"),
        ("0176", "0176_vmcore_retention_write_fence.sql"),
        ("0177", "0177_recovery_orphan_quarantine_row_lock.sql"),
        ("0178", "0178_external_boot_conflict_from_head.sql"),
        ("0179", "0179_external_boot_prestop_system_holders.sql"),
        ("0180", "0180_remote_module_activate_evidence.sql"),
        ("0181", "0181_release_fail_while_recovering.sql"),
        ("0182", "0182_release_cleanup_evidence_phase.sql"),
        ("0183", "0183_authority_first_activation_proof.sql"),
        ("0184", "0184_cleanup_evidence_drop_resolve_conflict.sql"),
        ("0185", "0185_recover_fail_while_recovering.sql"),
        ("0186", "0186_quarantine_publication_adopted_identity.sql"),
        ("0187", "0187_remote_module_attempt_adopted_preparation.sql"),
        ("0188", "0188_bound_authority_system_retained_requeue.sql"),
        ("0189", "0189_authority_system_ssh_forward.sql"),
        ("0190", "0190_byo_host_resources.sql"),
        ("0191", "0191_authority_system_ssh_forward_immutable.sql"),
        ("0193", "0193_external_boot_install_refusal.sql"),
        ("0194", "0194_stranded_activation_settlement.sql"),
        ("0195", "0195_stranded_activation_observation.sql"),
        ("0196", "0196_authority_system_receipt_pending.sql"),
        ("0197", "0197_settled_teardown_route_fence.sql"),
        ("0198", "0198_settle_ends_exhausted_boot_job.sql"),
        ("0199", "0199_capture_predicates_string_bodies.sql"),
        ("0200", "0200_system_devices.sql"),
        ("0201", "0201_system_devices_role_grants.sql"),
        ("0202", "0202_force_unplug_job_kind.sql"),
        ("0203", "0203_device_job_attempt_lock.sql"),
        ("0204", "0204_authority_activation_boot_step.sql"),
        ("0205", "0205_authority_teardown_repair_fairness.sql"),
        ("0206", "0206_worker_claimable_receipt_fence.sql"),
        ("0207", "0207_authority_system_quarantine_takeover.sql"),
        ("0208", "0208_suspended_prepare_takeover_plan.sql"),
        ("0209", "0209_pending_activate_teardown_route.sql"),
        ("0210", "0210_job_claim_numbers.sql"),
        ("0211", "0211_effects.sql"),
        ("0212", "0212_effect_ownership.sql"),
        ("0213", "0213_claim_rechecks_hold.sql"),
        ("0214", "0214_reprovision_changes.sql"),
        ("0215", "0215_effects_system_begun_index.sql"),
        ("0216", "0216_resource_leaked_domains.sql"),
        ("0217", "0217_resource_host_id.sql"),
        ("0218", "0218_resource_host_block.sql"),
        ("0219", "0219_ssh_key_changes.sql"),
        ("0220", "0220_install_changes.sql"),
        ("0221", "0221_service_runs.sql"),
        ("0222", "0222_console_cursors.sql"),
        ("0223", "0223_boot_changes.sql"),
        ("0224", "0224_object_downloads.sql"),
        ("0225", "0225_power_changes.sql"),
        ("0226", "0226_guest_crashes.sql"),
        ("0227", "0227_sysrq_changes.sql"),
        ("0228", "0228_vmcore_captures.sql"),
        ("0229", "0229_recorded_vmcore_guard.sql"),
        ("0230", "0230_debug_changes.sql"),
        ("0231", "0231_vmcore_digests.sql"),
        ("0232", "0232_debug_session_runs.sql"),
        ("0233", "0233_debug_callers.sql"),
        ("0234", "0234_reconcile_requests.sql"),
    ]


def test_0091_seeds_exactly_the_three_sweep_lanes(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)

    rows = pg_conn.execute(
        "SELECT lane, after_key FROM system_object_sweep_cursors ORDER BY lane"
    ).fetchall()

    assert rows == [("local", None), ("remote", None), ("row-backed", None)]


def test_0091_lane_check_accepts_only_declared_system_cleanup_lanes(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)

    constraint = pg_conn.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid = 'system_object_sweep_cursors'::regclass AND contype = 'c'"
    ).fetchone()
    assert constraint is not None
    assert set(re.findall(r"'([^']+)'", str(constraint[0]))) == {
        "local",
        "remote",
        "row-backed",
    }

    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute("INSERT INTO system_object_sweep_cursors (lane) VALUES ('third-lane')")


def test_0091_cursor_columns_have_the_required_nullability(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)

    rows = pg_conn.execute(
        "SELECT column_name, data_type, is_nullable, column_default "
        "FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'system_object_sweep_cursors' "
        "ORDER BY ordinal_position"
    ).fetchall()

    assert rows[0][:3] == ("lane", "text", "NO")
    assert rows[1] == ("after_key", "text", "YES", None)
    assert rows[2][0:3] == ("updated_at", "timestamp with time zone", "NO")
    assert rows[2][3] is not None and "now()" in rows[2][3]
