"""Registrar for the `runs.*` MCP tools."""

from __future__ import annotations

from typing import Annotated

from fastmcp import FastMCP
from psycopg_pool import AsyncConnectionPool
from pydantic import Field

from kdive.domain.capacity.state import RunState
from kdive.domain.cmdline import MAX_CMDLINE_EXTRA_LENGTH
from kdive.domain.external_provenance import PROVENANCE_FIELD_MAX_LEN
from kdive.domain.labels import LABEL_MAX_LEN
from kdive.domain.platform.arch_traits import default_crashkernel_summary
from kdive.mcp.auth import current_context
from kdive.mcp.responses import ToolResponse
from kdive.mcp.schema.tool_payloads import ToolPayload
from kdive.mcp.tools import _docmeta
from kdive.mcp.tools._common import DEFAULT_LIST_LIMIT as _DEFAULT_LIST_LIMIT
from kdive.mcp.tools._common import MAX_LIST_LIMIT as _MAX_LIST_LIMIT
from kdive.mcp.tools.external_boot.recovery_idempotency import MAX_RECOVERY_IDEMPOTENCY_KEY_BYTES
from kdive.mcp.tools.external_boot.recovery_requests import request_release as _request_release
from kdive.mcp.tools.lifecycle.runs.bind import RunBindRequest as _RunBindRequest
from kdive.mcp.tools.lifecycle.runs.bind import bind_run as _bind_run
from kdive.mcp.tools.lifecycle.runs.cancel import cancel_run as _cancel_run
from kdive.mcp.tools.lifecycle.runs.complete_build import (
    CompleteBuildHandlers as _CompleteBuildHandlers,
)
from kdive.mcp.tools.lifecycle.runs.create import (
    RunCreateRequest as _RunCreateRequest,
)
from kdive.mcp.tools.lifecycle.runs.create import (
    RunReuseRequirementInput as _RunReuseRequirementInput,
)
from kdive.mcp.tools.lifecycle.runs.create import create_run as _create_run
from kdive.mcp.tools.lifecycle.runs.list import RunsListRequest as _RunsListRequest
from kdive.mcp.tools.lifecycle.runs.list import list_runs as _list_runs
from kdive.mcp.tools.lifecycle.runs.metadata import OUTCOME_NOTE_MAX_LEN as _OUTCOME_NOTE_MAX_LEN
from kdive.mcp.tools.lifecycle.runs.metadata import set_run as _set_run
from kdive.mcp.tools.lifecycle.runs.steps import boot_run as _boot_run
from kdive.mcp.tools.lifecycle.runs.steps import install_run as _install_run
from kdive.mcp.tools.lifecycle.runs.view import get_run as _get_run
from kdive.mcp.tools.lifecycle.support._runtime_resolution import with_runtime_for_run_target_kind
from kdive.profiles.build import BuildProfile, dump_build_profile
from kdive.profiles.types import ExpectedBootFailureInput
from kdive.providers.core.resolver import ProviderResolver
from kdive.security.artifacts.artifact_search import MAX_PATTERN_CHARS, MAX_TERMS
from kdive.security.authz.rbac import Role
from kdive.security.secrets.secret_registry import SecretRegistry


class _RunsListPayload(ToolPayload):
    """Public payload for ``runs.list`` filters and pagination."""

    project: str | None = Field(
        default=None,
        description=(
            "Optional project to narrow within the caller's readable projects; an unreadable "
            "project returns an empty collection. Omitted lists all readable projects."
        ),
    )
    system_id: str | None = Field(default=None, description="Only Runs bound to this System id.")
    investigation_id: str | None = Field(
        default=None, description="Only Runs under this Investigation id."
    )
    state: RunState | None = Field(default=None, description="Only Runs in this build-phase state.")
    limit: int = Field(
        default=_DEFAULT_LIST_LIMIT,
        description=f"Maximum rows returned (capped at {_MAX_LIST_LIMIT}).",
    )
    cursor: str | None = Field(
        default=None, description="Opaque continuation cursor from a prior page's next_cursor."
    )

    def to_list_request(self) -> _RunsListRequest:
        """Convert the public MCP payload into the handler request record."""
        return _RunsListRequest(
            project=self.project,
            system_id=self.system_id,
            investigation_id=self.investigation_id,
            state=self.state,
            limit=self.limit,
            cursor=self.cursor,
        )


