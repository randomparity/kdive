from __future__ import annotations

from dataclasses import replace

import pytest

from scripts.coverage_campaign.contract import digest
from scripts.coverage_campaign.evidence import Evidence, Outcome
from scripts.coverage_campaign.results import merge_and_render, qualify
from tests.scripts.coverage_support import DIGEST, NODE, complete_evidence


def test_complete_independent_evidence_qualifies() -> None:
    contract, bindings, results = complete_evidence()
    report = qualify(contract, bindings, results)
    assert report.passed
    assert {v.outcome for v in report.cells} == {
        Outcome.SUCCESS,
        Outcome.REJECTION,
        Outcome.UNSUPPORTED,
    }


@pytest.mark.parametrize(
    "mutation",
    [
        "missing",
        "skip",
        "blocked",
        "failed",
        "stale-image",
        "stale-kernel",
        "candidate",
        "matrix",
        "input-digest",
        "scenario",
        "node",
        "host-arch",
        "guest-arch",
        "accelerator",
        "terminal",
        "cleanup",
        "artifact",
        "role-missing",
        "input-missing",
        "duplicate",
        "unexpected",
        "known-defect",
        "missing-prerequisite",
        "invented-exemption",
        "rejection-substitution",
        "server",
        "worker",
        "reconciler",
        "authority",
    ],
)
def test_each_controlled_fault_turns_complete_qualification_red(mutation: str) -> None:
    contract, bindings, results = complete_evidence()
    assert qualify(contract, bindings, results).passed
    record = results[0].model_dump(mode="json")
    match mutation:
        case "missing":
            results.pop(0)
        case "skip" | "blocked" | "failed":
            record["outcome"] = {"skip": "not-run", "blocked": "blocked", "failed": "failure"}[
                mutation
            ]
        case "stale-image" | "stale-kernel":
            record["context"]["image_sha256" if mutation == "stale-image" else "kernel_sha256"] = (
                "d" * 64
            )
        case "candidate" | "matrix" | "input-digest":
            key = {
                "candidate": "candidate_sha",
                "matrix": "matrix_sha256",
                "input-digest": "input_sha256",
            }[mutation]
            record[key] = "d" * (40 if mutation == "candidate" else 64)
        case "scenario" | "node":
            record["scenario_id" if mutation == "scenario" else "node_id"] += "_different"
        case "host-arch" | "guest-arch":
            record["context"][mutation.replace("-", "_")] = "ppc64le"
        case "accelerator":
            record["context"]["accelerator"] = "tcg"
        case "terminal" | "cleanup":
            record["assertions"].pop(mutation)
        case "artifact":
            record["artifacts"] = []
        case "role-missing":
            record["deployed_roles"].pop("worker")
        case "input-missing":
            record["context"]["compiler_id"] = None
        case "duplicate":
            results.append(results[0])
        case "unexpected":
            results.append(results[0].model_copy(update={"cell_id": "unexpected"}))
        case "known-defect" | "missing-prerequisite":
            record["impediments"] = [mutation]
        case "invented-exemption":
            record["outcome"] = "unsupported"
        case "rejection-substitution":
            record["outcome"] = "rejection"
        case _:
            record["deployed_roles"][mutation] = "d" * 40
    if mutation != "missing":
        results[0] = Evidence.model_validate(record)
    report = qualify(contract, bindings, results)
    assert not report.passed, mutation
    assert len(report.cells) == len(contract.cells)


def test_pending_cell_cannot_be_qualified_by_fabricated_success() -> None:
    contract, bindings, results = complete_evidence()
    contract = replace(
        contract, cells=(replace(contract.cells[0], node_id=None), *contract.cells[1:])
    )
    report = qualify(contract, bindings, results)
    assert not report.passed
    assert report.cells[0].outcome is Outcome.NOT_RUN
    assert "pending-implementation" in report.cells[0].reasons


@pytest.mark.parametrize(
    "fault", ["empty", "missing-binding", "extra-binding", "matrix", "platform", "missing-input"]
)
def test_expected_set_and_independent_bindings_are_mandatory(fault: str) -> None:
    contract, bindings, results = complete_evidence()
    if fault == "empty":
        contract = replace(contract, cells=())
    elif fault == "missing-binding":
        bindings.cells.pop(results[0].cell_id)
    elif fault == "extra-binding":
        bindings.cells["unexpected"] = results[0].context
    elif fault == "matrix":
        bindings = bindings.model_copy(update={"matrix_sha256": "d" * 64})
    else:
        context = results[0].context.model_copy(
            update={
                "accelerator" if fault == "platform" else "compiler_id": "tcg"
                if fault == "platform"
                else None,
            }
        )
        bindings.cells[results[0].cell_id] = context
        results[0] = results[0].model_copy(
            update={"context": context, "input_sha256": digest(context)}
        )
    assert not qualify(contract, bindings, results).passed


@pytest.mark.parametrize("impediment", ["known-defect", "missing-prerequisite"])
def test_exemptions_and_rejections_cannot_hide_defects_or_absent_prerequisites(
    impediment: str,
) -> None:
    contract, bindings, results = complete_evidence()
    for index in (1, 2):
        changed = list(results)
        changed[index] = changed[index].model_copy(update={"impediments": [impediment]})
        assert not qualify(contract, bindings, changed).passed


