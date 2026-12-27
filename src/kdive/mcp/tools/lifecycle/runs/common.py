"""Shared helpers for lifecycle run MCP tool lanes."""

from __future__ import annotations

from typing import cast
from uuid import UUID

from kdive.domain.capacity.state import RunState
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import ErrorCategory, suppressed_detail
from kdive.domain.lifecycle.crash_signatures import CONSOLE_CRASH_KIND
from kdive.domain.lifecycle.records import Run
from kdive.domain.lifecycle.run_steps import (
    BOOT_OUTCOME_EXPECTED_CRASH_OBSERVED,
    RUN_STEP_SUCCEEDED,
)
from kdive.domain.operations.jobs import Job
from kdive.mcp.responses import JsonValue, ToolResponse
from kdive.mcp.tools._common import job_envelope
from kdive.mcp.tools.lifecycle.vmcore.view import CONSOLE_CRASH_GUIDANCE
from kdive.services.artifacts.listing import ConsoleManifest
from kdive.services.runs import states as run_states
from kdive.services.runs.guest_kernel import GuestKernel
from kdive.services.runs.liveness import Liveness
from kdive.services.runs.steps import (
    READY_BOOT_OUTCOME,
    BootAttempt,
    StepProgress,
    ready_boot_outcome,
)

ALLOC_HOSTABLE = run_states.ALLOC_HOSTABLE
INVESTIGATION_OPEN_FOR_RUN = run_states.INVESTIGATION_OPEN_FOR_RUN
RUN_BUILD_TERMINAL = run_states.RUN_BUILD_TERMINAL
RUN_HOSTABLE = run_states.RUN_HOSTABLE
RUN_NON_TERMINAL = run_states.RUN_NON_TERMINAL
SYSTEM_GONE = run_states.SYSTEM_GONE

# A Run holds its System until terminal; at most one non-terminal Run per System.

# A failed Run with no linked job (e.g. a reconciler-driven failure on a torn-down System,
# ADR-0141) would otherwise surface only its `failure_category` with no actionable reason. Each
# diagnostic category the no-job path can carry maps to a fixed, resource-free reason so the
# failed Run is never bare (#516). Strings name the failing condition, not any project/host/id,
# so they carry no resource-existence signal. No-leak categories (ADR-0123) are absent here —
# they stay routed through the seam constant; `_NO_JOB_FALLBACK` covers any unmapped diagnostic
# category so the surface never regresses to category-only.
_NO_JOB_FALLBACK = "Run failed before a job recorded a reason"
_NO_JOB_DETAIL: dict[ErrorCategory, str] = {
    ErrorCategory.LEASE_EXPIRED: (
        "Run failed: its lease expired and the reconciler reclaimed the System"
    ),
    ErrorCategory.INFRASTRUCTURE_FAILURE: (
        "Run failed for an infrastructure reason with no job to record details"
    ),
    ErrorCategory.PROVISIONING_FAILURE: "Run failed while provisioning the System",
    ErrorCategory.ALLOCATION_DENIED: "Run failed: the System's allocation was reclaimed",
    ErrorCategory.QUEUE_TIMEOUT: "Run failed: it timed out waiting in the queue",
}


def no_job_failure_detail(category: ErrorCategory) -> str:
    """Return the fixed, resource-free reason for a failed Run with no linked job (#516).

    Args:
        category: The Run's `failure_category` (the default-applied one, never `None`).

    Returns:
        A specific reason for a mapped diagnostic category, else a generic fallback, so a
        failed Run is never surfaced as a bare category.
    """
    return _NO_JOB_DETAIL.get(category, _NO_JOB_FALLBACK)