def register(
    app: FastMCP,
    pool: AsyncConnectionPool,
    *,
    resolver: ProviderResolver,
    secret_registry: SecretRegistry,
) -> None:
    """Register the `runs.*` tools on ``app``, bound to ``pool``."""
    _register_runs_get(app, pool, resolver, secret_registry)
    _register_runs_list(app, pool)
    _register_runs_create(app, pool, resolver)
    _register_runs_bind(app, pool)
    _register_runs_cancel(app, pool)
    _register_runs_set(app, pool)
    _register_runs_complete_build(app, pool, resolver)
    _register_runs_install(app, pool, resolver)
    _register_runs_boot(app, pool, resolver)
    _register_runs_release_external_boot(app, pool, resolver)


def _complete_build_handlers() -> _CompleteBuildHandlers:
    return _CompleteBuildHandlers()


def _register_runs_get(
    app: FastMCP,
    pool: AsyncConnectionPool,
    resolver: ProviderResolver,
    secret_registry: SecretRegistry,
) -> None:
    @app.tool(
        name="runs.get",
        annotations=_docmeta.read_only(),
        meta={"maturity": "implemented"},
    )
    async def runs_get(
        run_id: Annotated[str, Field(description="The Run to render.")],
        include_console_artifacts: Annotated[
            bool,
            Field(
                description=(
                    "Inline the Run-scoped console manifest under `data.console_artifacts`. "
                    "Defaults false: a status read stays token-cheap and the boot console "
                    "snapshot is always at `refs.console`. Set true only when you need the full "
                    "correlated console listing (boot snapshot plus rotating parts)."
                )
            ),
        ] = False,
    ) -> ToolResponse:
        """Return one run; `succeeded` means build done. `data.steps` has install/boot status.

        `data.required_cmdline` is the platform-required boot args; append extra kernel debug
        args (e.g. `dhash_entries=1`) with the `cmdline` field on
        `runs.complete_build`.

        `data.steps_outdated` appears when the saved steps no longer count, for example after a
        reprovision or an install by another Run. It has `reason`, `detail` and `next_actions`.

        Boot failure: a boot that fails to reach readiness recycles its `data.steps.boot` back to
        `pending` (it never reports a `failed` value), so do NOT poll `steps.boot=="succeeded"` to
        detect a failed boot — it would wait forever. The failure signal is `data.boot_readiness`:
        `{job_id, status:"failed", error_category, observed_crash_signature, detail}` on the
        surviving failed boot job. `observed_crash_signature` is the crash literal the readiness
        scan matched before the readiness marker (e.g. `"UBSAN:"`, `"Kernel panic"`), or null
        when none was recorded (a timeout, a guest that stopped cleanly, or a provider that does
        not scan). `detail` is one plain-language line telling "a crash signature was observed"
        apart from "no crash signature; the guest never became ready". If you
        declared an `expected_boot_failure` at `runs.create`, `data.boot_readiness` also carries
        `expected_crash_matched:false` on this path, and `detail` ends by naming your declared
        expectation — a matched crash instead succeeds the boot as `expected_crash_observed`, so a
        failed `boot_readiness` means your declared crash was NOT reproduced (look for an
        unrelated failure, not your declared signature). One exception: if the
        `failure_detail_reason` of that job is `crash_evidence_not_saved`, the crash did happen,
        but its console text could not be saved.

        Console evidence: each boot attempt saves its own console text. `refs.console` is that of
        the recorded boot and
        `data.console_access` names how to read it (`artifacts.get` windowed/paged, or
        `artifacts.get` with `find` for literal search). Both are present on a booted Run —
        including a
        readiness-failed boot, for which `refs.console` equals `refs.latest_console`, so one field
        works whether the boot succeeded or failed.
        `refs.latest_console` jumps straight to the **newest** console artifact correlated to this
        Run (the last text that a boot attempt saved, or the newest rotating part on a chatty
        Run) — read it the same way as `refs.console`. Use it to reach the latest console
        evidence without listing or the opt-in manifest.
        `data.console_artifacts` is the Run-scoped console manifest and is **opt-in**: it appears
        only when you pass `include_console_artifacts=true`. When requested it is an ordered,
        newest-first list of `{artifact_id, object_key, created_at}` for every console artifact
        correlated to this Run (the texts of the boot attempts plus the post-readiness rotating
        parts), read with `artifacts.get`. It is bounded: when more exist than the cap,
        `data.console_artifacts_total` is the full count and `data.console_artifacts_truncated` is
        true (the oldest entries are dropped; the boot console stays at `refs.console`). The key is
        absent when not requested or when the Run has no correlated console.

        Build provenance: `data.build_provenance` (present once the build succeeded with a
        caller-supplied claim, absent otherwise) records the agent's client-attested source. On
        the upload lane KDIVE never clones or verifies a source tree, so this is the caller's own
        freeform claim: `client_attested: true` with the `source_label`/`source_ref` passed to
        `runs.complete_build`. Compare it across runs to track which local source produced each
        build.

        Reusable external builds expose `data.build_ref` and their absolute ISO-8601 UTC retention
        deadline as `data.build_expires_at`; `data.server_time` is the database reference clock for
        that deadline. Pass the handle to `runs.create` only inside this Investigation; reuse never
        extends the deadline. At or after expiry, new/restaged install is rejected; recover by
        calling `runs.create` without `build_ref` and uploading a new external build.

        Liveness: `data.liveness` tells a healthy guest from one that livelocked **after** a ready
        boot — a case `boot_outcome=ready` and `control.watch_for_crash` (which sees no crash
        signature) both miss. It appears only on a ready-booted local-libvirt Run, and is
        `{state, console_storm, ssh_reachable, checked_at}`: `state` is `healthy`, `degraded`, or
        `unknown`; `console_storm` is true when the current console shows a runaway printk /
        OOM-retry storm (e.g. `callbacks suppressed`, `VM_FAULT_OOM`, `soft lockup`);
        `ssh_reachable` is the latest `systems.check_ssh_reachable` verdict (`null` until you have
        probed once — call it to refresh) and `checked_at` is when that probe ran (`null` when
        unprobed). `state` is `degraded` when the console storms or SSH is unreachable, so treat
        `degraded` as a wedged guest even while `status=succeeded`.
        """
        return await _get_run(
            pool,
            current_context(),
            run_id,
            resolver=resolver,
            secret_registry=secret_registry,
            include_console_artifacts=include_console_artifacts,
        )


