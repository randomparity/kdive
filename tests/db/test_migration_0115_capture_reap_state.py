"""Migration 0115 persists reap-once convergence for capture reclamation (ADR-0556, #1946)."""

from __future__ import annotations

from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kdive.db import migrate

_RECONCILER_CUTOFF_COLUMNS = ("singleton", "complete", "cutoff_at")


def test_latest_migrations_are_discovered_in_order() -> None:
    migrations = migrate.discover_migrations()

    assert [(item.version, item.filename) for item in migrations[-113:]] == [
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


def _job(conn: psycopg.Connection) -> str:
    job_id = str(uuid4())
    conn.execute(
        "INSERT INTO jobs (id, kind, payload, state, max_attempts, authorizing, dedup_key) "
        "VALUES (%s, 'capture_traffic', %s, 'failed', 3, %s, %s)",
        (
            job_id,
            Jsonb({"run_id": str(uuid4())}),
            Jsonb({"principal": "p", "project": "project-a"}),
            job_id,
        ),
    )
    return job_id


def test_0115_reap_state_columns_have_the_required_nullability(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)

    rows = pg_conn.execute(
        "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'capture_reap_state' "
        "ORDER BY ordinal_position"
    ).fetchall()

    assert rows == [
        ("job_id", "uuid", "NO"),
        ("attempts", "integer", "NO"),
        ("retry_after", "timestamp with time zone", "YES"),
        ("reclaimed_at", "timestamp with time zone", "YES"),
        ("created_at", "timestamp with time zone", "NO"),
        ("updated_at", "timestamp with time zone", "NO"),
    ]


def test_0115_records_a_reclaimed_row_with_no_retry_deadline(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    job_id = _job(pg_conn)

    pg_conn.execute(
        "INSERT INTO capture_reap_state (job_id, attempts, reclaimed_at) VALUES (%s, 1, now())",
        (job_id,),
    )

    row = pg_conn.execute(
        "SELECT attempts, retry_after, reclaimed_at FROM capture_reap_state WHERE job_id = %s",
        (job_id,),
    ).fetchone()
    assert row is not None
    assert row[0] == 1
    assert row[1] is None
    assert row[2] is not None


def test_0115_records_a_deferred_row_with_a_deadline_and_a_spent_attempt(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    job_id = _job(pg_conn)

    pg_conn.execute(
        "INSERT INTO capture_reap_state (job_id, attempts, retry_after) "
        "VALUES (%s, 2, now() + interval '5 minutes')",
        (job_id,),
    )

    row = pg_conn.execute(
        "SELECT attempts, retry_after, reclaimed_at FROM capture_reap_state WHERE job_id = %s",
        (job_id,),
    ).fetchone()
    assert row is not None
    assert row[0] == 2
    assert row[1] is not None
    assert row[2] is None


def test_0115_rejects_a_row_that_is_neither_reclaimed_nor_scheduled(
    pg_conn: psycopg.Connection,
) -> None:
    """A row that says nothing would leave its job ineligible while recording no completion."""
    migrate.apply_migrations(pg_conn)
    job_id = _job(pg_conn)

    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute("INSERT INTO capture_reap_state (job_id) VALUES (%s)", (job_id,))


def test_0115_rejects_a_retry_deadline_on_a_reclaimed_row(pg_conn: psycopg.Connection) -> None:
    """Reclaimed rows are terminal, so a deadline on one is a contradiction."""
    migrate.apply_migrations(pg_conn)
    job_id = _job(pg_conn)

    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO capture_reap_state (job_id, attempts, retry_after, reclaimed_at) "
            "VALUES (%s, 1, now(), now())",
            (job_id,),
        )


def test_0115_rejects_a_deferred_row_that_spent_no_attempt(pg_conn: psycopg.Connection) -> None:
    """The attempt that deferred a row is itself spent, so a deferral at zero cannot exist."""
    migrate.apply_migrations(pg_conn)
    job_id = _job(pg_conn)

    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO capture_reap_state (job_id, attempts, retry_after) VALUES (%s, 0, now())",
            (job_id,),
        )


def test_0115_reap_state_is_removed_with_its_job(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    job_id = _job(pg_conn)
    pg_conn.execute(
        "INSERT INTO capture_reap_state (job_id, attempts, reclaimed_at) VALUES (%s, 1, now())",
        (job_id,),
    )

    pg_conn.execute("DELETE FROM jobs WHERE id = %s", (job_id,))

    remaining = pg_conn.execute("SELECT count(*) FROM capture_reap_state").fetchone()
    assert remaining == (0,)


def test_0115_reap_state_requires_a_real_job(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        pg_conn.execute(
            "INSERT INTO capture_reap_state (job_id, attempts, reclaimed_at) VALUES (%s, 1, now())",
            (str(uuid4()),),
        )


def test_0115_grants_the_reconciler_the_writes_the_sweep_makes(
    pg_conn: psycopg.Connection,
) -> None:
    """Only the reconciler writes reap state; the server reads it for support."""
    migrate.apply_migrations(pg_conn)

    granted: set[tuple[str, str]] = set()
    for role in ("kdive_reconciler", "kdive_server", "kdive_worker", "kdive_lifecycle_witness"):
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            row = pg_conn.execute(
                "SELECT has_table_privilege(%s, 'public.capture_reap_state', %s)",
                (role, privilege),
            ).fetchone()
            assert row is not None
            if row[0]:
                granted.add((role, privilege))

    assert granted == {
        ("kdive_reconciler", "SELECT"),
        ("kdive_reconciler", "INSERT"),
        ("kdive_reconciler", "UPDATE"),
        ("kdive_server", "SELECT"),
    }


def test_0115_lets_the_reconciler_read_the_cutover_generation_by_column(
    pg_conn: psycopg.Connection,
) -> None:
    """The pre-cutover evidence path needs the cutoff; it stays a column grant, not a table one."""
    migrate.apply_migrations(pg_conn)

    for column in _RECONCILER_CUTOFF_COLUMNS:
        readable = pg_conn.execute(
            "SELECT has_column_privilege("
            "'kdive_reconciler', 'public.capture_operation_cutoff', %s, 'SELECT')",
            (column,),
        ).fetchone()
        assert readable == (True,), column

    assert pg_conn.execute(
        "SELECT has_table_privilege("
        "'kdive_reconciler', 'public.capture_operation_cutoff', 'SELECT')"
    ).fetchone() == (False,)
    assert pg_conn.execute(
        "SELECT has_column_privilege("
        "'kdive_reconciler', 'public.capture_operation_cutoff', 'operation_quiescent', 'SELECT')"
    ).fetchone() == (False,)