def _run_recovery(run: Run) -> dict[str, JsonValue]:
    """Investigation link + redaction-safe build summary, on the Run row (#568).

    Carries the optional client `label` (ADR-0264, #867) so every Run read path — success,
    failed, and `runs.list` — echoes it; it is the caller's own validated input, surfaced
    verbatim like `investigations.title`. `outcome_note` (ADR-0415, #1386) is echoed the same
    way — the post-hoc verdict set via `runs.set`, `None` until one is recorded.
    """
    return {
        "investigation_id": str(run.investigation_id),
        "label": run.label,
        "outcome_note": run.outcome_note,
        "build_ref": run.build_ref,
        # Every Run is the external-upload lane (the agent builds locally and uploads).
        "build_source": "external",
    }


# The failing job's failure-context key carrying the build-log artifact id (ADR-0238); the worker
# writes it there from the build error's details, and the failed-Run envelope promotes it to
# ``refs["build-log"]``.
_BUILD_LOG_FAILURE_DETAIL = "failure_detail_build_log_artifact"

# The VIEWER-accessible read path for the REDACTED ``refs["console"]`` artifact (ADR-0226),
# surfaced as ``data["console_access"]`` so an agent learns it from the envelope, not out of
# band (#864, ADR-0262, ADR-0283, ADR-0462): both paths are ``artifacts.get`` — with ``find`` it
# jumps to a targeted match, without it it pages the full log (``next_offset`` until
# ``content_truncated`` is ``false``; ADR-0247's per-window cap means whole-log = paging). The
# ``search`` value spells the parameter rather than a second tool name, because the jump matcher
# is not separately callable. ``artifacts.fetch_raw`` is deliberately absent: it egresses only the
# ``vmcore``/``vmlinux`` ``RawAsset`` allow-list keyed by ``run_id``+``asset`` and is
# ``contributor``-gated, so it neither serves the console artifact nor is callable by a
# console-ref viewer. Copied per envelope so the shared constant stays immutable.
_CONSOLE_ACCESS_HINT: dict[str, str] = {
    "ref": "console",
    "search": "artifacts.get(find=...)",
    "full_text": "artifacts.get",
}


def _run_artifact_refs(
    run: Run,
    *,
    console_ref: str | None = None,
    latest_console_ref: str | None = None,
    build_log_ref: str | None = None,
    vmcore_ref: str | None = None,
) -> dict[str, str]:
    """The Run's object-store artifact keys, for the envelope ``refs`` slot.

    ``console_ref`` is the boot step's console evidence artifact id (ADR-0226), surfaced as
    ``console``; the REDACTED console artifact is read via ``artifacts.get`` (windowed and paged)
    or searched via ``artifacts.get`` with ``find``, and ``data["console_access"]`` names those
    paths (``_CONSOLE_ACCESS_HINT``, ADR-0262/0283) so the agent need not know it out of band. It is
    supplied only on the ``runs.get`` success path (which loads the boot step), and omitted when no
    boot step recorded evidence. ``latest_console_ref`` is the newest console artifact correlated
    to the Run (ADR-0374, #1238) — the boot snapshot or, on a chatty Run, the newest rotating part
    — surfaced as ``latest_console`` so an agent jumps to the newest console evidence without the
    opt-in manifest; read the same way as ``console`` and equal to it when only the boot snapshot
    exists. ``build_log_ref`` is the failed build's build-log artifact id (ADR-0238), surfaced as
    ``build-log`` on the failed-Run path; omitted when the build captured no log. ``vmcore_ref`` is
    the Run's redacted vmcore artifact id (ADR-0466), surfaced as ``vmcore`` so an agent holding
    only a ``run_id`` — no capture job id — still reaches the core with ``artifacts.get``; omitted
    until a capture succeeds.
    """
    refs: dict[str, str] = {}
    if run.kernel_ref:
        refs["kernel"] = run.kernel_ref
    if run.debuginfo_ref:
        refs["debuginfo"] = run.debuginfo_ref
    if console_ref is not None:
        refs["console"] = console_ref
    if latest_console_ref is not None:
        refs["latest_console"] = latest_console_ref
    if build_log_ref is not None:
        refs["build-log"] = build_log_ref
    if vmcore_ref is not None:
        refs["vmcore"] = vmcore_ref
    return refs