def test_report_is_complete_stable_and_omits_untrusted_record_labels() -> None:
    contract, bindings, results = complete_evidence()
    results.append(results[0].model_copy(update={"cell_id": "private.internal"}))
    report = qualify(contract, bindings, results[1:])
    text = merge_and_render(report)
    assert "private.internal" not in text
    assert "unexpected-result" in text
    assert "not-run" in text
    assert all(c.id in text for c in contract.cells)
    assert text == merge_and_render(qualify(contract, bindings, list(reversed(results[1:]))))


@pytest.mark.parametrize(
    "operation,family,platform_field,valid,wrong",
    [
        ("image-smoke", "fedora", "guest_os", "fedora:43", "debian:13"),
        ("image-smoke", "fedora", "guest_os", "fedora:43", "fedora:44"),
        ("deep-lifecycle", "fedora", "guest_os", "fedora:44", "rocky:10"),
        ("host-install", "debian", "host_os", "ubuntu:26.04", "fedora:44"),
    ],
)
def test_both_input_files_cannot_redefine_the_required_platform_lane(
    operation: str,
    family: str,
    platform_field: str,
    valid: str,
    wrong: str,
) -> None:
    from scripts.coverage_campaign.contract import build_contract

    actual = build_contract()
    cell = next(
        c
        for c in actual.cells
        if c.operation == operation
        and c.family == family
        and c.guest_arch == "x86_64"
        and (c.image is None or c.image == "fedora-kdive-ready-43")
    )
    cell = replace(cell, node_id=NODE)
    contract = replace(actual, cells=(cell,))
    _, bindings, results = complete_evidence()
    for platform, should_pass in [(valid, True), (wrong, False)]:
        context = results[0].context.model_copy(update={platform_field: platform})
        inputs = bindings.model_copy(
            update={"matrix_sha256": contract.matrix_sha256, "cells": {cell.id: context}}
        )
        result = results[0].model_copy(
            update={
                "cell_id": cell.id,
                "scenario_id": cell.scenario_id,
                "matrix_sha256": contract.matrix_sha256,
                "context": context,
                "input_sha256": digest(context),
                "assertions": {key: DIGEST for key in cell.assertions},
            }
        )
        assert qualify(contract, inputs, [result]).passed is should_pass


def test_a_recorded_role_the_cell_does_not_require_is_still_judged() -> None:
    contract, bindings, results = complete_evidence()
    cells = tuple(replace(c, roles=("server", "worker", "reconciler")) for c in contract.cells)
    contract = replace(contract, cells=cells)
    assert qualify(contract, bindings, results).passed
    roles = {**results[0].deployed_roles, "authority": "d" * 40}
    results[0] = results[0].model_copy(update={"deployed_roles": roles})
    report = qualify(contract, bindings, results)
    assert "deployed-revision-mismatch" in report.cells[0].reasons


def test_a_cell_that_is_not_required_is_judged_only_with_evidence() -> None:
    contract, bindings, results = complete_evidence()
    extra = replace(contract.cells[0], id="not-required", required=False)
    wider = replace(contract, cells=(*contract.cells, extra))

    report = qualify(wider, bindings, results)

    assert report.passed
    assert "not-required" not in {verdict.cell.id for verdict in report.cells}
    # Submitted evidence is still judged: it cannot be dropped silently.
    stray = results[0].model_copy(update={"cell_id": "not-required"})
    judged = qualify(wider, bindings, [*results, stray])
    assert not judged.passed
    assert "not-required" in {verdict.cell.id for verdict in judged.cells}


def _with_context(update: dict[str, str | None], *, required: bool = True):
    """Complete evidence whose first cell ran, and was bound, in a changed context."""
    contract, bindings, results = complete_evidence()
    contract = replace(
        contract, cells=(replace(contract.cells[0], required=required), *contract.cells[1:])
    )
    context = results[0].context.model_copy(update=update)
    bindings.cells[results[0].cell_id] = context
    results[0] = results[0].model_copy(update={"context": context, "input_sha256": digest(context)})
    return contract, bindings, results


@pytest.mark.parametrize(
    "update",
    [
        {"host_os": "ubuntu:26.04"},
        {"host_os": "fedora:43"},
        {"guest_os": "rocky:10"},
        {"guest_os": "fedora:43"},
    ],
)
def test_a_required_cell_passes_only_on_fedora_44(update: dict[str, str | None]) -> None:
    report = qualify(*_with_context(update))
    assert not report.passed
    assert report.cells[0].reasons == ("release-os-mismatch",)


def test_a_cell_that_is_not_required_may_run_on_another_release() -> None:
    assert qualify(*_with_context({"host_os": "ubuntu:26.04"}, required=False)).passed


def test_a_required_cell_without_a_guest_needs_only_the_fedora_44_host() -> None:
    contract, bindings, results = _with_context({"guest_os": None, "guest_arch": None})
    contract = replace(
        contract, cells=(replace(contract.cells[0], guest_arch=None), *contract.cells[1:])
    )
    assert qualify(contract, bindings, results).passed
