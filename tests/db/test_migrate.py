"""Tests for the forward-only migration runner (ADR-0015)."""

from __future__ import annotations

import hashlib
import re
from enum import StrEnum
from pathlib import Path
from typing import LiteralString

import psycopg
import pytest

from kdive.artifacts.uploads.upload_manifest import UPLOAD_OWNER_KINDS
from kdive.components.records import ComponentUploadState
from kdive.db import migrate
from kdive.domain import errors
from kdive.domain.capacity import state
from kdive.domain.catalog import images, resources
from kdive.domain.lifecycle.run_steps import PERSISTED_RUN_STEP_STATES
from kdive.domain.operations import jobs
from kdive.inventory.overrides import InventoryOverrideDisposition

# Each lifecycle/category CHECK constraint and the enum it must mirror (ADR-0015).
CHECK_ENUMS = [
    ("resources_status_check", state.ResourceStatus),
    ("allocations_state_check", state.AllocationState),
    ("systems_state_check", state.SystemState),
    ("investigations_state_check", state.InvestigationState),
    ("runs_state_check", state.RunState),
    ("debug_sessions_state_check", state.DebugSessionState),
    ("jobs_state_check", state.JobState),
    ("jobs_kind_check", jobs.JobKind),
    ("runs_failure_category_check", errors.ErrorCategory),
    ("jobs_error_category_check", errors.ErrorCategory),
    ("allocations_failure_category_check", errors.ErrorCategory),
    ("systems_failure_category_check", errors.ErrorCategory),
    ("image_visibility_check", images.ImageVisibility),
    ("image_state_check", images.ImageState),
    ("image_catalog_managed_by_check", resources.ManagedBy),
    ("resources_managed_by_check", resources.ManagedBy),
    ("component_uploads_state_check", ComponentUploadState),
    ("inventory_overrides_disposition_check", InventoryOverrideDisposition),
]

OBJECT_TABLES = {
    "resources",
    "allocations",
    "systems",
    "investigations",
    "runs",
    "run_steps",
    "debug_sessions",
    "jobs",
    "artifacts",
    "audit_log",
}

# Tables migration 0002 adds (M1 accounting/admission data layer).
M1_TABLES = {
    "cost_class_coefficients",
    "budgets",
    "quotas",
    "ledger",
    "idempotency_keys",
}


def _tables(conn: psycopg.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
    ).fetchall()
    return {r[0] for r in rows}


def _unique_constraints(conn: psycopg.Connection, table: str) -> set[frozenset[str]]:
    rows = conn.execute(
        """
        SELECT kcu.column_name, tc.constraint_name
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name
         AND tc.table_schema = kcu.table_schema
        WHERE tc.constraint_type = 'UNIQUE'
          AND tc.table_schema = 'public' AND tc.table_name = %s
        """,
        (table,),
    ).fetchall()
    by_constraint: dict[str, set[str]] = {}
    for column, constraint in rows:
        by_constraint.setdefault(constraint, set()).add(column)
    return {frozenset(cols) for cols in by_constraint.values()}