def _succeeded_next_step(
    run: Run, progress: StepProgress | None, kernel: GuestKernel | None
) -> list[str]:
    """Second action(s) for a `SUCCEEDED` Run, walking the real progression (ADR-0179).

    Keys the booted-run branch on the observed `boot_outcome` (from the boot step result),
    not the Run's create-time `expected_boot_failure`: a Run that expected a crash but booted
    normally is live-debuggable. On an `expected_crash_observed` boot the `postmortem.crash` /
    `vmcore.fetch` pair matches the failure `sessions_lifecycle.py` returns when the boot
    recorded no reachable stub. When it did record one, that file admits the gdbstub attach
    (ADR-0628), so this names `debug.start_session` instead — one envelope must not report an
    attachable stub in `available_capture` while steering the agent at `vmcore.fetch`, which
    always rejects on this outcome.

    If the saved steps no longer count, the call that ends that comes first. The later step is still
    offered while the guest runs what this Run booted.
    """
    if run.system_id is None:
        return ["runs.bind"]
    if kernel is not None and kernel.boot is not None and kernel.outdated() is not None:
        booted = progress is not None and progress.boot == RUN_STEP_SUCCEEDED
        later = _succeeded_next_step(run, progress, None) if booted else []
        return [*kernel.boot.next_actions, *(later if kernel.attach is None else [])]
    if progress is None or progress.install != RUN_STEP_SUCCEEDED:
        return ["runs.install"]
    if progress.boot != RUN_STEP_SUCCEEDED:
        return ["runs.boot"]
    if progress.boot_outcome == BOOT_OUTCOME_EXPECTED_CRASH_OBSERVED:
        if CaptureMethod.GDBSTUB.value in (progress.available_capture or []):
            return ["debug.start_session", "postmortem.crash"]
        return ["postmortem.crash", "vmcore.fetch"]
    return ["debug.start_session"]


def _boot_readiness_data(run: Run, boot_readiness: BootAttempt) -> dict[str, JsonValue]:
    """The failed-boot disclosure surfaced as ``data.boot_readiness`` (#750/#1384, ADR-0230/0413).

    The boot ``run_steps`` row is recycled on a terminal boot failure (ADR-0185), so ``steps.boot``
    reads ``pending``; this carries the surviving failed boot job (``status="failed"`` with its
    ``error_category``) as the failure signal an agent polls instead. When the Run declared an
    ``expected_boot_failure``, a *failed* boot means the declared crash was not reproduced — a match
    records ``expected_crash_observed`` and succeeds the boot step, so a surviving failed boot job
    cannot coexist with a match. ``expected_crash_matched`` is therefore ``False`` here, telling the
    agent to look for an unexpected failure rather than its declared signature (#1384).

    ``detail`` is one plain-language line built from the recorded ``observed_crash_signature``
    and ``error_category`` (#2691), so an agent can tell "a crash, but not the declared one" from
    "no crash signature; the guest never became ready" without reading the console. A null
    signature reads "not recorded", never "not observed": a provider that does not scan records
    nothing.
    """
    data = dict(boot_readiness.as_data())
    data["detail"] = _boot_failure_detail(run, boot_readiness)
    if run.expected_boot_failure is not None:
        data["expected_crash_matched"] = False
    return data


def _boot_failure_detail(run: Run, attempt: BootAttempt) -> str:
    signature = attempt.observed_crash_signature
    if signature is not None:
        detail = f"crash signature `{signature}` observed before the readiness marker"
    elif attempt.error_category is ErrorCategory.BOOT_TIMEOUT:
        detail = (
            "no crash signature was recorded before the readiness deadline; the guest did not "
            "become ready in the boot window"
        )
    elif attempt.error_category is ErrorCategory.READINESS_FAILURE:
        detail = (
            "no crash signature was recorded; the guest stopped or failed a run-readiness check "
            "before becoming ready"
        )
    else:
        detail = "no crash signature was recorded for this boot failure"
    declared = _declared_expectation(run)
    if declared is not None:
        detail += f"; the declared `{declared}` crash was not recorded as matched"
    return detail