def _register_runs_list(app: FastMCP, pool: AsyncConnectionPool) -> None:
    @app.tool(
        name="runs.list",
        annotations=_docmeta.read_only(),
        meta={"maturity": "implemented"},
    )
    async def runs_list(
        request: Annotated[
            _RunsListPayload | None,
            Field(description="Runs list filters and pagination request."),
        ] = None,
    ) -> ToolResponse:
        """List the caller's Runs, filterable by system/investigation/state. Requires viewer.

        Keyset-paginated: when ``data.truncated`` is true, pass ``data.next_cursor`` back as
        ``request.cursor`` for the next page.
        """
        return await _list_runs(
            pool,
            current_context(),
            (request or _RunsListPayload()).to_list_request(),
        )


def _register_runs_create(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="runs.create",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def runs_create(
        investigation_id: Annotated[str, Field(description="Investigation to attach the Run to.")],
        build_profile: Annotated[
            BuildProfile,
            Field(
                description=(
                    "Build profile for the Run's kernel: a thin document, e.g. "
                    "{'schema_version': 1} or {'schema_version': 1, 'arch': 'ppc64le'}. 'arch' "
                    "(default x86_64) is the target CPU architecture and selects the boot/vmlinuz "
                    "upload payload format (bzImage for x86_64, ELF vmlinux for ppc64le). The "
                    "kernel is built locally and uploaded, so no source tree or config is named "
                    "here. After runs.create, read "
                    "resource://kdive/contracts/external-build to learn the exact bytes to "
                    "produce and which CONFIG_* each debug feature needs, call "
                    "artifacts.create_run_upload to upload, then runs.complete_build "
                    "(where you may also record the optional "
                    "source_label/source_ref provenance of the tree you built from - an "
                    "unverified client claim, surfaced in runs.get data.build_provenance). Extra "
                    "kernel cmdline args (e.g. 'dhash_entries=1') are not set here: pass the "
                    "cmdline field to runs.complete_build. See "
                    "resource://kdive/docs/operating/external-build-upload.md for shaping an "
                    "upload."
                )
            ),
        ],
        system_id: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Ready System to bind now. Omit to create an unbound Run that targets "
                    "`target_kind` and is bound later with runs.bind."
                ),
            ),
        ] = None,
        target_kind: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Resource kind the Run builds for. Required when system_id is omitted; derived "
                    "from the System when system_id is set."
                ),
            ),
        ] = None,
        expected_boot_failure: Annotated[
            ExpectedBootFailureInput | None,
            Field(
                default=None,
                description=(
                    "Optional declared boot crash. Use a named preset for a maintained, version- "
                    "and arch-robust signature: {'kind':'panic'}, {'kind':'oops'}, "
                    "{'kind':'hung_task'}, or {'kind':'ubsan'} - a preset takes no 'pattern' and "
                    "expands to a canonical kernel console signature. For a custom signature use "
                    "{'kind':'console_crash','pattern':'Unable to handle kernel'}; a preset and a "
                    "custom 'pattern' are mutually exclusive. The pattern is matched as a "
                    "case-sensitive literal substring (not a regex), tested line-by-line against "
                    "the redacted console log; a single line containing the substring is a match. "
                    f"Use '|' to OR alternatives (e.g. 'Oops|Unable to handle kernel') - up to "
                    f"{MAX_TERMS} terms, {MAX_PATTERN_CHARS} characters total, each term "
                    "non-empty. A match makes the expected crash the Run's success outcome."
                ),
            ),
        ] = None,
        reuse_requirement: Annotated[
            _RunReuseRequirementInput | None,
            Field(default=None, description="Optional System reuse assertion payload."),
        ] = None,
        build_ref: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Reusable external build from this Investigation, in "
                    "<64 lowercase hex digest>.<lowercase UUID> format. Use data.build_ref from "
                    "runs.complete_build or runs.get. It must match target_kind and build_profile. "
                    "Retention is measured in days per generation and never refreshed by reuse; "
                    "data.expires_at is its absolute ISO-8601 UTC deadline and data.server_time is "
                    "the reference clock. At or after expiry, reuse and a new/restaged install are "
                    "rejected with build_ref_expired. Recover by calling runs.create without "
                    "build_ref, then artifacts.create_run_upload and runs.complete_build."
                ),
            ),
        ] = None,
        idempotency_key: Annotated[
            str | None,
            Field(
                default=None,
                description="Replay-safe key; a repeated key returns the prior envelope.",
            ),
        ] = None,
        label: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Optional human handle for this Run, echoed back as data.label in runs.get / "
                    "runs.list so you thread fewer bare UUIDs. Freeform and non-unique: "
                    f"1..{LABEL_MAX_LEN} printable characters (surrounding whitespace trimmed); "
                    "not a lookup key. Omit for no handle."
                ),
            ),
        ] = None,
    ) -> ToolResponse:
        """Create a run, bound to a system or unbound against a target_kind.

        Omit build_ref to create a new external upload: read
        resource://kdive/contracts/external-build, call artifacts.create_run_upload, then
        runs.complete_build. A same-Investigation compatible build_ref reuses validated artifacts;
        a bound Run proceeds to runs.install, while an unbound Run proceeds to runs.bind. Missing
        or malformed references report
        build_ref_not_found; target/profile mismatches report build_ref_incompatible; expiry
        reports build_ref_expired with data.expires_at and data.server_time and instructs you to
        retry runs.create without the reference. Retention is measured in days per generation;
        reuse does not refresh its absolute ISO-8601 UTC deadline. Upload and reuse have distinct
        next actions: a new upload proceeds through artifacts.create_run_upload and
        runs.complete_build, while a reused bound Run proceeds directly to runs.install.
        """
        return await _create_run(
            pool,
            current_context(),
            _RunCreateRequest(
                investigation_id=investigation_id,
                system_id=system_id,
                target_kind=target_kind,
                build_profile=dump_build_profile(build_profile),
                expected_boot_failure=expected_boot_failure,
                reuse_requirement=reuse_requirement,
                label=label,
                build_ref=build_ref,
            ),
            resolver=resolver,
            idempotency_key=idempotency_key,
        )


