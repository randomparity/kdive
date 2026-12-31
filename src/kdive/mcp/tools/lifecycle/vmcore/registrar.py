"""FastMCP registration for the `vmcore.*` / `postmortem.*` tools (ADR-0031)."""

from __future__ import annotations

from typing import Annotated

from fastmcp import FastMCP
from psycopg_pool import AsyncConnectionPool
from pydantic import Field

from kdive.domain.capture import CaptureMethod
from kdive.mcp.auth import current_context
from kdive.mcp.responses import ToolResponse
from kdive.mcp.tools import _docmeta
from kdive.mcp.tools.lifecycle.vmcore.handlers import DEFAULT_CRASH_COMMANDS, VmcoreHandlers
from kdive.providers.core.resolver import ProviderResolver
from kdive.security.artifacts.crash_commands import CRASH_COMMAND_ALLOWLIST
from kdive.security.secrets.secret_registry import SecretRegistry

_ALLOWED_CRASH_VERBS = ", ".join(sorted(CRASH_COMMAND_ALLOWLIST))
_DEFAULT_CRASH_BATCH = ", ".join(DEFAULT_CRASH_COMMANDS)


def register(
    app: FastMCP,
    pool: AsyncConnectionPool,
    *,
    resolver: ProviderResolver,
    secret_registry: SecretRegistry,
) -> None:
    """Register the `vmcore.*` / `postmortem.*` tools on ``app``, bound to ``pool``."""
    handlers = VmcoreHandlers(resolver=resolver, secret_registry=secret_registry)

    @app.tool(
        name="vmcore.fetch",
        annotations=_docmeta.mutating(),
        meta={"maturity": "implemented"},
    )
    async def vmcore_fetch(
        run_id: Annotated[
            str,
            Field(
                description="The Run ID whose bound System is CRASHED; not a System or artifact ID."
            ),
        ],
        method: Annotated[
            CaptureMethod | None,
            Field(
                description=(
                    "Core-producing capture method (kdump/fadump/host_dump) listed in the "
                    "System's systems.get supported_capture_methods; fadump is refused on "
                    "x86_64. Omit to resolve the System profile's method; a profile with "
                    "no implicit core method requires an explicit one."
                )
            ),
        ] = None,
        idempotency_key: Annotated[
            str | None,
            Field(
                description=(
                    "Replay-safe key; repeats return the prior envelope "
                    "unless the vmcore has retired."
                )
            ),
        ] = None,
    ) -> ToolResponse:
        """Capture a core from a Run's bound CRASHED System. Requires contributor.

        Pass the Run ID, not a System or artifact ID. Check systems.get first: a watch verdict
        or console signature does not mark the System CRASHED. A non-CRASHED System is refused.
        Do not force another crash just to change state; preserve existing console evidence.
        An active external boot requires the owning Run; other activation states can refuse
        capture. The chosen core-producing method must be supported by the provider for this
        System's guest architecture (systems.get data.supported_capture_methods).

        Omitting method resolves it from the System profile; a profile with no supported core
        method needs an explicit choice. Kdump/fadump admission rejects known-negative kernel
        and rootfs capability evidence; uncertainty can pass and is not proof of readiness.
        Returns a capture_vmcore job handle: poll jobs.wait and require terminal success.
        The same Run/method reuses its job. A succeeded or unfinished job is returned as it is; a
        new idempotency key does not force recapture. A failed or canceled job is started again
        while the System is still CRASHED, so follow its failure guidance first. The restart is
        refused with reason system_held until the earlier call has ended. A repeated idempotency
        key returns its old answer. Another method is another job.

        A fresh capture's completed job exposes the redacted artifact ID in refs.result;
        runs.get exposes it as refs.vmcore for non-failed Runs. For failed Runs, use the job
        reference. artifacts.get reads redacted log evidence (local-libvirt extracts dmesg
        text, not a sanitized binary core). A replay may omit the reference if the redacted
        sibling is gone while the raw core remains.
        For analysis, pass the Run ID to postmortem.crash, which resolves the raw core itself.
        For raw download use artifacts.fetch_raw(run_id, asset="vmcore") (contributor, URL-only).
        A retired Run returns not_found with reason vmcore_retired and runs.get as recovery.
        Retirement rejects admission and replay, including an old idempotency key; a new capture
        cannot restore the retired evidence.

        0.6.0 switches `host_dump` and `fadump` off for ppc64le guests and remote-libvirt hosts
        (`capability_unsupported`)."""
        return await handlers.fetch_vmcore(
            pool,
            current_context(),
            run_id=run_id,
            method=method,
            idempotency_key=idempotency_key,
        )

    @app.tool(
        name="postmortem.crash",
        annotations=_docmeta.read_only(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def postmortem_crash_tool(
        run_id: Annotated[str, Field(description="The Run whose captured core to analyze.")],
        commands: Annotated[
            list[str] | None,
            Field(
                description=(
                    "crash(8) commands to run over the captured core. Omit to run the standard "
                    f"first-pass batch ({_DEFAULT_CRASH_BATCH}). "
                    "Each command's first token must be one of the read-only allowlisted verbs: "
                    f"{_ALLOWED_CRASH_VERBS}. Shell metacharacters (| > < ` $( ; &), a leading '!' "
                    "shell escape, and control characters are rejected; a rejected command returns "
                    "a configuration_error whose detail names the offending command."
                )
            ),
        ] = None,
    ) -> ToolResponse:
        """Analyze a Run's captured core with server-side crash(8). Requires contributor.

        Pass the Run ID, not the artifact ID returned by vmcore.fetch. Prerequisites are the
        captured raw core, recorded vmlinux debug information, and the Run's build ID. The
        provider checks the core's build ID against that record before running commands.
        Analysis runs in the MCP server process; missing crash/provider dependencies in that
        environment produce a typed failure. Installing them only in the worker is insufficient.

        Omit commands for the standard first-pass batch, or pass allowlisted commands; each
        command is validated before opening the core. This call returns directly, not as a job:
        data.transcript contains redacted output and data.truncated marks byte-capped output.
        Inspect the transcript for per-command errors even on success; use a narrower batch
        if truncated. Missing inputs report data.reason no_vmcore, no_debuginfo, or no_build.
        A declared early-boot console_crash with no core instead reports expected_console_crash
        and directs you to runs.get for console evidence. For drgn analysis of the same Run,
        use introspect.from_vmcore.

        Vmcore reads return data.vmcore_retention with server_time, policy_enabled, eligible_at,
        protected_until, retired_at and protection_reason. Timestamps are absolute UTC on the
        PostgreSQL reference clock, per Run raw/redacted pair. eligible_at is earliest possible
        reclamation, not a cleanup completion deadline; open Investigations remain protected.
        A retired authorized Run returns not_found with reason vmcore_retired; use runs.get.
        Only the object version recorded at capture is read. If it is gone, the call returns
        stale_handle with reason vmcore_version_gone; no other version is read in its place.
        Original retired bytes cannot be restored by recapture. Reads remain protected while
        their database session holds the Run lock; session loss returns infrastructure_failure
        and requires retrying the read.
        """
        return await handlers.postmortem_crash(
            pool, current_context(), run_id=run_id, commands=commands
        )