def _declared_expectation(run: Run) -> str | None:
    """The preset name, or the literal for the custom ``console_crash`` lane."""
    expected = run.expected_boot_failure
    if expected is None:
        return None
    kind = expected.get("kind")
    value = expected.get("pattern") if kind == CONSOLE_CRASH_KIND else kind
    return value if isinstance(value, str) else None


def _run_step_data(
    run: Run,
    step_progress: StepProgress | None,
    kernel: GuestKernel | None,
    boot_readiness: BootAttempt | None,
) -> dict[str, JsonValue]:
    data: dict[str, JsonValue] = {}
    if step_progress is not None:
        data["steps"] = cast(JsonValue, step_progress.steps_map())
    if kernel is not None and (outdated := kernel.outdated()) is not None:
        # The steps stay as history, but the guest no longer holds this Run's kernel (#3942).
        data["steps_outdated"] = outdated
    if boot_readiness is not None:
        # The boot step row was deleted on terminal failure (ADR-0185), so `steps.boot` reads
        # `pending`; surface the surviving failed boot job as evidence (#750, ADR-0230). Only the
        # SUCCEEDED read path passes a non-None value, so this stays scoped to `runs.get`.
        data["boot_readiness"] = cast(JsonValue, _boot_readiness_data(run, boot_readiness))
    if (
        step_progress is not None
        and step_progress.boot_outcome == READY_BOOT_OUTCOME
        and run.target_kind is ResourceKind.LOCAL_LIBVIRT
    ):
        # The success-path symmetry to the failure side: name what defined boot success (the
        # kdive-ready console marker reached with no pre-marker crash) so the agent need not scrape
        # the console to trust the verdict (#837, ADR-0254). Gated on local-libvirt: remote-libvirt
        # confirms readiness by boot-id change (ADR-0082), not the console marker.
        data["boot_outcome"] = cast(JsonValue, ready_boot_outcome())
    return data


def _required_cmdline_data(required_cmdline: str | None) -> dict[str, JsonValue]:
    if required_cmdline is None:
        return {}
    # The platform-owned boot args (#748). Extra kernel debug args are set via runs.install.cmdline
    # (per-boot, no rebuild) or the runs.complete_build cmdline field (at build finalization).
    return {"required_cmdline": required_cmdline}


def _installed_variant_data(step_progress: StepProgress | None) -> dict[str, JsonValue]:
    """The applied install variant, for sweep read-back (ADR-0299 #988, ADR-0300 #989).

    Emitted whenever step progress exists (a built Run): ``installed_cmdline`` is the client extra
    the last install applied and ``installed_crashkernel`` is the kdump reservation it applied —
    each ``None`` before any install, or when the default was in force (no extra / default 256M).
    Both keys are omitted together on a Run with no progress (created/running/failed), so an absent
    key is never read as "nothing installed".
    """
    if step_progress is None:
        return {}
    return {
        "installed_cmdline": step_progress.installed_cmdline,
        "installed_crashkernel": step_progress.installed_crashkernel,
    }


def _expected_boot_failure_data(
    run: Run, step_progress: StepProgress | None
) -> dict[str, JsonValue]:
    if run.expected_boot_failure is None:
        return {}

    data: dict[str, JsonValue] = {
        "expected_boot_failure_detail": cast(JsonValue, run.expected_boot_failure)
    }
    kind = run.expected_boot_failure.get("kind")
    if isinstance(kind, str):
        data["expected_boot_failure"] = kind
    if step_progress is not None and step_progress.matched_line is not None:
        # The actual console line that matched the configured pattern (#840, ADR-0260), surfaced
        # alongside `expected_boot_failure_detail` so an agent can confirm the intended crash.
        data["expected_boot_failure_matched_line"] = step_progress.matched_line
    return data