def _register_runs_bind(app: FastMCP, pool: AsyncConnectionPool) -> None:
    @app.tool(
        name="runs.bind",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def runs_bind(
        run_id: Annotated[str, Field(description="The unbound Run to attach a System to.")],
        system_id: Annotated[
            str,
            Field(
                description="Ready System (active Allocation) to bind. Its resource kind must "
                "equal the Run's target_kind; discover ready systems with systems.list and read "
                "each one's 'kind'."
            ),
        ],
        reuse_requirement: Annotated[
            _RunReuseRequirementInput | None,
            Field(
                description="Optional System reuse assertion payload with vcpus, memory_gb, "
                "disk_gb, and pcie fields. Omit to skip extra reuse matching."
            ),
        ] = None,
    ) -> ToolResponse:
        """Attach a ready system to an unbound run before install."""
        request = _RunBindRequest(
            run_id=run_id,
            system_id=system_id,
            reuse_requirement=reuse_requirement,
        )
        return await _bind_run(pool, current_context(), request)


def _register_runs_cancel(app: FastMCP, pool: AsyncConnectionPool) -> None:
    @app.tool(
        name="runs.cancel",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def runs_cancel(
        run_id: Annotated[str, Field(description="The non-terminal Run to cancel.")],
    ) -> ToolResponse:
        """Cancel a non-terminal run, freeing its system without a teardown. Refused with
        `conflict` while an uncleaned external-boot activation restricts that system — the
        denial names the activation and the action that clears it."""
        return await _cancel_run(pool, current_context(), run_id)


def _register_runs_set(app: FastMCP, pool: AsyncConnectionPool) -> None:
    @app.tool(
        name="runs.set",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def runs_set(
        run_id: Annotated[str, Field(description="The Run to annotate.")],
        outcome_note: Annotated[
            str,
            Field(
                description=(
                    "Optional post-hoc outcome note for this Run — a free-form verdict recorded "
                    "after the fact (e.g. 'UBSAN reproduced, not a panic', 'wrong fix applied', "
                    "'fix confirmed'), echoed back as data.outcome_note in runs.get / runs.list. "
                    "Unlike the write-once label (a create-time handle), this is editable at any "
                    "time, including on a terminal (succeeded/failed/canceled) Run — call runs.set "
                    "again to overwrite it. A blank value clears the note. "
                    f"At most {_OUTCOME_NOTE_MAX_LEN} characters."
                )
            ),
        ],
    ) -> ToolResponse:
        """Set or clear a Run's post-hoc outcome note, editable anytime after create.

        The outcome_note is a free-form verdict recorded once the Run's outcome is known — a
        separate field from the write-once label. It is editable at any time (including on a
        terminal Run); passing a blank value clears it. Readable afterward as data.outcome_note
        via runs.get and runs.list.
        """
        return await _set_run(pool, current_context(), run_id, outcome_note=outcome_note)


def _register_runs_complete_build(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    handlers = _complete_build_handlers()

    @app.tool(
        name="runs.complete_build",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def runs_complete_build(
        run_id: Annotated[str, Field(description="The external-build Run to finalize.")],
        cmdline: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Kernel debug args appended to the platform-required boot args "
                    "(e.g. 'dhash_entries=1'). Recorded in the build ledger and applied at boot. "
                    "This value is not fixed at build: to try a different cmdline (e.g. nokaslr, "
                    "loglevel=8, maxcpus=1) against the already-built kernel, pass cmdline to "
                    "runs.install with no rebuild — no build-upload cycle needed."
                    f" 1..{MAX_CMDLINE_EXTRA_LENGTH} printable characters; surrounding "
                    "whitespace is trimmed."
                ),
            ),
        ] = None,
        build_id: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "GNU build-id as hex (e.g. from `readelf -n vmlinux`); required iff a vmlinux "
                    "was uploaded. Case-insensitive."
                ),
            ),
        ] = None,
        source_label: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Optional unverified provenance: a freeform handle for the local source tree "
                    "that produced these uploaded artifacts (e.g. 'my-fix worktree'). Recorded as "
                    "a client claim in runs.get data.build_provenance with client_attested=true; "
                    "kdive does not clone, resolve, or verify it. "
                    f"1..{PROVENANCE_FIELD_MAX_LEN} printable characters; bound on the first "
                    "completion. Omit if unknown."
                ),
            ),
        ] = None,
        source_ref: Annotated[
            str | None,
            Field(
                default=None,
                description=(
                    "Optional unverified provenance: the ref/commit you claim produced these "
                    "artifacts (e.g. a git SHA or 'v6.9-rc1+patch'). Recorded as a client claim in "
                    "runs.get data.build_provenance with client_attested=true; treated as an "
                    "opaque label, never fetched. "
                    f"1..{PROVENANCE_FIELD_MAX_LEN} printable characters; bound on the first "
                    "completion. Omit if unknown."
                ),
            ),
        ] = None,
    ) -> ToolResponse:
        """Finalize an externally built Run: validate the uploaded artifacts, mark it succeeded.

        Success returns `data.build_ref`, the reusable same-Investigation handle, plus its absolute
        ISO-8601 UTC retention deadline in `data.expires_at` and the reference clock in
        `data.server_time`. Reuse it through `runs.create`; reuse does not refresh the deadline.

        The `kernel` tar's boot/vmlinuz member is validated against the Run's build-profile arch
        (declared at runs.create): a bzImage for x86_64, an ELF vmlinux for ppc64le. A payload that
        does not match the declared arch is rejected. See
        resource://kdive/contracts/external-build for the per-arch byte contract.

        An uploaded effective_config is checked, never refused: `data.missing_boot_config` names
        boot symbols the guest cannot mount its root without, and `data.rhel_guest_crash_config`
        names crash_capture_rhel_guest symbols a RHEL-family guest needs before kdump can write a
        vmcore. Its `guest_family` is `rhel` when the target System boots a RHEL-family catalog
        image, or `unknown` when kdive cannot tell the guest's OS (an unbound Run, or a rootfs
        that is not a registered catalog image); ignore an `unknown` one for a non-RHEL guest.
        With no effective_config uploaded you get `data.missing_effective_config` instead.

        Finalize before the `manifest_deadline` that `artifacts.create_run_upload` returned —
        chunked and single-PUT alike. A later call is rejected with
        `reason: "upload_window_expired"`, echoing that deadline and the server clock it is
        measured on; once the reaper has collected the lapsed window you get
        `reason: "no_upload_manifest"` instead. Both point back at
        `artifacts.create_run_upload`: re-mint, then finalize again. The object keys are derived
        from the Run and the artifact names, so a prompt re-mint of the same declaration reuses
        what you already uploaded — but the reaper deletes a lapsed window's uncommitted objects
        within a sweep, so assume you will have to re-upload unless the retry succeeds.

        A large bundle can take longer to validate than your client's request timeout. The
        finalize keeps running when your request times out: call `runs.complete_build` again for
        the same Run. A retry reaching this same server instance joins its running finalize
        and gets its answer, whatever its own arguments. Another instance may validate
        independently; publication still records one build. After a successful commit, the call
        returns the recorded result. If the earlier finalize failed, or this instance restarted,
        the call validates the upload again, which takes as long as the first attempt.

        Do not re-mint while a finalize is still running: re-minting replaces the window that
        finalize is validating, so it is rejected with `reason: "upload_window_replaced"`. Wait
        for the finalize to answer, then act on what it says.
        """
        ctx = current_context()
        return await with_runtime_for_run_target_kind(
            pool,
            resolver,
            ctx,
            run_id,
            lambda _runtime: handlers.complete_build(
                pool,
                ctx,
                run_id,
                build_id=build_id,
                cmdline=cmdline,
                source_label=source_label,
                source_ref=source_ref,
            ),
            required_role=Role.CONTRIBUTOR,
        )