def test_creates_all_tables(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    tables = _tables(pg_conn)
    assert tables >= OBJECT_TABLES
    assert "schema_migrations" in tables
    assert "system_root_provenance" in tables


def test_system_root_provenance_schema_is_immutable_snapshot(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    columns = {
        row[0]
        for row in pg_conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'system_root_provenance'"
        ).fetchall()
    }
    assert columns == {
        "system_id",
        "source_image_id",
        "project",
        "architecture",
        "image_digest",
        "root_spec",
        "created_at",
    }
    triggers = pg_conn.execute(
        "SELECT trigger_name FROM information_schema.triggers "
        "WHERE event_object_schema = 'public' AND event_object_table = 'system_root_provenance'"
    ).fetchall()
    assert ("system_root_provenance_immutable",) in triggers


def test_rerun_is_a_noop(pg_conn: psycopg.Connection) -> None:
    first = migrate.apply_migrations(pg_conn)
    second = migrate.apply_migrations(pg_conn)
    assert first == [
        "0001",
        "0002",
        "0003",
        "0004",
        "0005",
        "0006",
        "0007",
        "0008",
        "0009",
        "0010",
        "0011",
        "0012",
        "0013",
        "0014",
        "0015",
        "0016",
        "0017",
        "0018",
        "0019",
        "0020",
        "0021",
        "0022",
        "0023",
        "0024",
        "0025",
        "0026",
        "0027",
        "0028",
        "0029",
        "0030",
        "0031",
        "0032",
        "0033",
        "0034",
        "0035",
        "0036",
        "0037",
        "0038",
        "0039",
        "0040",
        "0041",
        "0042",
        "0043",
        "0044",
        "0045",
        "0046",
        "0047",
        "0048",
        "0049",
        "0050",
        "0051",
        "0052",
        "0053",
        "0054",
        "0055",
        "0056",
        "0057",
        "0058",
        "0059",
        "0060",
        "0061",
        "0062",
        "0063",
        "0064",
        "0065",
        "0066",
        "0067",
        "0068",
        "0069",
        "0070",
        "0071",
        "0072",
        "0074",
        "0075",
        "0076",
        "0077",
        "0078",
        "0079",
        "0080",
        "0081",
        "0082",
        "0083",
        "0084",
        "0085",
        "0086",
        "0087",
        "0089",
        "0090",
        "0091",
        "0092",
        "0093",
        "0094",
        "0095",
        "0096",
        "0097",
        "0098",
        "0099",
        "0100",
        "0101",
        "0102",
        "0103",
        "0104",
        "0105",
        "0106",
        "0107",
        "0108",
        "0109",
        "0110",
        "0111",
        "0112",
        "0113",
        "0114",
        "0115",
        "0116",
        "0117",
        "0118",
        "0119",
        "0120",
        "0121",
        "0122",
        "0123",
        "0124",
        "0125",
        "0126",
        "0127",
        "0128",
        "0130",
        "0131",
        "0132",
        "0133",
        "0134",
        "0135",
        "0136",
        "0137",
        "0138",
        "0140",
        "0142",
        "0143",
        "0144",
        "0145",
        "0146",
        "0147",
        "0148",
        "0149",
        "0150",
        "0151",
        "0152",
        "0153",
        "0154",
        "0155",
        "0156",
        "0157",
        "0158",
        "0159",
        "0160",
        "0161",
        "0162",
        "0163",
        "0164",
        "0165",
        "0166",
        "0167",
        "0168",
        "0169",
        "0170",
        "0171",
        "0172",
        "0175",
        "0176",
        "0177",
        "0178",
        "0179",
        "0180",
        "0181",
        "0182",
        "0183",
        "0184",
        "0185",
        "0186",
        "0187",
        "0188",
        "0189",
        "0190",
        "0191",
        "0193",
        "0194",
        "0195",
        "0196",
        "0197",
        "0198",
        "0199",
        "0200",
        "0201",
        "0202",
        "0203",
        "0204",
        "0205",
        "0206",
        "0207",
        "0208",
        "0209",
        "0210",
        "0211",
        "0212",
        "0213",
        "0214",
        "0215",
        "0216",
        "0217",
        "0218",
        "0219",
        "0220",
        "0221",
        "0222",
        "0223",
        "0224",
        "0225",
        "0226",
        "0227",
        "0228",
        "0229",
        "0230",
        "0231",
        "0232",
        "0233",
        "0234",
    ]
    assert second == []


def test_investigation_build_migration_tail_is_unique_and_monotonic() -> None:
    """The #1803 migrations follow main's immutable 0095–0097 prefix."""
    migrations = migrate.discover_migrations()
    versions = [migration.version for migration in migrations]

    assert len(versions) == len(set(versions))
    assert [
        (migration.version, migration.filename)
        for migration in migrations
        if migration.version >= "0099"
    ] == [
        ("0099", "0099_investigation_build_use_recovery.sql"),
        ("0100", "0100_build_use_recovery_bounds.sql"),
        ("0101", "0101_investigation_build_gc_indexes.sql"),
        ("0102", "0102_build_artifact_gc_cursors.sql"),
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


def test_unique_constraints_present(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    assert frozenset({"run_id", "step"}) in _unique_constraints(pg_conn, "run_steps")
    assert frozenset({"dedup_key"}) in _unique_constraints(pg_conn, "jobs")


def test_investigation_build_catalog_schema(pg_conn: psycopg.Connection) -> None:
    """Migration 0095 persists immutable, generation-scoped build records."""
    migrate.apply_migrations(pg_conn)

    assert "investigation_builds" in _tables(pg_conn)
    columns = _columns(pg_conn, "investigation_builds")
    assert columns == {
        "investigation_id": "uuid",
        "generation": "uuid",
        "build_ref": "text",
        "content_digest": "text",
        "canonical_document": "jsonb",
        "build_result": "jsonb",
        "artifacts": "jsonb",
        "target_kind": "text",
        "build_profile": "jsonb",
        "state": "text",
        "expires_at": "timestamp with time zone",
        "reclaim_retry_at": "timestamp with time zone",
        "created_at": "timestamp with time zone",
        "updated_at": "timestamp with time zone",
    }
    primary_key = pg_conn.execute(
        """
        SELECT array_agg(a.attname ORDER BY key.ordinality)
        FROM pg_constraint c
        CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS key(attnum, ordinality)
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = key.attnum
        WHERE c.conrelid = 'investigation_builds'::regclass AND c.contype = 'p'
        """
    ).fetchone()
    assert primary_key == (["investigation_id", "generation"],)
    assert frozenset({"investigation_id", "build_ref"}) in _unique_constraints(
        pg_conn, "investigation_builds"
    )
    checks = {
        row[0]: row[1]
        for row in pg_conn.execute(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'investigation_builds'::regclass AND contype = 'c'"
        ).fetchall()
    }
    assert "^[0-9a-f]{64}$" in checks["investigation_builds_content_digest_check"]
    assert checks["investigation_builds_build_ref_check"] == (
        "CHECK ((build_ref = ((content_digest || '.'::text) || (generation)::text)))"
    )
    assert "active" in checks["investigation_builds_state_check"]
    assert "reclaiming" in checks["investigation_builds_state_check"]
    assert _nullable(pg_conn, "runs").get("build_ref") == "YES"
    active_digest_index = pg_conn.execute(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'investigation_builds_active_digest_idx'"
    ).fetchone()
    assert active_digest_index == (
        "CREATE INDEX investigation_builds_active_digest_idx ON public.investigation_builds "
        "USING btree (investigation_id, content_digest) WHERE (state = 'active'::text)",
    )
    expiry_index = pg_conn.execute(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'investigation_builds_expires_at_idx'"
    ).fetchone()
    assert expiry_index is not None and "expires_at" in expiry_index[0]


def test_0095_declares_stop_old_first_projection_boundary(pg_conn: psycopg.Connection) -> None:
    sql_text = (migrate.SCHEMA_DIR / "0095_investigation_builds.sql").read_text()
    assert "pg_stat_activity" in sql_text
    assert "requires stop-old-first" in sql_text

    migrate.apply_migrations(pg_conn)
    all_columns = [
        row[0]
        for row in pg_conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'runs' ORDER BY ordinal_position"
        ).fetchall()
    ]
    assert "build_ref" in all_columns
    prior_projection = [name for name in all_columns if name != "build_ref"]
    assert len(prior_projection) + 1 == len(all_columns)


def test_investigation_build_gc_cursor_schema(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)

    assert _columns(pg_conn, "investigation_build_gc_cursor") == {
        "lane": "text",
        "investigation_id": "uuid",
        "generation": "uuid",
    }
    lanes = pg_conn.execute(
        "SELECT lane FROM investigation_build_gc_cursor ORDER BY lane"
    ).fetchall()
    assert lanes == [("closed",), ("expired",)]


def test_investigation_build_tombstone_schema(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)

    assert _columns(pg_conn, "investigation_build_tombstones") == {
        "investigation_id": "uuid",
        "build_ref": "text",
        "expires_at": "timestamp with time zone",
        "reclaimed_at": "timestamp with time zone",
    }
    primary_key = pg_conn.execute(
        "SELECT array_agg(a.attname ORDER BY key.ordinality) FROM pg_constraint c "
        "CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS key(attnum, ordinality) "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = key.attnum "
        "WHERE c.conrelid = 'investigation_build_tombstones'::regclass AND c.contype = 'p'"
    ).fetchone()
    assert primary_key == (["investigation_id", "build_ref"],)


def test_worker_incarnation_tombstones_are_permanent_and_bounded(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    assert _columns(pg_conn, "worker_incarnations") == {
        "incarnation": "text",
        "authority_kind": "text",
        "authority_binding": "jsonb",
        "fence_protocol": "integer",
        "credential_hash": "bytea",
        "credential_envelope": "bytea",
        "credential_acknowledged_at": "timestamp with time zone",
        "state": "text",
        "recorded_at": "timestamp with time zone",
        "terminated_at": "timestamp with time zone",
        "outcome": "text",
    }
    assert pg_conn.execute(
        "SELECT confdeltype FROM pg_constraint WHERE conrelid = "
        "'investigation_build_use_recoveries'::regclass AND contype = 'f' "
        "AND confrelid = 'worker_incarnations'::regclass"
    ).fetchone() == ("a",)
    constraints = {
        row[0]: row[1]
        for row in pg_conn.execute(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid IN "
            "('worker_incarnations'::regclass, "
            "'investigation_build_use_recoveries'::regclass) AND contype = 'c'"
        ).fetchall()
    }
    assert "octet_length(incarnation)" in constraints["worker_incarnations_incarnation_bounded"]
    assert (
        "octet_length((authority_binding)::text)"
        in constraints["worker_incarnations_binding_bounded"]
    )
    recovery_columns = _columns(pg_conn, "investigation_build_use_recoveries")
    assert recovery_columns["project"] == "text"


def test_staged_legacy_incarnations_get_unusable_unique_credentials(
    pg_conn: psycopg.Connection,
) -> None:
    """Pre-Task-2 owner inserts stay executable without minting a deliverable credential."""
    _apply_through(pg_conn, "0103")
    pg_conn.execute(
        "INSERT INTO worker_incarnations (incarnation, authority_kind, authority_binding) VALUES "
        "('legacy:a', 'local', '{}'::jsonb), ('legacy:b', 'local', '{}'::jsonb)"
    )
    rows = pg_conn.execute(
        "SELECT fence_protocol, octet_length(credential_hash), credential_hash "
        "FROM worker_incarnations WHERE incarnation LIKE 'legacy:%' ORDER BY incarnation"
    ).fetchall()
    assert [row[:2] for row in rows] == [(1, 32), (1, 32)]
    assert rows[0][2] != rows[1][2]


def test_dedup_key_not_null(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    row = pg_conn.execute(
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_name = 'jobs' AND column_name = 'dedup_key'"
    ).fetchone()
    assert row is not None and row[0] == "NO"


def _seed_run_for_steps(conn: psycopg.Connection) -> str:
    """Insert the resource->allocation->system->investigation->run FK chain for run_steps."""
    resource_id = _seed_resource_row(conn)
    alloc = conn.execute(
        "INSERT INTO allocations (resource_id, state, principal, project) "
        "VALUES (%s, 'granted', 'alice', 'proj') RETURNING id",
        (resource_id,),
    ).fetchone()
    assert alloc is not None
    sysm = conn.execute(
        "INSERT INTO systems (allocation_id, state, provisioning_profile, principal, project) "
        "VALUES (%s, 'ready', '{}'::jsonb, 'alice', 'proj') RETURNING id",
        (alloc[0],),
    ).fetchone()
    assert sysm is not None
    inv = conn.execute(
        "INSERT INTO investigations (title, state, principal, project) "
        "VALUES ('t', 'open', 'alice', 'proj') RETURNING id"
    ).fetchone()
    assert inv is not None
    run = conn.execute(
        "INSERT INTO runs (investigation_id, system_id, target_kind, state, build_profile, "
        "principal, project) "
        "VALUES (%s, %s, 'local-libvirt', 'created', '{}'::jsonb, 'alice', 'proj') RETURNING id",
        (inv[0], sysm[0]),
    ).fetchone()
    assert run is not None
    return str(run[0])


def test_run_steps_state_check_admits_persisted_values_and_rejects_others(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    run_id = _seed_run_for_steps(pg_conn)
    for step_state in PERSISTED_RUN_STEP_STATES:
        pg_conn.execute(
            "INSERT INTO run_steps (run_id, step, state) VALUES (%s, %s, %s)",
            (run_id, f"step-{step_state}", step_state),
        )
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO run_steps (run_id, step, state) VALUES (%s, 'bad', 'bogus')",
            (run_id,),
        )


def test_run_steps_state_check_admits_exactly_persisted_values(
    pg_conn: psycopg.Connection,
) -> None:
    """The CHECK's admitted set equals the persisted run-step states; no SQL-only extras."""
    migrate.apply_migrations(pg_conn)
    row = pg_conn.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conname = 'run_steps_state_check'"
    ).fetchone()
    assert row is not None, "run_steps_state_check constraint is missing"
    # pg renders the CHECK with the admitted values as single-quoted literals
    # (state = ANY (ARRAY['running'::text, ...]) or state IN ('running', ...)); the
    # ::text casts sit outside the quotes, so the quoted tokens are exactly the values.
    admitted = set(re.findall(r"'([^']+)'", row[0]))
    assert admitted == set(PERSISTED_RUN_STEP_STATES)


def test_component_uploads_state_check_admits_exactly_the_enum(pg_conn: psycopg.Connection) -> None:
    """The CHECK's admitted set equals ComponentUploadState exactly — no SQL-only extras.

    Closes the direction CHECK_ENUMS cannot check: a value present in SQL but absent
    from the enum (the schema-only `failed` value removed by 0044, ADR-0172).
    """
    migrate.apply_migrations(pg_conn)
    row = pg_conn.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conname = 'component_uploads_state_check'"
    ).fetchone()
    assert row is not None, "component_uploads_state_check constraint is missing"
    admitted = set(re.findall(r"'([^']+)'", row[0]))
    assert admitted == {s.value for s in ComponentUploadState}


def test_component_uploads_state_check_rejects_removed_failed_value(
    pg_conn: psycopg.Connection,
) -> None:
    """The recreated CHECK (0044) admits the enum states and rejects the removed `failed`."""
    migrate.apply_migrations(pg_conn)
    for valid in ("pending", "finalized"):
        pg_conn.execute(
            "INSERT INTO component_uploads (tenant, provider, component_kind, sha256, "
            "size_bytes, visibility, project, principal, state, deadline) "
            "VALUES ('t', 'local-libvirt', 'rootfs', %s, 1, 'project', 'proj', 'alice', %s, "
            "now() + interval '1 hour')",
            ("sha256:" + "a" * 64, valid),
        )
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO component_uploads (tenant, provider, component_kind, sha256, "
            "size_bytes, visibility, project, principal, state, deadline) "
            "VALUES ('t', 'local-libvirt', 'rootfs', %s, 1, 'project', 'proj', 'alice', "
            "'failed', now() + interval '1 hour')",
            ("sha256:" + "a" * 64,),
        )


# Migration 0046 adds the inventory-override ledger (ADR-0199, #638): the per-identity
# detached/removed record the reconcile inventory pass consults so a runtime mutation wins over
# systems.toml without losing drift repair for identities that carry no entry.


def test_migration_0046_creates_inventory_overrides_table(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    assert "inventory_overrides" in _tables(pg_conn)
    cols = _columns(pg_conn, "inventory_overrides")
    assert cols.get("source_kind") == "text"
    assert cols.get("resource_kind") == "text"
    assert cols.get("name") == "text"
    assert cols.get("disposition") == "text"
    assert cols.get("reason") == "text"
    assert cols.get("actor") == "text"
    assert cols.get("created_at") == "timestamp with time zone"
    nullable = _nullable(pg_conn, "inventory_overrides")
    for col in ("source_kind", "resource_kind", "name", "disposition", "reason", "actor"):
        assert nullable.get(col) == "NO", col


def test_inventory_overrides_primary_key_is_full_identity(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    rows = pg_conn.execute(
        """
        SELECT kcu.column_name
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name
        WHERE tc.constraint_type = 'PRIMARY KEY'
          AND tc.table_schema = 'public' AND tc.table_name = 'inventory_overrides'
        ORDER BY kcu.ordinal_position
        """
    ).fetchall()
    assert [r[0] for r in rows] == ["source_kind", "resource_kind", "name"]


def test_inventory_overrides_disposition_check_admits_exactly_the_enum(
    pg_conn: psycopg.Connection,
) -> None:
    """The CHECK's admitted set equals InventoryOverrideDisposition exactly — no SQL-only extras.

    Closes the direction CHECK_ENUMS cannot check: a value present in SQL but absent from the enum.
    """
    migrate.apply_migrations(pg_conn)
    row = pg_conn.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conname = 'inventory_overrides_disposition_check'"
    ).fetchone()
    assert row is not None, "inventory_overrides_disposition_check constraint is missing"
    admitted = set(re.findall(r"'([^']+)'", row[0]))
    assert admitted == {d.value for d in InventoryOverrideDisposition}


def test_object_write_leases_owner_kind_check_admits_exactly_the_upload_owner_kinds(
    pg_conn: psycopg.Connection,
) -> None:
    """0084's CHECK equals UPLOAD_OWNER_KINDS exactly, in both directions (ADR-0502, #1687).

    The write lease is keyed by upload owner, and every mint site derives its owner kind from that
    curated tuple. A CHECK narrower than the tuple turns a legitimate mint into a runtime
    CheckViolation on a lane nobody tested; a CHECK wider than it admits a kind ``lock_scope_for``
    refuses, so the row would exist with no scope any writer locks under — a fence honoured by the
    sweep and taken by nobody. Migrations are immutable, so the drift would land in a *later* file
    and this is what fails when the two stop agreeing.
    """
    migrate.apply_migrations(pg_conn)
    row = pg_conn.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conname = 'object_write_leases_owner_kind_check'"
    ).fetchone()
    assert row is not None, "object_write_leases_owner_kind_check constraint is missing"
    admitted = set(re.findall(r"'([^']+)'", row[0]))
    assert admitted == set(UPLOAD_OWNER_KINDS)


def test_object_write_leases_requires_a_jobs_row(pg_conn: psycopg.Connection) -> None:
    """A lease's liveness is read from ``jobs``, so the FK is what stops an unreadable one existing.

    Without it a lease naming a job that never existed would satisfy the sweep's ``NOT EXISTS``
    fence — i.e. fence nothing — while being invisible to ``reap_stale_write_leases``' intent and
    permanent. The ``ON DELETE CASCADE`` half is covered in the reconciler suite.
    """
    migrate.apply_migrations(pg_conn)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        pg_conn.execute(
            "INSERT INTO object_write_leases (owner_kind, owner_id, job_id) "
            "VALUES ('runs', gen_random_uuid(), gen_random_uuid())"
        )


def test_inventory_overrides_disposition_check_rejects_unknown(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO inventory_overrides (source_kind, resource_kind, name, disposition, "
        "reason, actor) VALUES ('resource', 'remote-libvirt', 'h1', 'removed', 'r', 'alice')"
    )
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO inventory_overrides (source_kind, resource_kind, name, disposition, "
            "reason, actor) VALUES ('resource', 'remote-libvirt', 'h2', 'bogus', 'r', 'alice')"
        )


def test_inventory_overrides_pk_allows_same_name_across_kinds(pg_conn: psycopg.Connection) -> None:
    # The PK includes resource_kind, so a name may repeat across resource kinds (resources is
    # unique on (kind, name)); a duplicate full identity is rejected.
    migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO inventory_overrides (source_kind, resource_kind, name, disposition, "
        "reason, actor) VALUES ('resource', 'remote-libvirt', 'shared', 'removed', 'r', 'a')"
    )
    pg_conn.execute(
        "INSERT INTO inventory_overrides (source_kind, resource_kind, name, disposition, "
        "reason, actor) VALUES ('resource', 'fault-inject', 'shared', 'removed', 'r', 'a')"
    )
    with pytest.raises(psycopg.errors.UniqueViolation):
        pg_conn.execute(
            "INSERT INTO inventory_overrides (source_kind, resource_kind, name, disposition, "
            "reason, actor) VALUES ('resource', 'remote-libvirt', 'shared', 'detached', 'r', 'a')"
        )


def test_runs_expected_boot_failure_column(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    columns = _columns(pg_conn, "runs")
    assert columns["expected_boot_failure"] == "jsonb"


def test_state_check_rejects_unknown_value(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO resources (kind, pool, cost_class, status, host_uri) "
        "VALUES ('local-libvirt', 'p', 'c', 'available', 'qemu:///system')"
    )
    res = pg_conn.execute("SELECT id FROM resources").fetchone()
    assert res is not None
    resource_id = res[0]
    pg_conn.execute(
        "INSERT INTO allocations (resource_id, state, principal, project) "
        "VALUES (%s, 'granted', 'alice', 'proj')",
        (resource_id,),
    )
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO allocations (resource_id, state, principal, project) "
            "VALUES (%s, 'bogus', 'alice', 'proj')",
            (resource_id,),
        )


def test_artifacts_sensitivity_check_admits_quarantined(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
        "retention_class) VALUES ('systems', gen_random_uuid(), 'k', 'e', 'quarantined', "
        "'console')"
    )
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
            "retention_class) VALUES ('systems', gen_random_uuid(), 'k2', 'e', 'bogus', "
            "'console')"
        )


def test_checksum_mismatch_raises(pg_conn: psycopg.Connection, monkeypatch) -> None:
    migrate.apply_migrations(pg_conn)
    real = migrate.discover_migrations()

    def tampered() -> list[migrate.Migration]:
        m = real[0]
        return [migrate.Migration(m.version, m.filename, m.sql + "\n-- edit", "deadbeef")]

    monkeypatch.setattr(migrate, "discover_migrations", tampered)
    with pytest.raises(migrate.MigrationError, match="checksum"):
        migrate.apply_migrations(pg_conn)


def test_bad_filename_rejected(tmp_path: Path) -> None:
    (tmp_path / "init.sql").write_text("SELECT 1;")
    with pytest.raises(migrate.MigrationError, match="filename"):
        migrate.discover_migrations(tmp_path)


def test_duplicate_version_rejected(tmp_path: Path) -> None:
    (tmp_path / "0001_a.sql").write_text("SELECT 1;")
    (tmp_path / "0001_b.sql").write_text("SELECT 2;")
    with pytest.raises(migrate.MigrationError) as exc:
        migrate.discover_migrations(tmp_path)
    # The error names both colliding files so an operator can find them; assert the
    # first-seen filename is carried through, not just the "duplicate" phrase.
    message = str(exc.value)
    assert "0001_a.sql" in message
    assert "0001_b.sql" in message


def test_missing_schema_dir_raises(tmp_path: Path) -> None:
    with pytest.raises(migrate.MigrationError, match="does not exist"):
        migrate.discover_migrations(tmp_path / "nope")


def test_apply_requires_idle_connection(postgres_url: str) -> None:
    with psycopg.connect(postgres_url) as conn:  # autocommit=False
        conn.execute("SELECT 1")  # opens a server-side transaction
        with pytest.raises(migrate.MigrationError) as exc:
            migrate.apply_migrations(conn)
        # Anchor on the message head so a mutation that wraps/garbles the text (not
        # just one that drops the "open transaction" substring) is still caught.
        assert str(exc.value).startswith(
            "apply_migrations requires a connection with no open transaction"
        )
        conn.rollback()


def test_applied_file_missing_raises(pg_conn: psycopg.Connection, monkeypatch) -> None:
    migrate.apply_migrations(pg_conn)  # records 0001 from the real dir
    monkeypatch.setattr(migrate, "discover_migrations", lambda: [])
    with pytest.raises(migrate.MigrationError, match="missing"):
        migrate.apply_migrations(pg_conn)


def test_checksum_matches_file_bytes(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    found = pg_conn.execute(
        "SELECT version, checksum FROM schema_migrations WHERE version = '0001'"
    ).fetchone()
    assert found is not None
    version, checksum = found
    sql_path = migrate.SCHEMA_DIR / "0001_init.sql"
    expected = hashlib.sha256(sql_path.read_bytes()).hexdigest()
    assert version == "0001" and checksum == expected


@pytest.mark.parametrize("constraint, enum", CHECK_ENUMS)
def test_check_constraint_covers_every_enum_value(
    pg_conn: psycopg.Connection, constraint: str, enum: type[StrEnum]
) -> None:
    """Every Python enum value must appear in its SQL CHECK (ties SQL to the model)."""
    migrate.apply_migrations(pg_conn)
    row = pg_conn.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s",
        (constraint,),
    ).fetchone()
    assert row is not None, f"constraint {constraint} not found in the schema"
    definition = row[0]
    missing = [m.value for m in enum if f"'{m.value}'" not in definition]
    assert not missing, f"{constraint} is missing enum values {missing}"


def test_investigations_description_column(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    columns = _columns(pg_conn, "investigations")
    assert columns["description"] == "text"


def test_runs_failing_job_id_column(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    columns = _columns(pg_conn, "runs")
    assert columns["failing_job_id"] == "uuid"
    row = pg_conn.execute(
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_name = 'runs' AND column_name = 'failing_job_id'"
    ).fetchone()
    assert row is not None and row[0] == "YES"


def test_investigations_description_length_check(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO investigations (title, state, principal, project) "
        "VALUES ('t', 'open', 'p', 'proj')"
    )
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute("UPDATE investigations SET description = repeat('x', 4097)")


def _is_nullable(conn: psycopg.Connection, table: str, column: str) -> bool:
    row = conn.execute(
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_name = %s AND column_name = %s",
        (table, column),
    ).fetchone()
    assert row is not None
    return row[0] == "YES"


def test_runs_system_id_nullable_and_target_kind_not_null(pg_conn: psycopg.Connection) -> None:
    """0042 relaxes runs.system_id to nullable and adds a NOT NULL runs.target_kind."""
    migrate.apply_migrations(pg_conn)
    columns = _columns(pg_conn, "runs")
    assert columns["target_kind"] == "text"
    assert _is_nullable(pg_conn, "runs", "system_id") is True
    assert _is_nullable(pg_conn, "runs", "target_kind") is False


def test_0042_backfills_target_kind_from_resource_kind(
    pg_conn: psycopg.Connection, monkeypatch
) -> None:
    """A Run that predates 0042 gets target_kind backfilled from its resource kind."""
    full = migrate.discover_migrations()
    through_0041 = [m for m in full if m.version <= "0041"]
    monkeypatch.setattr(migrate, "discover_migrations", lambda: through_0041)
    migrate.apply_migrations(pg_conn)

    def _scalar(query: LiteralString, params: tuple = ()) -> object:
        row = pg_conn.execute(query, params).fetchone()
        assert row is not None
        return row[0]

    pg_conn.execute(
        "INSERT INTO resources (kind, pool, cost_class, status, host_uri) "
        "VALUES ('remote-libvirt', 'p', 'c', 'available', 'qemu+tls://h/system')"
    )
    resource_id = _scalar("SELECT id FROM resources")
    pg_conn.execute(
        "INSERT INTO allocations (resource_id, state, principal, project) "
        "VALUES (%s, 'granted', 'alice', 'proj')",
        (resource_id,),
    )
    allocation_id = _scalar("SELECT id FROM allocations")
    pg_conn.execute(
        "INSERT INTO systems (allocation_id, state, provisioning_profile, principal, project) "
        "VALUES (%s, 'ready', '{}'::jsonb, 'alice', 'proj')",
        (allocation_id,),
    )
    system_id = _scalar("SELECT id FROM systems")
    pg_conn.execute(
        "INSERT INTO investigations (title, state, principal, project) "
        "VALUES ('t', 'active', 'alice', 'proj')"
    )
    investigation_id = _scalar("SELECT id FROM investigations")
    pg_conn.execute(
        "INSERT INTO runs (investigation_id, system_id, state, build_profile, principal, project) "
        "VALUES (%s, %s, 'created', '{}'::jsonb, 'alice', 'proj')",
        (investigation_id, system_id),
    )

    monkeypatch.setattr(migrate, "discover_migrations", lambda: full)
    applied = migrate.apply_migrations(pg_conn)
    assert applied == [
        "0042",
        "0043",
        "0044",
        "0045",
        "0046",
        "0047",
        "0048",
        "0049",
        "0050",
        "0051",
        "0052",
        "0053",
        "0054",
        "0055",
        "0056",
        "0057",
        "0058",
        "0059",
        "0060",
        "0061",
        "0062",
        "0063",
        "0064",
        "0065",
        "0066",
        "0067",
        "0068",
        "0069",
        "0070",
        "0071",
        "0072",
        "0074",
        "0075",
        "0076",
        "0077",
        "0078",
        "0079",
        "0080",
        "0081",
        "0082",
        "0083",
        "0084",
        "0085",
        "0086",
        "0087",
        "0089",
        "0090",
        "0091",
        "0092",
        "0093",
        "0094",
        "0095",
        "0096",
        "0097",
        "0098",
        "0099",
        "0100",
        "0101",
        "0102",
        "0103",
        "0104",
        "0105",
        "0106",
        "0107",
        "0108",
        "0109",
        "0110",
        "0111",
        "0112",
        "0113",
        "0114",
        "0115",
        "0116",
        "0117",
        "0118",
        "0119",
        "0120",
        "0121",
        "0122",
        "0123",
        "0124",
        "0125",
        "0126",
        "0127",
        "0128",
        "0130",
        "0131",
        "0132",
        "0133",
        "0134",
        "0135",
        "0136",
        "0137",
        "0138",
        "0140",
        "0142",
        "0143",
        "0144",
        "0145",
        "0146",
        "0147",
        "0148",
        "0149",
        "0150",
        "0151",
        "0152",
        "0153",
        "0154",
        "0155",
        "0156",
        "0157",
        "0158",
        "0159",
        "0160",
        "0161",
        "0162",
        "0163",
        "0164",
        "0165",
        "0166",
        "0167",
        "0168",
        "0169",
        "0170",
        "0171",
        "0172",
        "0175",
        "0176",
        "0177",
        "0178",
        "0179",
        "0180",
        "0181",
        "0182",
        "0183",
        "0184",
        "0185",
        "0186",
        "0187",
        "0188",
        "0189",
        "0190",
        "0191",
        "0193",
        "0194",
        "0195",
        "0196",
        "0197",
        "0198",
        "0199",
        "0200",
        "0201",
        "0202",
        "0203",
        "0204",
        "0205",
        "0206",
        "0207",
        "0208",
        "0209",
        "0210",
        "0211",
        "0212",
        "0213",
        "0214",
        "0215",
        "0216",
        "0217",
        "0218",
        "0219",
        "0220",
        "0221",
        "0222",
        "0223",
        "0224",
        "0225",
        "0226",
        "0227",
        "0228",
        "0229",
        "0230",
        "0231",
        "0232",
        "0233",
        "0234",
    ]
    assert _scalar("SELECT target_kind FROM runs") == "remote-libvirt"


def _columns(conn: psycopg.Connection, table: str) -> dict[str, str]:
    rows = conn.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s",
        (table,),
    ).fetchall()
    return {name: dtype for name, dtype in rows}


def _indexed_columns(conn: psycopg.Connection, table: str) -> set[str]:
    rows = conn.execute(
        """
        SELECT a.attname
        FROM pg_index i
        JOIN pg_class t ON t.oid = i.indrelid
        JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY (i.indkey)
        WHERE t.relname = %s
        """,
        (table,),
    ).fetchall()
    return {r[0] for r in rows}


def _nullable(conn: psycopg.Connection, table: str) -> dict[str, str]:
    rows = conn.execute(
        "SELECT column_name, is_nullable FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s",
        (table,),
    ).fetchall()
    return {name: is_nullable for name, is_nullable in rows}


def test_migration_0005_creates_platform_audit_log(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    assert "platform_audit_log" in _tables(pg_conn)


def test_platform_audit_log_platform_role_is_nullable(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    nullable = _nullable(pg_conn, "platform_audit_log")
    # The audited granted-set member read carries no platform role (ADR-0043 §4).
    assert nullable.get("platform_role") == "YES"
    assert nullable.get("agent_session") == "YES"
    # Identity/attribution columns are NOT NULL — a row without them is unaccountable.
    for col in ("principal", "tool", "scope", "args_digest"):
        assert nullable.get(col) == "NO", col


def test_platform_audit_log_accepts_null_platform_role_row(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO platform_audit_log (principal, tool, scope, args_digest) "
        "VALUES ('alice', 'accounting.report', 'granted-set:a,b', 'deadbeef')"
    )
    row = pg_conn.execute(
        "SELECT platform_role, agent_session FROM platform_audit_log WHERE principal = 'alice'"
    ).fetchone()
    assert row == (None, None)


def test_migration_0012_makes_audit_object_columns_nullable(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    nullable = _nullable(pg_conn, "audit_log")
    # Denial rows are object-agnostic (ADR-0062 §5), so the object columns relax to NULL.
    assert nullable.get("object_kind") == "YES"
    assert nullable.get("object_id") == "YES"
    assert nullable.get("reason") == "YES"
    # project stays NOT NULL — a member-over-reach denial always carries a resolvable one.
    assert nullable.get("project") == "NO"
    for col in ("principal", "tool", "transition", "args_digest"):
        assert nullable.get(col) == "NO", col


def test_migration_0012_check_rejects_non_denied_row_with_null_object(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO audit_log "
            "(principal, project, tool, transition, args_digest) "
            "VALUES ('alice', 'proj', 'systems.teardown', 'ready->torn_down', 'd')"
        )


def test_migration_0012_check_accepts_bare_denied_row_without_object(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO audit_log "
        "(principal, project, tool, transition, args_digest, reason) "
        "VALUES ('alice', 'proj', 'allocations.release', 'denied', 'd', 'over-reach')"
    )
    row = pg_conn.execute(
        "SELECT object_kind, object_id, reason FROM audit_log WHERE transition = 'denied'"
    ).fetchone()
    assert row == (None, None, "over-reach")


def test_migration_0012_check_accepts_destructive_gate_denied_row_with_object(
    pg_conn: psycopg.Connection,
) -> None:
    # The destructive gate's `{op}:denied` row carries its gated object → object-present
    # branch, no exemption; both denial kinds coexist under the one CHECK.
    migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO audit_log "
        "(principal, project, tool, object_kind, object_id, transition, args_digest) "
        "VALUES ('alice', 'proj', 'control.force_crash', 'systems', "
        "gen_random_uuid(), 'force_crash:denied', 'd')"
    )
    count = pg_conn.execute(
        "SELECT count(*) FROM audit_log WHERE transition = 'force_crash:denied'"
    ).fetchone()
    assert count is not None and count[0] == 1


def test_migration_0002_creates_accounting_tables(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    assert _tables(pg_conn) >= M1_TABLES


def test_seed_coefficient_row_present(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    row = pg_conn.execute(
        "SELECT coeff FROM cost_class_coefficients WHERE cost_class = 'local'"
    ).fetchone()
    assert row is not None and float(row[0]) == 1.0


def test_budgets_spent_kcu_defaults_to_zero(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    pg_conn.execute("INSERT INTO budgets (project, limit_kcu) VALUES ('p', 100)")
    row = pg_conn.execute("SELECT spent_kcu FROM budgets WHERE project = 'p'").fetchone()
    assert row is not None and float(row[0]) == 0.0


def test_idempotency_keys_primary_key_is_principal_key(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    rows = pg_conn.execute(
        """
        SELECT kcu.column_name
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name
        WHERE tc.constraint_type = 'PRIMARY KEY'
          AND tc.table_schema = 'public' AND tc.table_name = 'idempotency_keys'
        ORDER BY kcu.ordinal_position
        """
    ).fetchall()
    assert [r[0] for r in rows] == ["principal", "key"]


def test_idempotency_keys_dedup_same_principal_key(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO idempotency_keys (key, principal, project, kind, result) "
        "VALUES ('k1', 'alice', 'p', 'request', '{}'::jsonb)"
    )
    with pytest.raises(psycopg.errors.UniqueViolation):
        pg_conn.execute(
            "INSERT INTO idempotency_keys (key, principal, project, kind, result) "
            "VALUES ('k1', 'alice', 'p', 'request', '{}'::jsonb)"
        )


def test_idempotency_key_is_principal_scoped_not_global(pg_conn: psycopg.Connection) -> None:
    # The same client-chosen key under two principals must coexist (no cross-tenant
    # collision) — the reason the PK is (principal, key), not (key).
    migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO idempotency_keys (key, principal, project, kind, result) "
        "VALUES ('shared', 'alice', 'p', 'request', '{}'::jsonb)"
    )
    pg_conn.execute(
        "INSERT INTO idempotency_keys (key, principal, project, kind, result) "
        "VALUES ('shared', 'bob', 'p', 'request', '{}'::jsonb)"
    )
    row = pg_conn.execute("SELECT count(*) FROM idempotency_keys WHERE key = 'shared'").fetchone()
    assert row is not None and row[0] == 2


def test_ledger_event_type_check_and_indexes(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    indexed = _indexed_columns(pg_conn, "ledger")
    assert {"project", "allocation_id"} <= indexed
    res = pg_conn.execute(
        "INSERT INTO resources (kind, pool, cost_class, status, host_uri) "
        "VALUES ('local-libvirt', 'p', 'local', 'available', 'qemu:///system') RETURNING id"
    ).fetchone()
    assert res is not None
    alloc = pg_conn.execute(
        "INSERT INTO allocations (resource_id, state, principal, project) "
        "VALUES (%s, 'granted', 'alice', 'p') RETURNING id",
        (res[0],),
    ).fetchone()
    assert alloc is not None
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO ledger (project, allocation_id, resource_id, cost_class, "
            "event_type, kcu_delta) VALUES ('p', %s, %s, 'local', 'bogus', 1)",
            (alloc[0], res[0]),
        )


def test_allocations_gain_m1_size_and_billing_columns(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    cols = _columns(pg_conn, "allocations")
    assert cols.get("requested_vcpus") == "integer"
    assert cols.get("requested_memory_gb") == "integer"
    assert cols.get("active_started_at") == "timestamp with time zone"
    assert cols.get("active_ended_at") == "timestamp with time zone"


def test_migration_0045_adds_requested_pool_nullable(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    cols = _columns(pg_conn, "allocations")
    assert cols.get("requested_pool") == "text"
    assert _nullable(pg_conn, "allocations").get("requested_pool") == "YES"


def test_migration_0014_adds_pcie_claim_jsonb_default_empty(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    cols = _columns(pg_conn, "allocations")
    assert cols.get("pcie_claim") == "jsonb"
    # NOT NULL with a '[]' default: an allocation inserted without a claim reads as empty.
    assert _nullable(pg_conn, "allocations").get("pcie_claim") == "NO"
    res = pg_conn.execute(
        "INSERT INTO resources (kind, pool, cost_class, status, host_uri) "
        "VALUES ('local-libvirt', 'p', 'local', 'available', 'qemu:///system') RETURNING id"
    ).fetchone()
    assert res is not None
    row = pg_conn.execute(
        "INSERT INTO allocations (resource_id, state, principal, project) "
        "VALUES (%s, 'granted', 'alice', 'p') RETURNING pcie_claim",
        (res[0],),
    ).fetchone()
    assert row is not None and row[0] == []


def test_widened_state_checks_accept_new_values(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    res = pg_conn.execute(
        "INSERT INTO resources (kind, pool, cost_class, status, host_uri) "
        "VALUES ('local-libvirt', 'p', 'local', 'available', 'qemu:///system') RETURNING id"
    ).fetchone()
    assert res is not None
    alloc = pg_conn.execute(
        "INSERT INTO allocations (resource_id, state, principal, project) "
        "VALUES (%s, 'expired', 'alice', 'p') RETURNING id",
        (res[0],),
    ).fetchone()
    assert alloc is not None  # 'expired' accepted by the widened CHECK
    sysm = pg_conn.execute(
        "INSERT INTO systems (allocation_id, state, provisioning_profile, principal, project) "
        "VALUES (%s, 'reprovisioning', '{}'::jsonb, 'alice', 'p') RETURNING id",
        (alloc[0],),
    ).fetchone()
    assert sysm is not None  # 'reprovisioning' accepted by the widened CHECK


def test_advisory_lock_serializes_migrators(pg_conn: psycopg.Connection, postgres_url: str) -> None:
    """A second migrator blocks on the migration advisory lock until the first frees it."""
    with psycopg.connect(postgres_url) as holder:  # autocommit=False: holds the xact lock
        holder.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)",
            (migrate._LOCK_CLASS_MIGRATION, migrate._LOCK_OBJID),
        )
        pg_conn.execute("SET lock_timeout = '500ms'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            migrate.apply_migrations(pg_conn)
        holder.rollback()  # release the lock
    pg_conn.execute("SET lock_timeout = '0'")
    assert migrate.apply_migrations(pg_conn) == [
        "0001",
        "0002",
        "0003",
        "0004",
        "0005",
        "0006",
        "0007",
        "0008",
        "0009",
        "0010",
        "0011",
        "0012",
        "0013",
        "0014",
        "0015",
        "0016",
        "0017",
        "0018",
        "0019",
        "0020",
        "0021",
        "0022",
        "0023",
        "0024",
        "0025",
        "0026",
        "0027",
        "0028",
        "0029",
        "0030",
        "0031",
        "0032",
        "0033",
        "0034",
        "0035",
        "0036",
        "0037",
        "0038",
        "0039",
        "0040",
        "0041",
        "0042",
        "0043",
        "0044",
        "0045",
        "0046",
        "0047",
        "0048",
        "0049",
        "0050",
        "0051",
        "0052",
        "0053",
        "0054",
        "0055",
        "0056",
        "0057",
        "0058",
        "0059",
        "0060",
        "0061",
        "0062",
        "0063",
        "0064",
        "0065",
        "0066",
        "0067",
        "0068",
        "0069",
        "0070",
        "0071",
        "0072",
        "0074",
        "0075",
        "0076",
        "0077",
        "0078",
        "0079",
        "0080",
        "0081",
        "0082",
        "0083",
        "0084",
        "0085",
        "0086",
        "0087",
        "0089",
        "0090",
        "0091",
        "0092",
        "0093",
        "0094",
        "0095",
        "0096",
        "0097",
        "0098",
        "0099",
        "0100",
        "0101",
        "0102",
        "0103",
        "0104",
        "0105",
        "0106",
        "0107",
        "0108",
        "0109",
        "0110",
        "0111",
        "0112",
        "0113",
        "0114",
        "0115",
        "0116",
        "0117",
        "0118",
        "0119",
        "0120",
        "0121",
        "0122",
        "0123",
        "0124",
        "0125",
        "0126",
        "0127",
        "0128",
        "0130",
        "0131",
        "0132",
        "0133",
        "0134",
        "0135",
        "0136",
        "0137",
        "0138",
        "0140",
        "0142",
        "0143",
        "0144",
        "0145",
        "0146",
        "0147",
        "0148",
        "0149",
        "0150",
        "0151",
        "0152",
        "0153",
        "0154",
        "0155",
        "0156",
        "0157",
        "0158",
        "0159",
        "0160",
        "0161",
        "0162",
        "0163",
        "0164",
        "0165",
        "0166",
        "0167",
        "0168",
        "0169",
        "0170",
        "0171",
        "0172",
        "0175",
        "0176",
        "0177",
        "0178",
        "0179",
        "0180",
        "0181",
        "0182",
        "0183",
        "0184",
        "0185",
        "0186",
        "0187",
        "0188",
        "0189",
        "0190",
        "0191",
        "0193",
        "0194",
        "0195",
        "0196",
        "0197",
        "0198",
        "0199",
        "0200",
        "0201",
        "0202",
        "0203",
        "0204",
        "0205",
        "0206",
        "0207",
        "0208",
        "0209",
        "0210",
        "0211",
        "0212",
        "0213",
        "0214",
        "0215",
        "0216",
        "0217",
        "0218",
        "0219",
        "0220",
        "0221",
        "0222",
        "0223",
        "0224",
        "0225",
        "0226",
        "0227",
        "0228",
        "0229",
        "0230",
        "0231",
        "0232",
        "0233",
        "0234",
    ]


# Migration 0013 seeds these named shapes (ADR-0067); the resolver and reuse read them.
_SEED_SHAPES = {
    "small": (1, 1024, 10),
    "medium": (2, 4096, 20),
    "large": (4, 8192, 40),
    "max": (8, 16384, 80),
    "debug": (4, 8192, 60),  # migration 0061 (#985, ADR-0312)
}


def test_migration_0013_creates_system_shapes_table(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    cols = _columns(pg_conn, "system_shapes")
    assert cols.get("name") == "text"
    assert cols.get("vcpus") == "integer"
    assert cols.get("memory_mb") == "integer"
    assert cols.get("disk_gb") == "integer"
    assert cols.get("pcie_match") == "text"
    assert cols.get("updated_at") == "timestamp with time zone"


def test_system_shapes_name_is_primary_key(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    rows = pg_conn.execute(
        """
        SELECT kcu.column_name
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name
        WHERE tc.constraint_type = 'PRIMARY KEY'
          AND tc.table_schema = 'public' AND tc.table_name = 'system_shapes'
        """
    ).fetchall()
    assert [r[0] for r in rows] == ["name"]


def test_system_shapes_pcie_match_is_nullable(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    nullable = _nullable(pg_conn, "system_shapes")
    assert nullable.get("pcie_match") == "YES"
    for col in ("name", "vcpus", "memory_mb", "disk_gb", "updated_at"):
        assert nullable.get(col) == "NO", col


def test_migration_0013_seeds_all_shapes(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    rows = pg_conn.execute(
        "SELECT name, vcpus, memory_mb, disk_gb, pcie_match FROM system_shapes"
    ).fetchall()
    seeded = {r[0]: (r[1], r[2], r[3]) for r in rows}
    assert seeded == _SEED_SHAPES
    # Seeds carry no PCIe requirement (the matcher grammar lands later, ADR-0067).
    assert all(r[4] is None for r in rows)


def test_system_shapes_rejects_non_whole_gb_memory(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO system_shapes (name, vcpus, memory_mb, disk_gb) "
            "VALUES ('odd', 1, 1500, 10)"
        )


def test_system_shapes_accepts_whole_gb_memory(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO system_shapes (name, vcpus, memory_mb, disk_gb) VALUES ('whole', 2, 2048, 16)"
    )
    row = pg_conn.execute("SELECT memory_mb FROM system_shapes WHERE name = 'whole'").fetchone()
    assert row is not None and row[0] == 2048


def test_system_shapes_rejects_non_positive_sizes(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    for col, value in (("vcpus", 0), ("memory_mb", 0), ("disk_gb", 0)):
        sizes = {"vcpus": 1, "memory_mb": 1024, "disk_gb": 10}
        sizes[col] = value
        with pytest.raises(psycopg.errors.CheckViolation):
            pg_conn.execute(
                "INSERT INTO system_shapes (name, vcpus, memory_mb, disk_gb) "
                "VALUES (%s, %s, %s, %s)",
                (f"bad-{col}", sizes["vcpus"], sizes["memory_mb"], sizes["disk_gb"]),
            )


def test_system_shapes_updated_at_trigger_bumps_on_update(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    before = pg_conn.execute("SELECT updated_at FROM system_shapes WHERE name = 'small'").fetchone()
    assert before is not None
    pg_conn.execute("UPDATE system_shapes SET disk_gb = 11 WHERE name = 'small'")
    after = pg_conn.execute("SELECT updated_at FROM system_shapes WHERE name = 'small'").fetchone()
    assert after is not None and after[0] > before[0]


# Migration 0015 records the resolved-sizing snapshot identity (ADR-0067, #161): the nullable
# `shape` name label on allocations + systems, and `requested_disk_gb` on allocations.


def test_migration_0015_adds_shape_and_disk_columns(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    alloc_cols = _columns(pg_conn, "allocations")
    assert alloc_cols.get("shape") == "text"
    assert alloc_cols.get("requested_disk_gb") == "integer"
    assert _columns(pg_conn, "systems").get("shape") == "text"


def test_migration_0015_columns_are_nullable(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    assert _nullable(pg_conn, "allocations").get("shape") == "YES"
    assert _nullable(pg_conn, "allocations").get("requested_disk_gb") == "YES"
    assert _nullable(pg_conn, "systems").get("shape") == "YES"


def test_allocations_requested_disk_gb_rejects_non_positive(pg_conn: psycopg.Connection) -> None:
    # requested_disk_gb is a size snapshot; a present value must be > 0 (the snapshot can never
    # denote a zero-disk allocation, matching the selector's disk_gb gate).
    migrate.apply_migrations(pg_conn)
    resource_id = _seed_resource_row(pg_conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO allocations (id, principal, project, resource_id, state, "
            "requested_disk_gb) VALUES (gen_random_uuid(), 'p', 'proj', %s, 'granted', 0)",
            (resource_id,),
        )


def test_allocations_requested_disk_gb_accepts_null_and_positive(
    pg_conn: psycopg.Connection,
) -> None:
    # NULL is the legacy / no-snapshot value; a positive value is the new snapshot.
    migrate.apply_migrations(pg_conn)
    resource_id = _seed_resource_row(pg_conn)
    pg_conn.execute(
        "INSERT INTO allocations (id, principal, project, resource_id, state) "
        "VALUES (gen_random_uuid(), 'p', 'proj', %s, 'granted')",
        (resource_id,),
    )
    pg_conn.execute(
        "INSERT INTO allocations (id, principal, project, resource_id, state, requested_disk_gb) "
        "VALUES (gen_random_uuid(), 'p', 'proj', %s, 'granted', 20)",
        (resource_id,),
    )


def _seed_resource_row(conn: psycopg.Connection) -> str:
    row = conn.execute(
        "INSERT INTO resources (id, kind, capabilities, pool, cost_class, status, host_uri) "
        "VALUES (gen_random_uuid(), 'local-libvirt', '{}'::jsonb, 'local-libvirt', 'local', "
        "'available', 'qemu:///system') RETURNING id"
    ).fetchone()
    assert row is not None
    return str(row[0])


# Migration 0016 adds the pending-queue surface (ADR-0069, #164): the distinct
# max_pending_allocations quota column, a nullable resource_id guarded by a CHECK, the
# persisted request-input columns a queued row re-admits from, and the backlog partial index.


def test_migration_0016_adds_max_pending_allocations(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    cols = _columns(pg_conn, "quotas")
    assert cols.get("max_pending_allocations") == "integer"
    assert _nullable(pg_conn, "quotas").get("max_pending_allocations") == "NO"
    # Backfills existing rows to 0 — the queue is opt-out by default.
    pg_conn.execute(
        "INSERT INTO quotas (project, max_concurrent_allocations, max_concurrent_systems) "
        "VALUES ('p', 1, 1)"
    )
    row = pg_conn.execute(
        "SELECT max_pending_allocations FROM quotas WHERE project = 'p'"
    ).fetchone()
    assert row is not None and row[0] == 0


def test_migration_0016_makes_resource_id_nullable(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    assert _nullable(pg_conn, "allocations").get("resource_id") == "YES"


def test_allocations_null_resource_id_only_for_unplaced_states(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    # A queued `requested` row, a cancelled-queue `released` row, and a never-placed `failed`
    # row (a budget recheck terminate / queue_timeout, #165) may carry NULL — all are queued
    # rows that never held a host (ADR-0069).
    for never_placed in ("requested", "released", "failed"):
        pg_conn.execute(
            "INSERT INTO allocations (id, principal, project, resource_id, state) "
            "VALUES (gen_random_uuid(), 'p', 'proj', NULL, %s)",
            (never_placed,),
        )
    # An ever-placed state with a NULL resource_id is rejected by the CHECK.
    for placed in ("granted", "active", "releasing", "expired"):
        with pytest.raises(psycopg.errors.CheckViolation):
            pg_conn.execute(
                "INSERT INTO allocations (id, principal, project, resource_id, state) "
                "VALUES (gen_random_uuid(), 'p', 'proj', NULL, %s)",
                (placed,),
            )


def test_migration_0016_adds_request_input_columns(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    cols = _columns(pg_conn, "allocations")
    assert cols.get("requested_pcie_specs") == "jsonb"
    assert cols.get("requested_kind") == "text"
    assert cols.get("requested_resource_id") == "uuid"
    # requested_pcie_specs is NOT NULL defaulting to '[]' so a non-queued row reads as empty.
    assert _nullable(pg_conn, "allocations").get("requested_pcie_specs") == "NO"
    resource_id = _seed_resource_row(pg_conn)
    row = pg_conn.execute(
        "INSERT INTO allocations (id, principal, project, resource_id, state) "
        "VALUES (gen_random_uuid(), 'p', 'proj', %s, 'granted') RETURNING requested_pcie_specs",
        (resource_id,),
    ).fetchone()
    assert row is not None and row[0] == []


def test_migration_0016_adds_requested_backlog_index(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    row = pg_conn.execute(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_allocations_requested_created_at'"
    ).fetchone()
    assert row is not None
    definition = row[0]
    assert "created_at" in definition
    assert "requested" in definition  # partial index over the backlog only


# Migration 0030 authors all schema the systems.toml inventory design needs (ADR-0112):
# the managed_by ownership column on image_catalog/resources, image_catalog.volume
# with a relaxed image_object_present CHECK, resources stable-name + affinity + lease columns,
# and the load-bearing managed_by backfill.

_MANAGED_BY_TABLES = ("image_catalog", "resources")


def _insert_public_image(
    conn: psycopg.Connection,
    *,
    name: str,
    state: str,
    object_key: str | None,
    volume: str | None,
) -> None:
    """Insert a public image_catalog row (owner NULL) bypassing the engine, for CHECK tests."""
    conn.execute(
        "INSERT INTO image_catalog (provider, name, arch, format, root_device, "
        "visibility, state, object_key, volume) "
        "VALUES ('local-libvirt', %s, 'x86_64', 'qcow2', '/dev/vda', 'public', %s, %s, %s)",
        (name, state, object_key, volume),
    )


def test_migration_0030_adds_managed_by_to_every_reconciled_table(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    for table in _MANAGED_BY_TABLES:
        cols = _columns(pg_conn, table)
        assert cols.get("managed_by") == "text", table
        assert _nullable(pg_conn, table).get("managed_by") == "NO", table


def test_migration_0030_managed_by_check_rejects_unknown_value(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO resources (kind, pool, cost_class, status, host_uri, managed_by) "
            "VALUES ('local-libvirt', 'p', 'c', 'available', 'qemu:///system', 'bogus')"
        )


def test_migration_0030_adds_image_volume_column(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    assert _columns(pg_conn, "image_catalog").get("volume") == "text"
    assert _nullable(pg_conn, "image_catalog").get("volume") == "YES"


def test_migration_0030_relaxed_check_admits_volume_backed_registered_row(
    pg_conn: psycopg.Connection,
) -> None:
    # A staged image: registered with a provider volume and no S3 object_key.
    migrate.apply_migrations(pg_conn)
    _insert_public_image(
        pg_conn, name="staged", state="registered", object_key=None, volume="base.qcow2"
    )
    _insert_public_image(
        pg_conn, name="s3-img", state="registered", object_key="rootfs/i.qcow2", volume=None
    )
    row = pg_conn.execute(
        "SELECT volume, object_key FROM image_catalog WHERE name = 'staged'"
    ).fetchone()
    assert row == ("base.qcow2", None)


def test_migration_0030_relaxed_check_rejects_both_object_key_and_volume(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        _insert_public_image(pg_conn, name="both", state="registered", object_key="k", volume="v")


def test_migration_0030_relaxed_check_rejects_neither_object_key_nor_volume(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        _insert_public_image(
            pg_conn, name="neither", state="registered", object_key=None, volume=None
        )


def test_migration_0030_relaxed_check_rejects_defined_row_with_object_or_volume(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        _insert_public_image(pg_conn, name="def-key", state="defined", object_key="k", volume=None)
    with pytest.raises(psycopg.errors.CheckViolation):
        _insert_public_image(pg_conn, name="def-vol", state="defined", object_key=None, volume="v")


def test_migration_0030_defined_row_with_neither_is_admitted(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    _insert_public_image(pg_conn, name="seed", state="defined", object_key=None, volume=None)
    row = pg_conn.execute("SELECT state FROM image_catalog WHERE name = 'seed'").fetchone()
    assert row is not None and row[0] == "defined"


def test_migration_0031_rejects_unsupported_image_format(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO image_catalog (provider, name, arch, format, root_device, "
            "visibility, state, object_key) "
            "VALUES ('local-libvirt', 'raw', 'x86_64', 'raw', '/dev/vda', "
            "'public', 'registered', 'rootfs/raw.img')"
        )


def test_migration_0030_adds_resource_inventory_columns(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    cols = _columns(pg_conn, "resources")
    assert cols.get("name") == "text"
    assert cols.get("owner_project") == "text"
    assert cols.get("affinity_allowlist") == "ARRAY"
    assert cols.get("lease_expires_at") == "timestamp with time zone"
    nullable = _nullable(pg_conn, "resources")
    assert nullable.get("name") == "YES"
    assert nullable.get("owner_project") == "YES"
    assert nullable.get("lease_expires_at") == "YES"
    # affinity_allowlist is NOT NULL defaulting to '{}' so the affinity check reads empty.
    assert nullable.get("affinity_allowlist") == "NO"
    row = pg_conn.execute(
        "INSERT INTO resources (kind, pool, cost_class, status, host_uri) "
        "VALUES ('local-libvirt', 'p', 'c', 'available', 'qemu:///system') "
        "RETURNING affinity_allowlist"
    ).fetchone()
    assert row is not None and row[0] == []


def test_migration_0030_resource_name_unique_per_kind_when_present(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    pg_conn.execute(
        "INSERT INTO resources (kind, name, pool, cost_class, status, host_uri) "
        "VALUES ('local-libvirt', 'h1', 'p', 'c', 'available', 'qemu:///system')"
    )
    with pytest.raises(psycopg.errors.UniqueViolation):
        pg_conn.execute(
            "INSERT INTO resources (kind, name, pool, cost_class, status, host_uri) "
            "VALUES ('local-libvirt', 'h1', 'p', 'c', 'available', 'qemu:///s2')"
        )


def test_migration_0030_resource_name_index_is_partial_on_not_null(
    pg_conn: psycopg.Connection,
) -> None:
    # The unique index is partial (WHERE name IS NOT NULL): many NULL-name discovered rows
    # coexist without colliding; only declared names are uniqueness-constrained.
    migrate.apply_migrations(pg_conn)
    for _ in range(2):
        pg_conn.execute(
            "INSERT INTO resources (kind, pool, cost_class, status, host_uri) "
            "VALUES ('local-libvirt', 'p', 'c', 'available', 'qemu:///system')"
        )
    count = pg_conn.execute("SELECT count(*) FROM resources WHERE name IS NULL").fetchone()
    assert count is not None and count[0] == 2


def test_migration_0030_backfills_pre_existing_rows(pg_conn: psycopg.Connection) -> None:
    # Rows present BEFORE 0030 runs must be partitioned by the backfill UPDATEs, not left at the
    # 'runtime' column default: a pre-existing resource -> 'discovery' (first reconcile never
    # prunes a discovered host not yet in systems.toml); a seeded public image -> 'config'; a
    # project-private upload stays 'runtime' (else the first reconcile prunes user uploads).
    # Staging through 0029 first, then inserting, then applying 0030 exercises the real upgrade.
    _apply_through(pg_conn, "0029")
    pg_conn.execute(
        "INSERT INTO resources (kind, pool, cost_class, status, host_uri) "
        "VALUES ('local-libvirt', 'p', 'c', 'available', 'qemu:///system')"
    )
    pg_conn.execute(
        "INSERT INTO image_catalog (provider, name, arch, format, root_device, "
        "visibility, state, object_key) VALUES ('local-libvirt', 'pub', 'x86_64', "
        "'qcow2', '/dev/vda', 'public', 'registered', 'rootfs/pub.qcow2')"
    )
    pg_conn.execute(
        "INSERT INTO image_catalog (provider, name, arch, format, root_device, "
        "visibility, state, object_key, owner, expires_at) VALUES ('local-libvirt', "
        "'priv', 'x86_64', 'qcow2', '/dev/vda', 'private', 'registered', "
        "'rootfs/priv.qcow2', 'projX', now())"
    )
    migrate.apply_migrations(pg_conn)  # applies only the pending 0030
    res = pg_conn.execute(
        "SELECT managed_by FROM resources WHERE host_uri = 'qemu:///system'"
    ).fetchone()
    assert res is not None and res[0] == "discovery"
    pub = pg_conn.execute("SELECT managed_by FROM image_catalog WHERE name = 'pub'").fetchone()
    assert pub is not None and pub[0] == "config"
    priv = pg_conn.execute("SELECT managed_by FROM image_catalog WHERE name = 'priv'").fetchone()
    assert priv is not None and priv[0] == "runtime"


def test_migration_0066_adds_job_dispatch_lane(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    cols = _columns(pg_conn, "jobs")
    assert cols.get("dispatch_lane") == "text"
    nullable = _nullable(pg_conn, "jobs")
    assert nullable.get("dispatch_lane") == "NO"
    row = pg_conn.execute(
        "INSERT INTO jobs (kind, payload, state, max_attempts, authorizing, dedup_key) "
        "VALUES ('install', '{\"run_id\":\"00000000-0000-0000-0000-000000000001\"}', "
        '\'queued\', 3, \'{"principal":"p","project":"proj"}\', \'dk-lane\') '
        "RETURNING dispatch_lane"
    ).fetchone()
    assert row is not None and row[0] == "default"
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO jobs "
            "(kind, dispatch_lane, payload, state, max_attempts, authorizing, dedup_key) "
            "VALUES ('install', '', '{}', 'queued', 3, "
            '\'{"principal":"p","project":"proj"}\', \'dk-blank-lane\')'
        )


def test_migration_0067_adds_system_accel(pg_conn: psycopg.Connection) -> None:
    migrate.apply_migrations(pg_conn)
    cols = _columns(pg_conn, "systems")
    assert cols.get("accel") == "text"
    # Nullable, no default: a System minted without a resolved accelerator records NULL (ADR-0339).
    nullable = _nullable(pg_conn, "systems")
    assert nullable.get("accel") == "YES"


# Migration 0076 (ADR-0441, #1502): the advisory systems.investigation_id binding + the schema
# foundation (rootfs_cleanup_pending_at, the artifacts partial UNIQUE index, encoding columns) for
# investigation-scoped uploaded rootfs.


def _seed_system(conn: psycopg.Connection, *, investigation_id: str | None = None) -> str:
    """Insert a resource->allocation->system chain, optionally bound to an investigation."""
    resource_id = _seed_resource_row(conn)
    alloc = conn.execute(
        "INSERT INTO allocations (resource_id, state, principal, project) "
        "VALUES (%s, 'granted', 'alice', 'proj') RETURNING id",
        (resource_id,),
    ).fetchone()
    assert alloc is not None
    row = conn.execute(
        "INSERT INTO systems (allocation_id, state, provisioning_profile, principal, project, "
        "investigation_id) VALUES (%s, 'provisioning', '{}'::jsonb, 'alice', 'proj', %s) "
        "RETURNING id",
        (alloc[0], investigation_id),
    ).fetchone()
    assert row is not None
    return str(row[0])


def _seed_investigation(conn: psycopg.Connection) -> str:
    row = conn.execute(
        "INSERT INTO investigations (title, state, principal, project) "
        "VALUES ('t', 'open', 'alice', 'proj') RETURNING id"
    ).fetchone()
    assert row is not None
    return str(row[0])


def test_migration_0076_systems_investigation_id_is_nullable_and_indexed(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    cols = _columns(pg_conn, "systems")
    assert cols.get("investigation_id") == "uuid"
    assert _nullable(pg_conn, "systems").get("investigation_id") == "YES"
    assert "investigation_id" in _indexed_columns(pg_conn, "systems")
    # A NULL-investigation System (the classic allocation-only case) inserts unchanged.
    system_id = _seed_system(pg_conn)
    row = pg_conn.execute(
        "SELECT investigation_id FROM systems WHERE id = %s", (system_id,)
    ).fetchone()
    assert row == (None,)


def test_migration_0076_systems_investigation_id_accepts_bound_value(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    inv_id = _seed_investigation(pg_conn)
    system_id = _seed_system(pg_conn, investigation_id=inv_id)
    row = pg_conn.execute(
        "SELECT investigation_id FROM systems WHERE id = %s", (system_id,)
    ).fetchone()
    assert row is not None and str(row[0]) == inv_id


def test_migration_0076_systems_investigation_id_rejects_unknown_investigation(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        _seed_system(pg_conn, investigation_id="00000000-0000-0000-0000-000000000001")


def test_migration_0076_investigations_rootfs_cleanup_pending_at_is_nullable(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    cols = _columns(pg_conn, "investigations")
    assert cols.get("rootfs_cleanup_pending_at") == "timestamp with time zone"
    assert _nullable(pg_conn, "investigations").get("rootfs_cleanup_pending_at") == "YES"
    inv_id = _seed_investigation(pg_conn)
    row = pg_conn.execute(
        "SELECT rootfs_cleanup_pending_at FROM investigations WHERE id = %s", (inv_id,)
    ).fetchone()
    assert row == (None,)


def test_migration_0076_artifacts_object_key_unique_only_for_investigations(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    inv_id = _seed_investigation(pg_conn)
    pg_conn.execute(
        "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
        "retention_class) VALUES ('investigations', %s, 'dup-key', 'e1', 'sensitive', 'rootfs')",
        (inv_id,),
    )
    with pytest.raises(psycopg.errors.UniqueViolation):
        pg_conn.execute(
            "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
            "retention_class) VALUES ('investigations', %s, 'dup-key', 'e2', 'sensitive', "
            "'rootfs')",
            (inv_id,),
        )


def test_migration_0076_artifacts_partial_index_ignores_other_owner_kinds(
    pg_conn: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    through_0076 = [m for m in migrate.discover_migrations() if m.version <= "0076"]
    monkeypatch.setattr(migrate, "discover_migrations", lambda: through_0076)
    migrate.apply_migrations(pg_conn)
    system_id = _seed_system(pg_conn)
    # Two 'systems'-owned rows sharing an object_key are unaffected by the partial index.
    for etag in ("e1", "e2"):
        pg_conn.execute(
            "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
            "retention_class) VALUES ('systems', %s, 'shared-key', %s, 'sensitive', 'rootfs')",
            (system_id, etag),
        )
    count = pg_conn.execute(
        "SELECT count(*) FROM artifacts WHERE object_key = 'shared-key'"
    ).fetchone()
    assert count == (2,)


def test_migration_0076_artifacts_encoding_columns_are_nullable(
    pg_conn: psycopg.Connection,
) -> None:
    migrate.apply_migrations(pg_conn)
    cols = _columns(pg_conn, "artifacts")
    assert cols.get("encoding") == "text"
    assert cols.get("uncompressed_size") == "bigint"
    nullable = _nullable(pg_conn, "artifacts")
    assert nullable.get("encoding") == "YES"
    assert nullable.get("uncompressed_size") == "YES"
    system_id = _seed_system(pg_conn)
    row = pg_conn.execute(
        "INSERT INTO artifacts (owner_kind, owner_id, object_key, etag, sensitivity, "
        "retention_class) VALUES ('systems', %s, 'plain-key', 'e', 'sensitive', 'rootfs') "
        "RETURNING encoding, uncompressed_size",
        (system_id,),
    ).fetchone()
    assert row == (None, None)


def test_migration_0089_adds_image_size_bytes_not_null_default_zero(
    pg_conn: psycopg.Connection,
) -> None:
    # The column the per-project private-image quota sums (ADR-0520). NOT NULL so the aggregate
    # needs no per-row NULL branch, defaulting to 0 because a `defined` baseline has no object.
    migrate.apply_migrations(pg_conn)
    assert _columns(pg_conn, "image_catalog").get("size_bytes") == "bigint"
    assert _nullable(pg_conn, "image_catalog").get("size_bytes") == "NO"
    _insert_public_image(pg_conn, name="sized", state="defined", object_key=None, volume=None)
    row = pg_conn.execute("SELECT size_bytes FROM image_catalog WHERE name = 'sized'").fetchone()
    assert row is not None and row[0] == 0


def test_migration_0089_check_rejects_a_negative_size(pg_conn: psycopg.Connection) -> None:
    # A negative reservation would subtract from the project's usage, admitting an upload the cap
    # should deny. The CHECK makes that unrepresentable rather than a quota bug.
    migrate.apply_migrations(pg_conn)
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO image_catalog (provider, name, arch, format, root_device, "
            "visibility, state, object_key, size_bytes) VALUES ('local-libvirt', 'neg', "
            "'x86_64', 'qcow2', '/dev/vda', 'public', 'registered', 'rootfs/neg.qcow2', -1)"
        )


def test_migration_0089_leaves_pre_existing_rows_at_zero(pg_conn: psycopg.Connection) -> None:
    # The disclosed residual (ADR-0520 Consequences): a private row that pre-dates the migration
    # contributes 0 to its project's bytes total, because its size lives in the object store and
    # a migration cannot reach it. Pinned here so the residual is a recorded fact rather than a
    # surprise, and so a later backfill has a test to change.
    _apply_through(pg_conn, "0087")
    pg_conn.execute(
        "INSERT INTO image_catalog (provider, name, arch, format, root_device, "
        "visibility, state, object_key, owner, expires_at) VALUES ('local-libvirt', "
        "'legacy', 'x86_64', 'qcow2', '/dev/vda', 'private', 'registered', "
        "'rootfs/legacy.qcow2', 'projX', now())"
    )
    migrate.apply_migrations(pg_conn)  # applies only the pending 0089
    row = pg_conn.execute("SELECT size_bytes FROM image_catalog WHERE name = 'legacy'").fetchone()
    assert row is not None and row[0] == 0


def _apply_through(conn: psycopg.Connection, last_version: str) -> None:
    """Apply migrations up to and including last_version, recording each as the runner would.

    Exercises a real staged upgrade: a later ``apply_migrations`` then applies only the
    versions after ``last_version`` (so the backfill UPDATEs in 0030 run against rows that
    pre-date it, not against an empty table).
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version    text PRIMARY KEY,
            filename   text NOT NULL,
            checksum   text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    for m in migrate.discover_migrations():
        if m.version > last_version:
            break
        conn.execute(m.sql.encode())
        conn.execute(
            "INSERT INTO schema_migrations (version, filename, checksum) "
            "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (m.version, m.filename, m.checksum),
        )