def _capture_data(step_progress: StepProgress | None) -> dict[str, JsonValue]:
    if step_progress is None:
        return {}

    data: dict[str, JsonValue] = {}
    if step_progress.available_capture is not None:
        # The crash outcome's reachable-now capture methods, and the provisioned-but-inert ones,
        # so an agent learns which capture flags will not fire on this boot (#760, ADR-0239).
        data["available_capture"] = cast(JsonValue, step_progress.available_capture)
    if step_progress.inert_capture is not None:
        data["inert_capture"] = cast(JsonValue, step_progress.inert_capture)
        if step_progress.boot_outcome == BOOT_OUTCOME_EXPECTED_CRASH_OBSERVED:
            # Console-crash panic precedes kexec, so the vmcore tiers cannot fire by design
            # (#802). A gdbstub the boot probed and found answering is not covered by this: it
            # needs no capture kernel, and is reported in available_capture (ADR-0628). Reuse the
            # same wording as vmcore.fetch so the surfaces cannot drift.
            data["inert_capture_reason"] = CONSOLE_CRASH_GUIDANCE
    return data


def _build_provenance_data(
    build_provenance: dict[str, str | bool | list[str]] | None,
) -> dict[str, JsonValue]:
    if build_provenance is None:
        return {}
    # The build-step provenance recorded at write time (#778). Passed through verbatim:
    # userinfo-stripped at write time, and absent entirely when no provenance was recorded.
    return {"build_provenance": cast(JsonValue, build_provenance)}


def _console_access_data(console_ref: str | None) -> dict[str, JsonValue]:
    if console_ref is None:
        return {}
    return {"console_access": cast(JsonValue, dict(_CONSOLE_ACCESS_HINT))}


def _liveness_data(liveness: Liveness | None) -> dict[str, JsonValue]:
    """The Run's combined liveness verdict (ADR-0373, #1237), for the envelope ``data`` slot.

    Supplied only for a ready-booted local-libvirt Run (the read path gates it); omitted entirely
    otherwise, so an absent key is never read as a claim of health.
    """
    if liveness is None:
        return {}
    return {"liveness": cast(JsonValue, liveness.as_data())}


def _console_manifest_data(console_manifest: ConsoleManifest | None) -> dict[str, JsonValue]:
    """The Run-scoped console manifest (ADR-0279): the correlated console artifacts for this Run.

    ``console_artifacts`` is the newest-first list of ``{artifact_id, object_key, created_at}`` (the
    boot-evidence snapshot plus every attributed rotating part). When more correlated console
    artifacts exist than the bound, ``console_artifacts_total`` carries the full count and
    ``console_artifacts_truncated`` is ``True`` (the dropped entries are the oldest; the boot
    console stays reachable via ``refs.console``). Omitted entirely when the Run has none.
    """
    if console_manifest is None or not console_manifest.entries:
        return {}
    data: dict[str, JsonValue] = {
        "console_artifacts": cast(JsonValue, list(console_manifest.entries))
    }
    if console_manifest.total > len(console_manifest.entries):
        data["console_artifacts_total"] = console_manifest.total
        data["console_artifacts_truncated"] = True
    return data