def _register_runs_install(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="runs.install",
        annotations=_docmeta.mutating(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def runs_install(
        run_id: Annotated[str, Field(description="The Run whose built kernel to install.")],
        cmdline: Annotated[
            str | None,
            Field(
                description=(
                    "Kernel debug args applied against the already-built kernel — no rebuild "
                    "needed. Replaces any build-time extra args. These platform args are always "
                    "present and cannot be overridden: the platform serial console "
                    "(console=ttyS0 on x86, console=hvc0 on pseries), root=/dev/vda, plus "
                    f"crashkernel (kdump, per-arch default: {default_crashkernel_summary()}) or "
                    "nokaslr (gdbstub) per the System's capture "
                    "method. Passing a value different from the currently installed one re-stages "
                    "the boot; sweep boot-parameter variants (e.g. 'dhash_entries=1' then "
                    "'dhash_entries=2') by calling runs.install with a new value then runs.boot, "
                    "using a distinct (or no) idempotency_key each time. Omit to reuse the "
                    "build-time cmdline."
                    f" 1..{MAX_CMDLINE_EXTRA_LENGTH} printable characters; surrounding "
                    "whitespace is trimmed."
                )
            ),
        ] = None,
        crashkernel: Annotated[
            str | None,
            Field(
                description=(
                    "kdump crash-capture reservation size, replacing the platform per-arch "
                    f"default ({default_crashkernel_summary()}) in the crashkernel= token (e.g. "
                    "'1G' for a KASAN kernel or a large guest). Pass only the reservation "
                    "argument, not the whole token; a size or a kernel range is accepted. Applies "
                    "only to kdump-capture Systems — a value on a non-kdump System is rejected. "
                    "Each install fully specifies both cmdline and crashkernel: omitting either "
                    "reverts "
                    "that one to its default (cmdline to the build-time args, crashkernel to the "
                    "per-arch default), so on an already-installed Run, restate both to keep "
                    "them. The live value is reported by runs.get as data.installed_crashkernel."
                )
            ),
        ] = None,
        idempotency_key: Annotated[
            str | None,
            Field(description="Replay-safe key; a repeated key returns the prior envelope."),
        ] = None,
    ) -> ToolResponse:
        """Install a built run onto its system.

        Pass `cmdline` and/or `crashkernel` to iterate boot parameters against the built kernel
        without a rebuild; `runs.get` reports the live variant as `data.installed_cmdline` and
        `data.installed_crashkernel`.

        If the guest was replaced or another Run installed its kernel since, a repeat installs this
        Run again. After an install, boot, power action or SysRq command whose result is unknown,
        it is refused with `reason: "change_result_unknown"` until `systems.reprovision` has
        replaced the guest. After a debugger call whose result is unknown the reason is
        `debugger_result_unknown`, and `control.power` with `off` or `runs.boot` with `force=true`
        is a way out too.
        While the System has no guest, it is refused with `reason: "guest_not_ready"`; call it again
        when `systems.get` shows the System `ready`.

        While a worker installs or boots this Run, the call is refused with
        `reason: "step_in_progress"`. `data.job_id` names the job to wait for; if it is absent, the
        job has ended but its call has not, and `systems.get` shows what is missing. A canceled
        install can be requested again when it no longer holds the System.

        For a reusable build, a new or restaged install at or after `data.build_expires_at` fails
        with `reason: "build_ref_expired"`, `data.expires_at`, and `data.server_time`. Recover by
        calling `runs.create` without `build_ref`, then upload and complete a fresh external build.
        An unchanged already-installed variant remains an idempotent no-op after expiry.

        When the server routes Runs to an external-boot authority but the System's Resource does
        not route to it (no matching `authority_instance` or fixture `relocated_authority_instance`)
        or the System is recorded as owned by another authority, this call returns
        `configuration_error` with `reason: "authority_resource_route_mismatch"` or
        `"authority_system_binding_mismatch"` before any job or activation. End the System and
        provision a new one on a Resource that routes to the authority.
        """
        return await _install_run(
            pool,
            current_context(),
            run_id,
            cmdline=cmdline,
            crashkernel=crashkernel,
            resolver=resolver,
            idempotency_key=idempotency_key,
        )


def _register_runs_boot(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="runs.boot",
        annotations=_docmeta.mutating(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def runs_boot(
        run_id: Annotated[str, Field(description="The Run whose installed kernel to boot.")],
        force: Annotated[
            bool,
            Field(
                description=(
                    "Re-boot an already-booted Run. By default runs.boot is idempotent: a repeat "
                    "call on a Run whose boot already succeeded returns the prior job unchanged "
                    "(data.replayed=true) and does NOT re-boot. Set force=true to recycle the boot "
                    "and run a fresh boot of the same installed variant without a re-stage — use "
                    "this to reboot a wedged guest. A force call that reuses a prior "
                    "idempotency_key replays the stored envelope instead of re-booting; pass a "
                    "distinct (or no) idempotency_key to force a boot. Rejected with "
                    "configuration_error (step_in_progress) while a boot job is queued or running; "
                    "data.job_id names the job to wait for. If the job has ended but its call has "
                    "not, the reason is system_held, and systems.get shows what is missing."
                )
            ),
        ] = False,
        idempotency_key: Annotated[
            str | None,
            Field(description="Replay-safe key; a repeated key returns the prior envelope."),
        ] = None,
    ) -> ToolResponse:
        """Boot an installed run.

        To iterate boot parameters (e.g. `dhash_entries=1`), pass `cmdline` to `runs.install`
        against the built kernel — no rebuild — then boot here; `runs.boot` takes no cmdline. Extra
        args can also be bound at build via `runs.complete_build`.

        The response `data.replayed` is `true` when this call returned an existing job without
        enqueuing a fresh boot (an already-booted or in-flight Run), and `false` for a fresh or
        force-recycled boot. Absent `force`, a fresh boot of an already-booted Run needs a
        `runs.install` re-stage (a changed cmdline/crashkernel) or `force=true`.

        The last install in the System must be a succeeded one of this Run, in the current guest.
        Otherwise the call is refused, also with `force`, and `data.reason` and the suggested next
        action say what to do. See `data.steps_outdated` in `runs.get`.

        A boot holds its System until its result is saved. If the result cannot be found out, the
        job fails with `change_result_unknown` and is not repeated: call `systems.reprovision` or
        `systems.teardown`. After a debugger call whose result is unknown
        (`debugger_result_unknown`), a boot is allowed; a Run that is already booted needs `force`.
        A canceled boot can be requested again when it no longer holds the
        System, except a boot through an external-boot authority.

        Remote-libvirt external boot requires an initrd with the build. Without one, this call
        returns `configuration_error` before activation. Create a new Run without `build_ref`,
        upload a build with an initrd, then complete the build, install, and boot the new Run.

        When the server routes Runs to an external-boot authority but the System's Resource does
        not route to it (no matching `authority_instance` or fixture `relocated_authority_instance`)
        or the System is recorded as owned by another authority, this call returns
        `configuration_error` with `reason: "authority_resource_route_mismatch"` or
        `"authority_system_binding_mismatch"` before any job or activation. End the System and
        provision a new one on a Resource that routes to the authority.
        """
        return await _boot_run(
            pool,
            current_context(),
            run_id,
            force=force,
            idempotency_key=idempotency_key,
            resolver=resolver,
        )


def _register_runs_release_external_boot(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="runs.release_external_boot",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def runs_release_external_boot(
        run_id: Annotated[
            str, Field(description="The Run whose external-boot activation to release.")
        ],
        idempotency_key: Annotated[
            str | None,
            Field(
                max_length=MAX_RECOVERY_IDEMPOTENCY_KEY_BYTES,
                description=(
                    f"Optional replay key, bounded to {MAX_RECOVERY_IDEMPOTENCY_KEY_BYTES} "
                    "bytes encoded as UTF-8."
                ),
            ),
        ] = None,
    ) -> ToolResponse:
        """Enqueue release of this Run's external boot and return a durable `job_id`.

        Repeating the exact request returns the same job. Poll it with `jobs.wait`; successful
        release returns the System to ordinary use through the worker-owned recovery path.

        `data.recovery_readiness_deadline` is an absolute server-clock timestamp for this
        request's recovery job. For local libvirt it contains the configured console readiness
        window, scaled for TCG; other providers retain their own deadline. Once the deadline
        expires, the job fails instead of renewing the window. Inspect with `runs.get`, then
        submit a fresh `runs.release_external_boot` request with a new idempotency key if the
        activation still permits release; the same key replays the original job.

        Requires contributor on the Run's project. Only an `active` activation owned by this
        Run is admissible, and a release is refused while a job or a debug session still holds
        the System. A System stuck in `recovery_conflict` or `recovery_failed` is recovered
        with `systems.teardown` instead; `runs.get` reports the current state either way.

        In 0.6.0 new activations are refused on ppc64le; recovery stays available.
        """
        return await _request_release(
            pool,
            current_context(),
            run_id=run_id,
            resolver=resolver,
            idempotency_key=idempotency_key,
        )