def envelope_for_run(
    run: Run,
    *,
    required_cmdline: str | None = None,
    failing_job: Job | None = None,
    active_debug_session_ids: list[str] | None = None,
    step_progress: StepProgress | None = None,
    kernel: GuestKernel | None = None,
    boot_readiness: BootAttempt | None = None,
    build_provenance: dict[str, str | bool | list[str]] | None = None,
    console_manifest: ConsoleManifest | None = None,
    latest_console_ref: str | None = None,
    liveness: Liveness | None = None,
    vmcore_ref: str | None = None,
    build_expires_at: str | None = None,
    server_time: str | None = None,
) -> ToolResponse:
    """Render a Run; `failed` becomes a failure envelope carrying its `failure_category`.

    When the Run is `failed` and `failing_job` (the Run's `failing_job_id` job) is supplied,
    the envelope also surfaces the job's already-worker-redacted `failure_message` as `detail`
    and the `failing_job_id` in `data`, so the caller gets an actionable reason without
    out-of-band knowledge of the job id (ADR-0141). The `detail` is routed through
    `ToolResponse.failure`, so the no-leak seam (`suppressed_detail`, ADR-0123) governs it; no
    new redaction runs here — the worker already redacted `failure_context`.

    `active_debug_session_ids` (ADR-0176) lists the ids of `attach`/`live` debug sessions on
    this Run so a recovering agent can pivot from a known Run to a live session handle. The
    Run is already project-scoped before this is built, so the ids carry no cross-project
    signal. Surfaced only on a non-failed Run (a failed Run holds no live session).

    `kernel` (#3942) says whether the saved steps still count for the guest; if not, they are
    returned as history next to `data.steps_outdated`, which names the reason and the next call.

    `boot_readiness` (#750, ADR-0230) is the Run's terminally-failed boot job, surfaced as
    `data.boot_readiness` on the `SUCCEEDED` success path so a caller can distinguish a failed
    boot (whose `run_steps` row was deleted to `pending` by the ADR-0185 recycle) from a
    never-attempted one. The read path passes it only when the boot step is not yet succeeded.
    When the Run declared an `expected_boot_failure`, `data.boot_readiness.expected_crash_matched`
    is `False` on this path — a matched crash records `expected_crash_observed` and succeeds the
    boot step, so a surviving failed boot job means the declared crash was not reproduced (#1384,
    ADR-0413). When the boot step recycled its `console_evidence_artifact_id` but a correlated
    console survives (`latest_console_ref`), `refs.console` and `data.console_access` fall back to
    that surviving console so both work across success and failure rather than vanishing (#1384).

    `liveness` (#1237, ADR-0373) is the combined console-storm + SSH-reachability verdict,
    surfaced as `data.liveness` so an agent can tell a healthy guest from one that livelocked
    after a ready boot. The read path passes it only for a ready-booted local-libvirt Run.

    `latest_console_ref` (#1238, ADR-0374) is the newest console artifact id correlated to the Run,
    surfaced as `refs.latest_console` so an agent jumps straight to the newest console evidence
    without the opt-in manifest. The read path passes it for any non-failed Run that has one.

    `vmcore_ref` (#1591, ADR-0466) is the Run's redacted vmcore artifact id, surfaced as
    `refs.vmcore`. A capture job publishes the same id as its `refs.result`; this is the Run-keyed
    way back to it, so an agent that only holds a `run_id` — a resumed session, a handoff — is not
    stranded now that `vmcore.list` is gone. The read path passes it for any non-failed Run whose
    capture landed a redacted core.
    """
    if run.state is RunState.FAILED:
        category = run.failure_category or ErrorCategory.INFRASTRUCTURE_FAILURE
        return _failed_envelope(run, category, failing_job)

    if run.state in (RunState.CREATED, RunState.RUNNING):
        actions = ["runs.get", "runs.complete_build"]
    elif run.state is RunState.SUCCEEDED:
        # Build-succeeded; install/boot live in run_steps (ADR-0179). Walk the progression
        # and surface the per-step map so a caller need not infer it from Run.state.
        actions = ["runs.get", *_succeeded_next_step(run, step_progress, kernel)]
    else:  # CANCELED — terminal, nothing to advance.
        actions = ["runs.get"]

    console_ref = step_progress.console_evidence_artifact_id if step_progress is not None else None
    if console_ref is None and boot_readiness is not None and latest_console_ref is not None:
        # The boot step row (with its `console_evidence_artifact_id`) is recycled on a terminal boot
        # failure (ADR-0185), but the captured boot console survives in the artifacts table. Fall
        # back to that surviving correlated console so `refs.console` (and `data.console_access`)
        # work across success and failure — the same field an agent reads on a booted Run — instead
        # of vanishing on the failure path (#1384, ADR-0413). Scoped to a failed boot
        # (`boot_readiness` present); a pre-boot Run keeps no `refs.console`.
        console_ref = latest_console_ref
    data: dict[str, JsonValue] = {
        "project": run.project,
        "target_kind": run.target_kind.value,
        "system_id": str(run.system_id) if run.system_id is not None else None,
        "active_debug_session_ids": list(active_debug_session_ids or []),
        **_run_step_data(run, step_progress, kernel, boot_readiness),
        **_required_cmdline_data(required_cmdline),
        **_installed_variant_data(step_progress),
        **_expected_boot_failure_data(run, step_progress),
        **_capture_data(step_progress),
        **_build_provenance_data(build_provenance),
        **_run_recovery(run),
        **_console_access_data(console_ref),
        **_console_manifest_data(console_manifest),
        **_liveness_data(liveness),
    }
    if build_expires_at is not None:
        data["build_expires_at"] = build_expires_at
        if server_time is None:
            raise ValueError("server_time is required with build_expires_at")
        data["server_time"] = server_time
    return ToolResponse.success(
        str(run.id),
        run.state.value,
        suggested_next_actions=actions,
        refs=_run_artifact_refs(
            run,
            console_ref=console_ref,
            latest_console_ref=latest_console_ref,
            vmcore_ref=vmcore_ref,
        ),
        data=data,
    )


def _failed_envelope(run: Run, category: ErrorCategory, failing_job: Job | None) -> ToolResponse:
    """Build the `failed` Run envelope, surfacing the linked job's redacted reason (ADR-0141).

    The job-derived surface (`detail`, `failing_job_id`, and any `failure_detail_*` keys) is
    suppressed entirely for a no-leak category (ADR-0123): `ToolResponse.failure` already
    suppresses `detail`, but the `data` extras bypass that seam, so they are gated here on the
    same rule. `suppressed_detail(category, None) is not None` is true exactly for a suppressed
    category (it returns the fixed constant even when `raw` is `None`).

    When there is no linked job (a reconciler-driven failure on a torn-down System, ADR-0141),
    `detail` is derived from the category so the failed Run is never category-only (#516). That
    derived `detail` is still routed through `ToolResponse.failure`, so a no-leak category
    surfaces the seam constant, never the derived reason.
    """
    data: dict[str, JsonValue] = {"current_status": run.state.value, **_run_recovery(run)}
    detail: str | None = None
    build_log_ref: str | None = None
    no_leak = suppressed_detail(category, None) is not None
    if failing_job is not None and not no_leak:
        data["failing_job_id"] = str(failing_job.id)
        context = failing_job.failure_context
        message = context.get("failure_message")
        detail = message if isinstance(message, str) and message else None
        log_ref = context.get(_BUILD_LOG_FAILURE_DETAIL)
        build_log_ref = log_ref if isinstance(log_ref, str) and log_ref else None
        for key, value in context.items():
            if key.startswith("failure_detail_"):
                data[key] = value
    elif failing_job is None:
        detail = no_job_failure_detail(category)
    return ToolResponse.failure(
        str(run.id),
        category,
        detail=detail,
        refs=_run_artifact_refs(run, build_log_ref=build_log_ref),
        data=data,
    )


def run_job_envelope(job: Job, run_id: UUID, *, replayed: bool | None = None) -> ToolResponse:
    """Render a Run's step job as an envelope, optionally marking a replayed job.

    ``replayed`` is surfaced as ``data.replayed`` only when supplied (the boot path, #1063):
    ``True`` when a pre-existing job was returned unchanged (a settled boot deduped, or an
    in-flight boot deduped — no fresh boot enqueued), ``False`` for a fresh or recycled boot.
    Call sites that pass ``None`` (e.g. ``runs.install``) emit no ``replayed`` key.
    """
    envelope = job_envelope(job, "run_id", run_id)
    if replayed is None:
        return envelope
    return envelope.model_copy(update={"data": {**envelope.data, "replayed": replayed}})
