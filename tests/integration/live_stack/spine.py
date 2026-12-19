"""Shared, provider-agnostic live-stack spine scaffolding (ADR-0042 §4/§5, ADR-0045/0046).

The local-libvirt spine (``test_live_stack.py``) and the remote-libvirt spine
(``test_remote_live_stack.py``) drive the same shape — allocate → … → release → teardown →
report — over the live MCP HTTP transport. The contract they share lives here so a fix to the
phase-naming, drain/state-polling, out-of-band DB seeding, or accounting-report assertions lands
in one place: the phase-naming contract (``phase`` / ``SpinePhaseError``), the envelope helpers
(``ok`` / ``scalar``), the async-drain helpers (``drain_job`` / ``await_system_state`` — both with
an overridable deadline so a longer phase can extend its budget), the per-project role-token
factory (``mint_role_token``), the out-of-band metering/capability seeders, and the audit / ledger
/ report helpers. Provider-specific pieces (the ``_provision_profile`` factories, the booted-spine
bodies, the owned-infra teardown check) stay in each spine's own module.

The line between the two runs through the profiles: a *provision* profile names its provider and
stays per-suite, while the *build* profile names only ``schema_version`` and ``arch``, so
``build_profile`` is shared here and guarded by ``test_build.py`` (#2511, ADR-0665).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Never
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import psycopg

from kdive.domain.accounting.cost import quantize_kcu
from kdive.kernel_config.parse import parse_kernel_config
from kdive.kernel_config.requirements import CRASH_CAPTURE, feature_requirement
from kdive.kernel_config.support import unmet_clauses
from kdive.mcp.dev_harness import LiveStackClient, OidcIssuer, mint_token
from kdive.mcp.resources.external_build_contract import EXTERNAL_BUILD_CONTRACT_URI
from kdive.mcp.responses import JsonValue, ToolResponse
from tests.mcp.json_data import data_str

# Above the 300s jobs.wait cap and the 30s reconciler interval; teardown is the slowest phase.
# This is the budget for a host with hardware acceleration, which is what every consumer of the
# default runs on. A driver whose phases are legitimately slower — the ppc64le ones under
# emulation (#2383, ADR-0636) — passes its own `deadline_s` instead of raising this. Raising the
# shared default would also bound the x86_64 KVM runners, where the extra budget buys nothing and
# delays every hung phase by the whole difference.
DRAIN_DEADLINE_S = 600.0
POLL_INTERVAL_S = 2.0

# A spine token is minted once and carried for the whole test, so it has to outlive every phase of
# the slowest driver. ``mint_token``'s 3600s default does not: on an emulated host #2383's bundle
# driver spent 2157s in provision alone and the token expired mid-boot, surfacing as a bare
# ``401 Unauthorized`` from the transport with no phase attribution. Deliberately not derived from
# DRAIN_DEADLINE_S, which bounds one phase — the ppc64le fadump driver ran 10292s end to end. A
# run that legitimately exhausts its phase budgets then still fails on the deadline that names
# which phase ran out, rather than on the credential.
TOKEN_LIFETIME_S = 8 * 60 * 60

# An allocation's disk request and its provision profile's disk_gb must agree exactly, or
# reconcile_profile_sizing rejects the mismatch before provision runs (#315/#656, ADR-0205).
# One source per spine keeps the allocate request and the profile factory from drifting apart.
REMOTE_ALLOCATION_DISK_GB = 10
LOCAL_ALLOCATION_DISK_GB = 10

_ARTIFACT_DIR_ENV = "KDIVE_ARTIFACT_DIR"

# The libvirt endpoint every live-stack consumer drives. `scripts/live-stack/lib.sh:21` sets this
# same name and default, and `stack-down.sh`, `stack-status.sh` and `lib.sh` all run
# `virsh -c "$KDIVE_LIBVIRT_URI"`. A phase that inspects a domain directly must agree with them: a
# host whose worker runs its own session daemon publishes that socket here, and `qemu:///system`
# still connects — it just sees none of the worker's domains, so the phase fails as if the stack
# had. #2383's native-POWER9 run lost its fadump and kdump capture verdicts to that mismatch.
_LIBVIRT_URI_ENV = "KDIVE_LIBVIRT_URI"
_DEFAULT_LIBVIRT_URI = "qemu:///system"
_PUBLISHED_LIBVIRT_URI = Path("/etc/kdive/live-worker-libvirt.env")


def _published_worker_libvirt_uri() -> str | None:
    """Read the fixed live worker's published endpoint, or ``None`` if it is not trustworthy.

    ``deploy/systemd/install-live-worker-lifecycle.sh`` installs this file as root-owned 0644
    holding exactly one ``KDIVE_LIBVIRT_URI=<uri>`` line. Parsed as data, never sourced, and
    guarded on the same metadata as ``scripts/live-stack/libvirt-uri.sh``: its content selects
    the socket a ``virsh`` subprocess connects to, so a file anyone could rewrite is not read.
    """
    try:
        info = _PUBLISHED_LIBVIRT_URI.lstat()
        if info.st_uid != 0 or info.st_gid != 0 or stat.S_IMODE(info.st_mode) != 0o644:
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        lines = [ln for ln in _PUBLISHED_LIBVIRT_URI.read_text(encoding="utf-8").splitlines() if ln]
    except OSError:
        return None
    if len(lines) != 1:
        return None
    name, separator, uri = lines[0].partition("=")
    return uri.strip() or None if name == _LIBVIRT_URI_ENV and separator else None


def worker_libvirt_uri() -> str:
    """Return the libvirt URI the worker drives, for a phase that inspects a domain directly.

    Mirrors the precedence ``examples/local-libvirt/env.sh`` already applies: an explicit
    ``KDIVE_LIBVIRT_URI`` wins, then the root-published fixed-live-worker endpoint, then the
    live-stack default. The published file matters because `lib.sh` sets the variable in the
    bring-up shell, not in the pytest process that runs hours later — so on a session-daemon host
    the fallback is what stands between a re-run and the failure this function exists to remove.
    """
    explicit = os.environ.get(_LIBVIRT_URI_ENV, "").strip()
    return explicit or _published_worker_libvirt_uri() or _DEFAULT_LIBVIRT_URI


def record_provision_evidence_target(target: Path, job_id: str, system_id: str) -> None:
    """Exclusively publish the hosted proof's exact provision job/System identity."""
    record = f"{UUID(job_id)}\t{UUID(system_id)}\n".encode()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(target, flags, 0o600)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(record)


# --- phase-failure naming contract (ADR-0042 §4, ADR-0045 §2) -------------------------------


_MAX_RENDERED_DATA_CHARS = 200  # a nested unmet/failure_context value must not run the line away


class SpinePhaseError(AssertionError):
    """A spine phase failed; carries the phase name so a failure says which step died.

    The rendered message includes ``error_category`` when the envelope carried one, plus the
    envelope's ``detail`` and structured ``data`` when present. Without those a failing phase
    reads only "error envelope (allocation_denied)", which names the category but not the fault
    — a category alone cannot distinguish "quota exhausted" from "capacity held by a stale row",
    and those have entirely different fixes; every diagnosis then costs a re-run with an ad-hoc
    probe to recover what the envelope already had in hand. ``data`` renders capped at
    ``_MAX_RENDERED_DATA_CHARS`` — some producers (e.g. a funding denial's ``unmet`` remedy list)
    nest lists/dicts, and an uncapped repr would grow the message without bound.
    """

    def __init__(
        self,
        phase: str,
        reason: str,
        *,
        error_category: str | None = None,
        detail: str | None = None,
        data: Mapping[str, JsonValue] | None = None,
    ) -> None:
        self.phase = phase
        self.reason = reason
        self.error_category = error_category
        self.detail = detail
        self.data = dict(data) if data else {}
        summary = f"{reason} ({error_category})" if error_category else reason
        if self.detail:
            summary = f"{summary}: {self.detail}"
        if self.data:
            rendered = ", ".join(f"{key}={value}" for key, value in self.data.items())
            if len(rendered) > _MAX_RENDERED_DATA_CHARS:
                rendered = f"{rendered[:_MAX_RENDERED_DATA_CHARS]}…"
            summary = f"{summary} [{rendered}]"
        super().__init__(f"phase {phase!r} failed: {summary}")


@asynccontextmanager
async def phase(name: str) -> AsyncGenerator[None]:
    """Run a phase; convert any failure into a ``SpinePhaseError`` naming the phase."""
    try:
        yield
    except SpinePhaseError:
        raise  # an inner phase already named itself; do not re-wrap
    except Exception as exc:  # noqa: BLE001 — deliberately broad: every failure names its phase
        raise SpinePhaseError(name, str(exc)) from exc


# --- envelope-assert helpers ----------------------------------------------------------------


def ok(envelope: ToolResponse, phase_name: str) -> ToolResponse:
    """Return the envelope if non-failure, else raise a SpinePhaseError naming the phase."""
    if envelope.status in {"error", "failed"}:
        raise SpinePhaseError(
            phase_name,
            f"{envelope.status} envelope",
            error_category=envelope.error_category,
            detail=envelope.detail,
            data=envelope.data,
        )
    return envelope


async def scalar(client: LiveStackClient, name: str, **args: object) -> ToolResponse:
    """Call a scalar tool and narrow the result to a single ``ToolResponse``."""
    env = await client.call_tool(name, **args)
    assert isinstance(env, ToolResponse), f"{name} returned a list, expected one envelope"
    return env


async def full_artifact_text(client: LiveStackClient, artifact_id: str, phase_name: str) -> str:
    """Fetch the full plaintext content of a redacted artifact across all byte windows."""
    chunks: list[str] = []
    byte_offset = 0
    while True:
        env = ok(
            await scalar(
                client,
                "artifacts.get",
                request={"artifact_id": artifact_id, "byte_offset": byte_offset},
            ),
            phase_name,
        )
        content = env.data.get("content")
        if isinstance(content, str) and content:
            chunks.append(content)
        if not bool(env.data.get("content_truncated", False)):
            break
        next_offset = env.data.get("next_offset")
        if next_offset is None:
            break
        byte_offset = int(str(next_offset))
    return "".join(chunks)


def console_part_ids(listing: ToolResponse) -> list[str]:
    """Return console-part artifact ids in the order supplied by ``artifacts.list``."""
    return [
        item.object_id for item in listing.items if "console-part-" in item.refs.get("object", "")
    ]


@dataclass
class ConsoleObservation:
    """Bounded redacted evidence for one opt-in force-crash console observation."""

    records: list[dict[str, object]] = field(default_factory=list)
    incomplete: str | None = None
    baseline: dict[tuple[int, int], ToolResponse] = field(default_factory=dict)
    used_bytes: int = 0
    inspected: set[str] = field(default_factory=set)
    expires_at: float = 0.0

    def fail(self, reason: str) -> Never:
        self.incomplete = reason
        raise SpinePhaseError("console-parts", f"incomplete console evidence: {reason}")

    async def call(self, client: LiveStackClient, name: str, **args: object) -> ToolResponse:
        remaining = self.expires_at - time.monotonic()
        if remaining <= 0:
            self.fail("deadline")
        try:
            async with asyncio.timeout(remaining):
                env = await scalar(client, name, **args)
        except TimeoutError:
            self.fail("deadline")
        record: dict[str, object] = {
            "tool": name,
            "id": env.object_id,
            "status": env.status,
            "object": env.refs.get("object"),
            "data": env.data,
            "error_category": env.error_category,
            "request": args.get("request", {"cursor": args.get("cursor")}),
            "items": [{"id": i.object_id, "object": i.refs.get("object")} for i in env.items],
        }
        content = env.data.get("content")
        if isinstance(content, str):
            record["content_sha256"] = hashlib.sha256(content.encode()).hexdigest()
        size = len(json.dumps(record, sort_keys=True, separators=(",", ":")).encode())
        if self.used_bytes + size > 16 * 1024 * 1024:
            self.fail("diagnostic_byte_bound")
        self.records.append(record)
        self.used_bytes += size
        if time.monotonic() >= self.expires_at:
            self.fail("deadline")
        if env.status in {"error", "failed"}:
            self.incomplete = "acquisition_failure"
        return ok(env, "console-parts")

    async def parts(
        self, client: LiveStackClient, system_id: str
    ) -> dict[tuple[int, int], ToolResponse]:
        result: dict[tuple[int, int], ToolResponse] = {}
        ids: set[str] = set()
        cursors: set[str] = set()
        cursor: str | None = None
        while True:
            args: dict[str, object] = {"system_id": system_id}
            if cursor is not None:
                args["cursor"] = cursor
            page = await self.call(client, "artifacts.list", **args)
            for item in page.items:
                key = item.refs.get("object", "")
                if "console-part-" not in key:
                    continue
                # Parts are keyed under the System's provider: local- or remote-libvirt.
                match = re.fullmatch(
                    rf"(?:local|remote-libvirt)/systems/{re.escape(system_id)}"
                    r"/console-part-(\d+)-(\d+)",
                    key,
                )
                if match is None:
                    self.fail("invalid_part_key")
                position = (int(match[1]), int(match[2]))
                if position in result or item.object_id in ids:
                    self.fail("duplicate_part")
                result[position] = item
                ids.add(item.object_id)
            if not page.data.get("truncated", False):
                return result
            following = page.data.get("next_cursor")
            if not isinstance(following, str) or not following or following in cursors:
                self.fail("invalid_list_continuation")
            cursors.add(following)
            cursor = following

    async def snapshot(self, client: LiveStackClient, system_id: str) -> set[str]:
        self.expires_at = time.monotonic() + 600.0
        self.baseline = await self.parts(client, system_id)
        if not self.baseline:
            self.fail("empty_baseline")
        return {item.object_id for item in self.baseline.values()}

    async def text(self, client: LiveStackClient, item: ToolResponse) -> str:
        if len(self.inspected) >= 128:
            self.fail("part_bound")
        self.inspected.add(item.object_id)
        chunks: list[str] = []
        offset = 0
        expected_size: int | None = None
        while True:
            env = await self.call(
                client,
                "artifacts.get",
                request={
                    "artifact_id": item.object_id,
                    "byte_offset": offset,
                },
            )
            if env.refs.get("object", item.refs.get("object")) != item.refs.get("object"):
                self.fail("changed_part_ref")
            content = env.data.get("content")
            if (
                not isinstance(content, str)
                or env.data.get("content_unavailable")
                or env.data.get("content_omitted")
            ):
                self.fail("unavailable_content")
            size = env.data.get("size_bytes")
            if (
                type(size) is not int
                or size < 0
                or "\ufffd" in content
                or (expected_size is not None and size != expected_size)
            ):
                self.fail("unverifiable_content_size")
            expected_size = size
            end = offset + len(content.encode("utf-8"))
            if end > size:
                self.fail("invalid_content_size")
            truncated = env.data.get("content_truncated", False)
            following = env.data.get("next_offset")
            if truncated:
                if type(following) is not int or following != end or not offset < end < size:
                    self.fail("invalid_content_continuation")
            elif end != size:
                self.fail("incomplete_terminal_content")
            chunks.append(content)
            if not truncated:
                return "".join(chunks)
            offset = end


async def poll_for_new_console_part(
    client: LiveStackClient,
    system_id: str,
    initial_ids: set[str],
    marker: str,
    *,
    deadline_s: float,
    interval_s: float,
    predicate: Callable[[str], bool] | None = None,
    observation: ConsoleObservation | None = None,
    include_partial_line: bool = False,
) -> tuple[str, str]:
    """Read a marker part or match a predicate over a bounded, contiguous stream.

    Predicates normally receive complete lines. Opt in to the unfinished final line only
    when the predicate can verify its own field boundaries.
    """
    if observation is None and predicate is None:
        deadline = time.monotonic() + deadline_s
        inspected_ids: set[str] = set()
        current_ids: list[str] = []
        while True:
            listing = ok(
                await scalar(client, "artifacts.list", system_id=system_id),
                "poll-parts",
            )
            current_ids = console_part_ids(listing)
            candidates = [
                artifact_id
                for artifact_id in current_ids
                if artifact_id not in initial_ids and artifact_id not in inspected_ids
            ]
            for artifact_id in candidates:
                text = await full_artifact_text(client, artifact_id, "read-new-part")
                inspected_ids.add(artifact_id)
                if marker in text:
                    return artifact_id, text
            if time.monotonic() >= deadline:
                raise SpinePhaseError(
                    "console-parts",
                    f"no marker-bearing console-part artifacts within {deadline_s:g}s "
                    f"(initial={len(initial_ids)}, current={len(current_ids)}, "
                    f"inspected={len(inspected_ids)})",
                )
            await asyncio.sleep(interval_s)
    observed = observation or ConsoleObservation()
    observed.expires_at = time.monotonic() + deadline_s
    strict = predicate is not None
    if strict and not observed.baseline:
        observed.fail("missing_baseline")
    baseline = max(observed.baseline) if observed.baseline else None
    stream = ""
    previous = baseline
    while True:
        parts = await observed.parts(client, system_id)
        if strict and baseline is not None and any(p[0] > baseline[0] for p in parts):
            observed.fail("generation_change")
        for position, item in sorted(parts.items()):
            if item.object_id in initial_ids or item.object_id in observed.inspected:
                continue
            if strict and baseline is not None:
                if position <= baseline:
                    continue
                if previous is not None and position != (previous[0], previous[1] + 1):
                    observed.fail("part_gap")
            text = await observed.text(client, item)
            stream = stream + text if strict else text
            previous = position
            candidate = stream
            if strict and not include_partial_line:
                candidate = stream[: stream.rfind("\n") + 1]
            if predicate(candidate) if predicate is not None else marker in candidate:
                if time.monotonic() >= observed.expires_at:
                    observed.fail("deadline")
                return item.object_id, stream
        remaining = observed.expires_at - time.monotonic()
        if remaining <= 0:
            observed.fail("deadline")
        await asyncio.sleep(min(interval_s, max(0.0, remaining)))


# --- async-drain helpers (ADR-0045 §2) ------------------------------------------------------


async def drain_job(
    client: LiveStackClient,
    phase_name: str,
    job_id: str,
    *,
    deadline_s: float = DRAIN_DEADLINE_S,
) -> ToolResponse:
    """Poll jobs.wait until the job succeeds; classify the three outcomes (ADR-0045 §2).

    ``deadline_s`` is overridable so a longer phase (the remote two-phase capture, which waits
    out a server-side readiness window) can extend the drain budget.
    """
    deadline = time.monotonic() + deadline_s
    while True:
        env = await client.call_tool("jobs.wait", job_id=job_id, timeout_s=60.0)
        assert isinstance(env, ToolResponse)
        if env.status == "succeeded":
            return env
        if env.status in {"failed", "canceled"}:
            raise SpinePhaseError(
                phase_name, f"job {env.status}", error_category=env.error_category
            )
        if time.monotonic() >= deadline:  # non-terminal return: a worker stall
            raise SpinePhaseError(phase_name, "drain_timeout")
        await asyncio.sleep(POLL_INTERVAL_S)


async def captured_vmcore_refs(
    client: LiveStackClient,
    phase_name: str,
    drained: ToolResponse,
    *,
    run_id: str,
) -> list[str]:
    """Resolve a drained capture job's published core reference to its refs (ADR-0466).

    Replaces the retired ``vmcore.list`` sweep. The terminal ``capture_vmcore`` job carries the
    redacted core's artifact id in ``refs.result``, and ``runs.get`` carries the same id as
    ``refs.vmcore``; both are read and required to agree, so the run-keyed lookup path an agent
    falls back to is proven live and not just in unit tests. ``artifacts.get`` then resolves the
    stored object key, keeping the caller's method-provenance and raw-leak assertions on real
    evidence rather than on an opaque id.

    Returns every ref value collected along the way, for the caller to assert over.
    """
    job_ref = drained.refs.get("result")
    if not job_ref:
        raise SpinePhaseError(phase_name, "capture job published no vmcore reference")
    run_env = ok(await scalar(client, "runs.get", run_id=run_id), phase_name)
    if run_env.refs.get("vmcore") != job_ref:
        raise SpinePhaseError(
            phase_name,
            f"runs.get refs.vmcore {run_env.refs.get('vmcore')!r} != job refs.result {job_ref!r}",
        )
    got = ok(await scalar(client, "artifacts.get", request={"artifact_id": job_ref}), phase_name)
    return [job_ref, *got.refs.values()]


def raw_vmcore_refs(refs: Iterable[str]) -> list[str]:
    """The refs exposing an UNREDACTED core object; empty when the egress property holds.

    A raw core is stored at ``.../vmcore-{method}`` and the redacted one at
    ``.../vmcore-{method}-redacted``, so the check is on the object PATH. A ref may be a bare
    object key or a presigned URL, and a presigned URL's query string is signing material, not
    part of the path — testing the whole string reports every correctly-redacted core as a leak,
    because ``…/vmcore-kdump-redacted?AWSAccessKeyId=…&Signature=…`` does not end with
    ``-redacted``. That false positive is what the first live run of these assertions hit
    (#1610): the redaction held, the check did not.
    """
    leaked: list[str] = []
    for ref in refs:
        path = urlsplit(ref).path or ref
        if "/vmcore-" in path and not path.endswith("-redacted"):
            leaked.append(ref)
    return leaked


# The credentials this stack is actually running with. boto3 reads the AWS pair straight from
# the environment, which is why it is not in kdive's own config catalogue.
_LIVE_SECRET_ENV = ("AWS_SECRET_ACCESS_KEY", "KDIVE_TEST_S3_SECRET_KEY")


def assert_no_live_secrets(text: str, what: str) -> None:
    """Assert ``text`` carries none of the secret values this stack is actually running with.

    A redaction assertion is only worth something if the secret it hunts for exists in the
    system under test. The check this replaces searched the postmortem report for the literal
    ``hunter2`` — a fixture value from unrelated unit tests, planted nowhere in the remote
    spine or its guest — so it passed however badly the report leaked (#1610).

    Raises when no live secret is set, rather than passing: a redaction check with nothing to
    look for proves nothing, and failing loudly is what stops it decaying back into a no-op.
    """
    live = {name: os.environ[name] for name in _LIVE_SECRET_ENV if os.environ.get(name)}
    if not live:
        raise AssertionError(
            f"none of {'/'.join(_LIVE_SECRET_ENV)} is set, so the redaction check on {what} "
            "would prove nothing; export the stack's object-store secret before running"
        )
    leaked = sorted(name for name, value in live.items() if value in text)
    assert not leaked, f"{what} leaked the value of {leaked}"


def assembled_console_refs(refs: Iterable[str], run_id: str) -> list[str]:
    """The refs naming the ASSEMBLED boot→crash console artifact for ``run_id``.

    Teardown-finalize stores the assembled console at ``.../console-{run_id}`` (ADR-0095). The
    same System also carries the still-open ``.../console`` stream and its
    ``.../console-part-N-NNNNNN`` chunks, and both of those exist whether or not the finalize
    ever ran — so a predicate that merely looks for "a console artifact" passes on a System
    whose collector never spanned the crash, which is the one thing the phase exists to prove.
    Matched on the object PATH, so a presigned URL's signing query cannot defeat the suffix.
    """
    suffix = f"/console-{run_id}"
    return [ref for ref in refs if (urlsplit(ref).path or ref).endswith(suffix)]


async def await_system_state(
    client: LiveStackClient,
    phase_name: str,
    system_id: str,
    target: str,
    *,
    deadline_s: float = DRAIN_DEADLINE_S,
) -> None:
    """Poll systems.get until the System reaches ``target`` state (or the deadline).

    Each DISTINCT observed status is logged once with its elapsed offset (#2056), so a red
    proof carries its own state timeline: "stuck in provisioning" vs "cycling between
    states" is readable straight from CI logs instead of costing a hand-instrumented re-run.
    """
    started = time.monotonic()
    deadline = started + deadline_s
    seen_status: str | None = None
    while True:
        env = await client.call_tool("systems.get", system_id=system_id)
        assert isinstance(env, ToolResponse)
        if env.status != seen_status:
            elapsed_s = round(time.monotonic() - started)
            print(f"{phase_name}: t+{elapsed_s}s {env.status}", file=sys.stderr, flush=True)
            seen_status = env.status
        if env.status == target:
            return
        if env.status in {"error", "failed"}:
            raise SpinePhaseError(
                phase_name, f"system {env.status}", error_category=env.error_category
            )
        if time.monotonic() >= deadline:
            raise SpinePhaseError(phase_name, f"system did not reach {target}")
        await asyncio.sleep(POLL_INTERVAL_S)


# --- external-build upload lane (ADR-0234; replaces the removed runs.build server lane) -----
#
# Both spines reach a bootable Run the same way: cut the combined ``kernel`` tar from a *built*
# tree, declare + PUT it through ``artifacts.create_run_upload``, then ``runs.complete_build``.
# ``runs.build`` was deleted with the server-build tables (schema 0062) — the local spine was
# migrated then, the remote spine was not, which is why the remote arm could never reach its
# capture assertions. Shared here so the next lane change lands in one place.

KERNEL_TREE_ENV = "KDIVE_KERNEL_SRC"


def build_profile(arch: str = "x86_64") -> dict[str, object]:
    """The Run build profile every spine sends to ``runs.create`` (upload-only lane, ADR-0048).

    The server-build lane was removed, so ``BuildProfile`` accepts only ``schema_version`` + the
    target ``arch`` (``extra="forbid"``); the kernel bytes now arrive via the external-upload lane
    below, not a server ``kernel_source_ref``/``config`` build.

    ``test_build.py`` guards the returned shape against the real validator.

    Args:
        arch: Target CPU architecture, one of ``SUPPORTED_ARCHES``. Defaults to ``x86_64``.

    Returns:
        The profile as a dict for the wire.
    """
    return {"schema_version": 1, "arch": arch}


def sha256_b64(path: Path) -> str:
    """The base64 SHA-256 the upload contract declares (S3 ``x-amz-checksum-sha256``)."""
    return base64.b64encode(hashlib.sha256(path.read_bytes()).digest()).decode()


async def put_presigned(item: ToolResponse, path: Path) -> None:
    """PUT ``path`` to a ``create_run_upload`` item's presigned URL + required headers."""
    url = item.refs["upload_url"]
    raw_headers = item.data.get("required_headers", {})
    headers = {k: str(v) for k, v in raw_headers.items()} if isinstance(raw_headers, dict) else {}
    async with httpx.AsyncClient(timeout=180.0) as http:
        resp = await http.put(url, content=path.read_bytes(), headers=headers)
        resp.raise_for_status()


def accepted_run_upload_names(contract: dict[str, object]) -> set[str]:
    """The ``run`` owner-kind's accepted names from the external-build contract resource."""
    upload_contracts = contract.get("upload_contracts", {})
    run_contract = upload_contracts.get("run", {}) if isinstance(upload_contracts, dict) else {}
    if isinstance(run_contract, dict):
        names = run_contract.get("accepted_names", [])
        return {n for n in names if isinstance(n, str)} if isinstance(names, list) else set()
    return set()


def elf_build_id(elf: Path) -> str:
    """The GNU build-id of ``elf`` as lowercase hex, via ``readelf -n``.

    ``runs.complete_build`` requires this whenever a ``vmlinux`` is uploaded — it is how the
    debug tier matches debuginfo to the running kernel, and a mismatched id is worse than none.

    Uses ``readelf`` rather than scanning for the note by hand: ``vmlinux`` embeds several
    ``GNU`` notes (the vDSO images carry their own build-ids), so a naive scan returns whichever
    it meets first — a wrong id that still looks well-formed. The module already shells out to
    ``make`` and ``tar``, so binutils is no new obligation for a kernel-building host.

    Raises:
        RuntimeError: If ``readelf`` reports no build-id for the file.
    """
    out = subprocess.run(
        ["readelf", "-n", str(elf)], check=True, capture_output=True, text=True
    ).stdout
    for line in out.splitlines():
        marker = "Build ID:"
        if marker in line:
            return line.split(marker, 1)[1].strip().lower()
    raise RuntimeError(f"no GNU build-id note in {elf}")


def boot_member_source(kernel_src: Path, arch: str) -> Path:
    """Resolve the tree-relative path of the file that becomes the tar's ``boot/vmlinuz``.

    The ``kernel-build-per-arch`` resource is the contract this must match:

    | ``arch``  | ``boot/vmlinuz`` must be                                        |
    |-----------|-----------------------------------------------------------------|
    | ``x86_64``| the bzImage, ``arch/x86/boot/bzImage`` (validator checks ``HdrS``|
    |           | magic at offset ``0x202``; a raw ``vmlinux`` ELF is rejected)    |
    | ``ppc64le``| ``vmlinux``; tar staging strips a scratch copy of this ELF     |

    Args:
        kernel_src: A *built* kernel tree.
        arch: The target arch (``x86_64`` / ``ppc64le``), NOT the build host's arch.

    Returns:
        The path relative to ``kernel_src`` of the boot member to tar.

    Raises:
        RuntimeError: If ``arch`` is unsupported, or the resolved file is not present.
    """
    # Raise rather than defaulting to x86_64: a new arch silently tarring a bzImage path that
    # does not exist would surface as an opaque tar failure, or worse as a validator rejection
    # far downstream. An unknown arch is a test-setup bug, so name it here.
    members = {"x86_64": Path("arch/x86/boot/bzImage"), "ppc64le": Path("vmlinux")}
    member = members.get(arch)
    if member is None:
        raise RuntimeError(f"no boot member mapping for arch {arch!r}; known: {sorted(members)}")
    if not (kernel_src / member).is_file():
        raise RuntimeError(
            f"no built {member} at {kernel_src / member}; build the kernel tree at {kernel_src} "
            f"for {arch} first"
        )
    return member


def check_spine_kernel_config(
    kernel_src: Path,
    arch: str,
    phase_name: str,
    *,
    require_kdump: bool = False,
    require_network: bool = False,
    require_live_debug: bool = False,
    require_initrd: bool = False,
    root_fs: str | None = None,
) -> bytes:
    """Reject a built tree that lacks the selected live proof's kernel features.

    ``require_initrd`` adds the support to unpack :func:`spine_initrd`'s gzip initramfs.
    """
    if arch not in {"x86_64", "ppc64le"}:
        raise SpinePhaseError(phase_name, f"unsupported kernel arch {arch!r}")
    if root_fs not in {None, "ext4", "xfs", "btrfs"}:
        raise SpinePhaseError(phase_name, f"unsupported guest root filesystem {root_fs!r}")
    config_path = kernel_src / ".config"
    try:
        config_bytes = config_path.read_bytes()
    except OSError as exc:
        raise SpinePhaseError(
            phase_name, f"could not read {config_path} ({type(exc).__name__})"
        ) from exc
    config = parse_kernel_config(config_bytes)
    missing: list[str] = [
        f"CONFIG_{symbol}=y"
        for symbol in ("VIRTIO_PCI", "VIRTIO_BLK")
        if not config.is_builtin(symbol)
    ]
    if arch == "ppc64le" or root_fs == "ext4":
        if not config.is_builtin("EXT4_FS"):
            missing.append("CONFIG_EXT4_FS=y")
    elif root_fs == "xfs":
        if not config.is_builtin("XFS_FS"):
            missing.append("CONFIG_XFS_FS=y")
    elif root_fs == "btrfs":
        if not config.is_builtin("BTRFS_FS"):
            missing.append("CONFIG_BTRFS_FS=y")
    elif not (config.is_builtin("EXT4_FS") or config.is_builtin("XFS_FS")):
        missing.append("CONFIG_EXT4_FS=y or CONFIG_XFS_FS=y")
    if require_initrd:
        missing.extend(
            f"CONFIG_{symbol}=y"
            for symbol in ("BLK_DEV_INITRD", "RD_GZIP")
            if not config.is_builtin(symbol)
        )
    if require_network and not config.is_enabled("VIRTIO_NET"):
        missing.append("CONFIG_VIRTIO_NET=y or =m")
    has_dwarf = config.is_builtin("DEBUG_INFO_DWARF4") or config.is_builtin("DEBUG_INFO_DWARF5")
    if require_live_debug and not has_dwarf:
        missing.append("CONFIG_DEBUG_INFO_DWARF4=y or CONFIG_DEBUG_INFO_DWARF5=y")
    if require_kdump:
        for clause in unmet_clauses(config, feature_requirement(CRASH_CAPTURE), arch=arch):
            missing.append(" or ".join(f"CONFIG_{symbol}" for symbol in sorted(clause.symbols)))
    if missing:
        raise SpinePhaseError(
            phase_name,
            f"KDIVE_KERNEL_SRC/.config lacks required spine settings: {', '.join(missing)}",
        )
    return config_bytes


def _host_tool_env() -> dict[str, str]:
    """The caller's environment minus anything a host build tool reads as configuration."""
    return {
        name: value
        for name, value in os.environ.items()
        if name in {"PATH", "HOME", "LANG", "LANGUAGE"} or name.startswith("LC_")
    }


# The remote root is ``root=UUID=<uuid> rootfstype=<fs>``; the kernel resolves a filesystem UUID
# only from initramfs userspace. The spine already requires the virtio and root-filesystem
# drivers built in, so the initrd carries userspace only (udev, blkid, systemd's switch-root).
_INITRD_DRACUT_MODULES = "base rootfs-block udev-rules systemd systemd-initrd dracut-systemd fs-lib"


def spine_initrd(kernel_src: Path, dest_dir: Path, phase_name: str) -> Path:
    """Build the userspace-only gzip initrd a remote external boot needs (#3323).

    dracut packs this host's userspace and runs unprivileged. It skips ``/etc/dracut.conf`` and
    ``/etc/dracut.conf.d``, but always sources the distro's ``/usr/lib/dracut/dracut.conf.d``,
    whose drop-ins can still add dracut modules or files. ``--no-kernel`` adds no kernel modules,
    so the initrd pairs with any kernel whose boot drivers are built in. Without root, dracut logs
    that ldconfig needs uid 0 and writes no ``ld.so.cache``; glibc's built-in search path still
    covers the distro library directories.
    """
    if shutil.which("dracut") is None:
        raise SpinePhaseError(phase_name, "dracut not on PATH; install the dracut package")
    release_file = kernel_src / "include/config/kernel.release"
    try:
        release = release_file.read_text().strip()
    except OSError as exc:
        raise SpinePhaseError(
            phase_name, f"could not read {release_file} ({type(exc).__name__})"
        ) from exc
    confdir = dest_dir / "dracut.conf.d"
    confdir.mkdir()
    initrd = dest_dir / "initrd"
    try:
        subprocess.run(
            [
                "dracut",
                "--conf",
                "/dev/null",
                "--confdir",
                str(confdir),
                "--no-kernel",
                "--no-hostonly",
                "--no-hostonly-cmdline",
                "--no-early-microcode",
                "--kver",
                release,
                "--modules",
                _INITRD_DRACUT_MODULES,
                "--gzip",
                "--force",
                "--tmpdir",
                str(dest_dir),
                str(initrd),
            ],
            check=True,
            env=_host_tool_env(),
        )
    except subprocess.CalledProcessError as exc:
        raise SpinePhaseError(phase_name, f"dracut exited {exc.returncode}") from exc
    return initrd


def combined_kernel_tar(kernel_src: Path, dest_dir: Path, *, arch: str = "x86_64") -> Path:
    """Cut the ADR-0234 combined ``kernel`` artifact from a built kernel tree.

    Reproduces the ``external-build-upload`` recipe: stage the module tree with
    ``make modules_install`` into ``dest_dir``, then tar the arch's boot member (renamed to
    ``boot/vmlinuz``, listed FIRST so ``lib/modules`` lands inside the validator's
    decompress-scan bound) plus ``lib/modules`` into one gzip tar, dropping the
    ``build``/``source`` back-symlinks.

    On ppc64le, strip the boot ELF into scratch space before archiving it. The build tree's
    unstripped ``vmlinux`` remains available for the separate debug upload.

    Args:
        kernel_src: A *built* kernel tree for ``arch``.
        dest_dir: A scratch directory to stage modules and write ``kernel.tar.gz`` into.
        arch: The target arch, passed through to :func:`boot_member_source`.

    Returns:
        The path to the combined ``kernel.tar.gz`` under ``dest_dir``.
    """
    member = boot_member_source(kernel_src, arch)
    boot_root = kernel_src
    if arch == "ppc64le":
        subprocess.run(
            ["strip", "-s", str(kernel_src / member), "-o", str(dest_dir / "vmlinuz")],
            check=True,
        )
        boot_root = dest_dir
        member = Path("vmlinuz")
    modstage = dest_dir / "modstage"
    make_arch = {"x86_64": "x86", "ppc64le": "powerpc"}[arch]
    subprocess.run(
        [
            "make",
            "-C",
            str(kernel_src),
            "modules_install",
            f"INSTALL_MOD_PATH={modstage}",
            f"ARCH={make_arch}",
            "INSTALL_MOD_STRIP=1",
        ],
        check=True,
        env=_host_tool_env(),
    )
    tar_path = dest_dir / "kernel.tar.gz"
    subprocess.run(
        [
            "tar",
            "-czf",
            str(tar_path),
            "--exclude=*/build",
            "--exclude=*/source",
            f"--transform=s|^{member}$|boot/vmlinuz|",
            "-C",
            str(boot_root),
            str(member),
            "-C",
            str(modstage),
            "lib/modules",
        ],
        check=True,
    )
    return tar_path


def _prebuilt_power_kernel(
    bundle: Path, kernel_src: Path, scratch: Path, phase_name: str, *, with_initrd: bool
) -> Path:
    """Bind a native-produced POWER bundle to the controller's unstripped build tree."""
    kernel_tar = bundle / "kernel.tar.gz"
    try:
        if kernel_tar.stat().st_size == 0:
            raise ValueError("kernel.tar.gz is empty")
        if with_initrd:
            with (bundle / "initrd.img").open("rb") as initrd:
                if initrd.read(2) != b"\x1f\x8b":
                    raise ValueError("initrd.img must be nonempty gzip")
        release = (kernel_src / "include/config/kernel.release").read_text().strip()
        with tarfile.open(kernel_tar, "r:gz") as archive:
            members = archive.getmembers()
            boots = [m for m in members if m.name.removeprefix("./") == "boot/vmlinuz"]
            if len(boots) != 1 or not boots[0].isfile():
                raise ValueError("expected one regular boot/vmlinuz")
            releases = {
                m.name.removeprefix("./").split("/")[2]
                for m in members
                if m.name.removeprefix("./").startswith("lib/modules/")
                and len(m.name.removeprefix("./").split("/")) >= 3
            }
            if not release or releases != {release}:
                raise ValueError("module release does not match kernel.release")
            boot = scratch / "prebuilt-vmlinuz"
            source = archive.extractfile(boots[0])
            assert source is not None
            with source, boot.open("wb") as target:
                shutil.copyfileobj(source, target)
        with boot.open("rb") as handle:
            if handle.read(4) != b"\x7fELF":
                raise ValueError("boot/vmlinuz is not ELF")
        if elf_build_id(boot) != elf_build_id(kernel_src / "vmlinux"):
            raise ValueError("boot/vmlinuz build ID does not match tree vmlinux")
    except (
        OSError,
        tarfile.TarError,
        ValueError,
        RuntimeError,
        subprocess.CalledProcessError,
    ) as exc:
        raise SpinePhaseError(phase_name, f"invalid prebuilt ppc64le bundle: {exc}") from exc
    return kernel_tar


async def build_and_upload_kernel(
    client: LiveStackClient,
    *,
    run_id: str,
    phase_name: str = "upload-build",
    arch: str = "x86_64",
    with_vmlinux: bool = False,
    with_initrd: bool = False,
    require_kdump: bool = False,
    require_network: bool = False,
    require_live_debug: bool = False,
    root_fs: str | None = None,
    kernel_tree: Path | None = None,
    evidence_dir: Path | None = None,
    complete: bool = True,
) -> None:
    """Drive the external-build upload lane for ``run_id`` and complete the Run's build step.

    Reads the contract resource, cuts the combined ``kernel`` tar from ``KDIVE_KERNEL_SRC``,
    declares + PUTs it and the tree's ``.config`` (as ``effective_config``) via
    ``artifacts.create_run_upload``, then calls ``runs.complete_build``.
    The Run goes CREATED → SUCCEEDED with ``steps.build == succeeded``, ready for ``runs.install``.

    ``with_vmlinux`` additionally uploads the tree's unstripped ``vmlinux``. The gdb-MI tier
    resolves its symbols from that artifact, so a spine that opens a debug session needs it:
    without it ``debug.read_registers`` fails ``configuration_error`` / ``no_debuginfo``. It is
    opt-in because the ELF is large (hundreds of MB) and a spine that never attaches pays the
    upload for nothing.

    ``with_initrd`` additionally uploads :func:`spine_initrd`'s initrd. Remote external boot
    refuses a build without one (``remote_external_boot_initrd_required``). dracut packs this
    host's userspace, so a generated initrd requires matching host/guest architecture.
    For ppc64le, ``KDIVE_PPC64LE_BUNDLE`` instead supplies a native-produced ``kernel.tar.gz``
    and ``initrd.img`` bound to the tree by boot build ID and module release; no native
    builders run on the controller. Existing server artifact validation still applies.

    ``kernel_tree`` overrides the environment input. ``evidence_dir`` must be new;
    it retains staged inputs and upload declarations/completion result; a prebuilt bundle
    remains at its configured path.
    ``complete=False`` uploads the artifacts and skips ``runs.complete_build``, so the Run stays
    ``created``.
    """
    contract = json.loads(await client.read_text_resource(EXTERNAL_BUILD_CONTRACT_URI))
    accepted = accepted_run_upload_names(contract)
    if "kernel" not in accepted:
        raise SpinePhaseError(phase_name, f"upload contract no longer accepts 'kernel': {accepted}")
    if with_vmlinux and "vmlinux" not in accepted:
        raise SpinePhaseError(phase_name, f"upload contract accepts no 'vmlinux': {accepted}")
    if with_initrd and "initrd" not in accepted:
        raise SpinePhaseError(phase_name, f"upload contract accepts no 'initrd': {accepted}")
    configured_bundle = os.environ.get("KDIVE_PPC64LE_BUNDLE") if arch == "ppc64le" else None
    bundle = Path(configured_bundle) if configured_bundle else None
    if with_initrd and bundle is None and arch != platform.machine():
        raise SpinePhaseError(
            phase_name, f"build the {arch} initrd on a {arch} host, not {platform.machine()}"
        )
    if "effective_config" not in accepted:
        raise SpinePhaseError(
            phase_name, f"upload contract no longer accepts 'effective_config': {accepted}"
        )
    kernel_src = kernel_tree or os.environ.get(KERNEL_TREE_ENV)
    if not kernel_src:
        raise SpinePhaseError(phase_name, f"{KERNEL_TREE_ENV} unset; point it at a built tree")
    config_bytes = check_spine_kernel_config(
        Path(kernel_src),
        arch,
        phase_name,
        require_kdump=require_kdump,
        require_network=require_network,
        require_live_debug=require_live_debug,
        require_initrd=with_initrd,
        root_fs=root_fs,
    )
    if evidence_dir is not None:
        evidence_dir.mkdir(parents=True, exist_ok=False)
    with (
        nullcontext(str(evidence_dir))
        if evidence_dir is not None
        else tempfile.TemporaryDirectory(prefix="kdive-spine-kernel-")
    ) as scratch:
        kernel_tar = (
            _prebuilt_power_kernel(
                bundle, Path(kernel_src), Path(scratch), phase_name, with_initrd=with_initrd
            )
            if bundle is not None
            else combined_kernel_tar(Path(kernel_src), Path(scratch), arch=arch)
        )
        # The tree's own .config, so runs.complete_build's config advisories run on the live path
        # rather than failing open on an absent config (#2762).
        effective_config = Path(scratch) / "effective_config"
        effective_config.write_bytes(config_bytes)
        decls = [
            {
                "name": "kernel",
                "sha256": sha256_b64(kernel_tar),
                "size_bytes": kernel_tar.stat().st_size,
            },
            {
                "name": "effective_config",
                "sha256": sha256_b64(effective_config),
                "size_bytes": len(config_bytes),
            },
        ]
        vmlinux = Path(kernel_src) / "vmlinux"
        if with_vmlinux:
            if not vmlinux.is_file():
                raise SpinePhaseError(phase_name, f"no unstripped vmlinux at {vmlinux}")
            decls.append(
                {
                    "name": "vmlinux",
                    "sha256": sha256_b64(vmlinux),
                    "size_bytes": vmlinux.stat().st_size,
                }
            )
        if with_initrd:
            initrd = (
                bundle / "initrd.img"
                if bundle is not None
                else spine_initrd(Path(kernel_src), Path(scratch), phase_name)
            )
            decls.append(
                {
                    "name": "initrd",
                    "sha256": sha256_b64(initrd),
                    "size_bytes": initrd.stat().st_size,
                }
            )
        up = ok(
            await scalar(client, "artifacts.create_run_upload", run_id=run_id, artifacts=decls),
            phase_name,
        )
        by_name = {item.data.get("name"): item for item in up.items}
        if "kernel" not in by_name:
            raise SpinePhaseError(phase_name, "create_run_upload returned no 'kernel' item")
        await put_presigned(by_name["kernel"], kernel_tar)
        if "effective_config" not in by_name:
            raise SpinePhaseError(phase_name, "create_run_upload returned no 'effective_config'")
        await put_presigned(by_name["effective_config"], effective_config)
        if with_vmlinux:
            if "vmlinux" not in by_name:
                raise SpinePhaseError(phase_name, "create_run_upload returned no 'vmlinux' item")
            await put_presigned(by_name["vmlinux"], vmlinux)
            build_id = elf_build_id(vmlinux)
        if with_initrd:
            if "initrd" not in by_name:
                raise SpinePhaseError(phase_name, "create_run_upload returned no 'initrd' item")
            await put_presigned(by_name["initrd"], initrd)
    # complete_build requires build_id iff a vmlinux was uploaded; sending it otherwise (or
    # omitting it here) is a configuration_error.
    extra: dict[str, JsonValue] = {"build_id": build_id} if with_vmlinux else {}
    result = (
        ok(await scalar(client, "runs.complete_build", run_id=run_id, **extra), phase_name)
        if complete
        else None
    )
    if evidence_dir is not None:
        (evidence_dir / "upload.json").write_text(
            json.dumps(
                {
                    "artifacts": decls,
                    "build_id": build_id if with_vmlinux else None,
                    "result": result.model_dump(mode="json") if result is not None else None,
                },
                sort_keys=True,
                indent=2,
            )
            + "\n"
        )


# --- per-role token factory -----------------------------------------------------------------


def mint_role_token(
    issuer: OidcIssuer,
    *,
    project: str,
    agent_session: str,
    role: str,
    platform_roles: list[str] | None = None,
) -> str:
    """Mint a per-project role token (the local test's ``_token``, parameterized by project)."""
    return mint_token(
        issuer,
        subject=f"{role}-{project}",
        projects=[project],
        roles={project: role},
        platform_roles=platform_roles,
        agent_session=agent_session,
        lifetime_s=TOKEN_LIFETIME_S,
    )


# --- metering seed (ADR-0046 §0) -----------------------------------------------------------


async def seed_metering(
    db_url: str,
    project: str,
    *,
    limit_kcu: str = "1000000",
    max_allocations: int = 4,
    max_systems: int = 4,
) -> None:
    """Seed the budget (limit-only) + quota rows admission requires, out of band.

    The budget upsert writes ``limit_kcu`` only and leaves ``spent_kcu`` untouched (matching
    production ``set_budget`` / ``BUDGETS.upsert``), so a re-run of the fixed-constant project
    keeps the DB-maintained running total consistent with the ledger Σ; a first insert starts it
    at 0. Both upserts are idempotent on the ``project`` primary key.
    """
    async with await psycopg.AsyncConnection.connect(db_url) as conn:
        await conn.execute(
            "INSERT INTO budgets (project, limit_kcu) VALUES (%s, %s) "
            "ON CONFLICT (project) DO UPDATE SET limit_kcu = EXCLUDED.limit_kcu",
            (project, limit_kcu),
        )
        await conn.execute(
            "INSERT INTO quotas (project, max_concurrent_allocations, max_concurrent_systems) "
            "VALUES (%s, %s, %s) ON CONFLICT (project) DO UPDATE SET "
            "max_concurrent_allocations = EXCLUDED.max_concurrent_allocations, "
            "max_concurrent_systems = EXCLUDED.max_concurrent_systems",
            (project, max_allocations, max_systems),
        )
        await conn.commit()


# --- allocate / provision / crash phase helpers ---------------------------------------------


async def allocate_remote(
    client: LiveStackClient,
    *,
    project: str,
    phase_name: str,
) -> str:
    """Request a remote-libvirt allocation; return its id.

    force_crash on the resulting System is gated by the System's profile opt-in
    (``destructive_ops``) plus the caller's role — no out-of-band capability grant (ADR-0130).
    """
    env = ok(
        await scalar(
            client,
            "allocations.request",
            project=project,
            **{
                "vcpus": 2,
                "memory_gb": 2,
                "disk_gb": REMOTE_ALLOCATION_DISK_GB,
                "resource": {"mode": "kind", "kind": "remote-libvirt"},
            },
        ),
        phase_name,
    )
    return env.object_id


async def provision_to_ready(
    client: LiveStackClient,
    *,
    allocation_id: str,
    profile: dict[str, object],
    phase_name: str,
) -> str:
    """Provision a System from an allocation and wait for it to reach ``ready``; return its id."""
    env = ok(
        await scalar(
            client,
            "systems.provision",
            allocation_id=allocation_id,
            profile=profile,
        ),
        phase_name,
    )
    system_id = data_str(env, "system_id")  # in data, NOT object_id (the job id)
    await await_system_state(client, phase_name, system_id, "ready")
    return system_id


async def crash_to_crashed(
    admin: LiveStackClient,
    *,
    system_id: str,
    phase_name: str,
) -> None:
    """Force-crash a System (admin scope) and wait for it to reach ``crashed``."""
    ok(await scalar(admin, "control.force_crash", system_id=system_id), phase_name)
    await await_system_state(admin, phase_name, system_id, "crashed")


# --- report-phase DB + artifact helpers (ADR-0046 §0/§2/§3) ---------------------------------


async def db_now(db_url: str) -> datetime:
    """Read the Postgres server clock, so the report window shares one clock with ledger.ts."""
    async with await psycopg.AsyncConnection.connect(db_url) as conn, conn.cursor() as cur:
        await cur.execute("SELECT now()")
        row = await cur.fetchone()
    if row is None:
        raise RuntimeError("SELECT now() returned no row")
    return row[0]


async def ledger_sums(db_url: str, project: str, since: datetime) -> tuple[Decimal, Decimal]:
    """Return ``(reserved, reconciled)`` ledger kcu_delta sums for ``project`` over ``ts >= since``.

    Quantized via the domain ``quantize_kcu`` so the DB cross-check compares like-for-like with
    the wire rollup (which the tool also quantizes).
    """
    async with await psycopg.AsyncConnection.connect(db_url) as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT "
            "COALESCE(SUM(kcu_delta) FILTER (WHERE event_type = 'reserved'), 0), "
            "COALESCE(SUM(kcu_delta) FILTER (WHERE event_type = 'reconciled'), 0) "
            "FROM ledger WHERE project = %s AND ts >= %s",
            (project, since),
        )
        row = await cur.fetchone()
    if row is None:
        raise RuntimeError("ledger sum query returned no row")
    return quantize_kcu(Decimal(row[0])), quantize_kcu(Decimal(row[1]))


async def count_audit(db_url: str, *, object_id: str, transition: str, principal: str) -> int:
    """Count audit_log rows for a transition on an object under a given principal."""
    async with await psycopg.AsyncConnection.connect(db_url) as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT count(*) FROM audit_log "
            "WHERE object_id = %s AND transition = %s AND principal = %s",
            (object_id, transition, principal),
        )
        row = await cur.fetchone()
    return int(row[0]) if row else 0


async def count_audit_suffix(db_url: str, *, object_id: str, suffix: str, principal: str) -> int:
    """Count audit_log rows whose transition ends with ``suffix`` (robust to the prior state).

    The teardown handler writes ``f"{old.value}->torn_down"``; the prior state depends on the
    spine, so match the ``->torn_down`` suffix rather than a fixed literal.
    """
    async with await psycopg.AsyncConnection.connect(db_url) as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT count(*) FROM audit_log "
            "WHERE object_id = %s AND transition LIKE %s AND principal = %s",
            (object_id, f"%{suffix}", principal),
        )
        row = await cur.fetchone()
    return int(row[0]) if row else 0


async def system_torn_down(db_url: str, system_id: str) -> bool:
    """True iff the System row is ``torn_down`` (the DB half of the #5 teardown check)."""
    async with await psycopg.AsyncConnection.connect(db_url) as conn, conn.cursor() as cur:
        await cur.execute("SELECT state FROM systems WHERE id = %s", (system_id,))
        row = await cur.fetchone()
    return row is not None and row[0] == "torn_down"


def report_artifact_dir() -> Path:
    """Resolve the artifact dir: ``KDIVE_ARTIFACT_DIR`` or an out-of-tree temp default.

    The default lives under ``tempfile.gettempdir()`` (never inside the repo) so a live run does
    not dirty the working tree or get walked by whole-tree tooling (ADR-0046 §3).
    """
    override = os.environ.get(_ARTIFACT_DIR_ENV)
    base = (
        Path(override) if override else Path(tempfile.gettempdir()) / "kdive-live-stack-artifacts"
    )
    base.mkdir(parents=True, exist_ok=True)
    return base


def write_report_artifact(payload: dict[str, object], *, name: str) -> Path:
    """Write the report payload as ``name`` under the artifact dir; return its path."""
    path = report_artifact_dir() / name
    path.write_text(json.dumps(payload, indent=2, sort_keys=True))
    return path


def find_project_row(rows: list[dict[str, JsonValue]], project: str) -> dict[str, JsonValue]:
    """Return the rollup row for ``project``, or fail the phase if absent (no spend rolled up)."""
    for row in rows:
        if row.get("project") == project:
            return row
    raise AssertionError(f"no rollup row for project {project!r} (no spend in the window?)")


async def assert_audit(db_url: str, *, project: str, allocation_id: str, system_id: str) -> None:
    """#2: audit per transition + force_crash, split by attributing principal."""
    assert (
        await count_audit(
            db_url,
            object_id=system_id,
            transition="crashing->crashed",
            principal=f"admin-{project}",
        )
        == 1
    ), "force_crash not audited under admin (#2)"
    assert (
        await count_audit(
            db_url,
            object_id=allocation_id,
            transition="releasing->released",
            principal=f"operator-{project}",
        )
        >= 1
    ), "release not audited under operator (#2)"
    # teardown is enqueued + audited by the reconciler (ADR-0021), under system:reconciler, NOT
    # the driver. The handler writes f"{old.value}->torn_down"; the spine crashed first, so the
    # row is crashed->torn_down — match the suffix to stay robust to the prior state.
    assert (
        await count_audit_suffix(
            db_url, object_id=system_id, suffix="->torn_down", principal="system:reconciler"
        )
        >= 1
    ), "teardown not audited under system:reconciler (#2)"


async def assert_report(
    base_url: str,
    auditor_token: str,
    db_url: str,
    window_start: datetime,
    *,
    project: str,
    artifact_name: str,
) -> None:
    """Drive accounting.report at all-projects scope under platform_auditor; assert spend.

    Asserts the ``project`` rollup row reflects this run's real spend (windowed wire rollup ==
    windowed DB ledger sums), then emits + re-asserts the JSON report artifact (ADR-0046 §2/§3).
    """
    auditor = LiveStackClient.over_http(base_url, auditor_token)
    async with auditor:
        env = ok(
            await scalar(
                auditor,
                "accounting.report",
                request={
                    "scope": "all-projects",
                    "window": [window_start.isoformat(), None],
                },
            ),
            "report",
        )
    rows = [item.data for item in env.items]
    total = {
        "reserved": env.data["total_reserved"],
        "reconciled": env.data["total_reconciled"],
        "variance": env.data["total_variance"],
    }
    row = find_project_row(rows, project)
    reserved = Decimal(str(row["reserved"]))
    reconciled = Decimal(str(row["reconciled"]))
    variance = Decimal(str(row["variance"]))
    assert reserved > 0, "report shows no reserved spend for the run (#101)"
    assert variance == reconciled - reserved, "report variance != reconciled - reserved (#101)"
    db_reserved, db_reconciled = await ledger_sums(db_url, project, window_start)
    assert reserved == db_reserved, f"wire reserved {reserved} != DB {db_reserved} (#101)"
    assert reconciled == db_reconciled, f"wire reconciled {reconciled} != DB {db_reconciled} (#101)"
    artifact = write_report_artifact(
        {
            "scope": env.data["scope"],
            "window": [window_start.isoformat(), None],
            "project_row": row,
            "total": total,
        },
        name=artifact_name,
    )
    assert artifact.exists(), f"report artifact not written at {artifact} (#101)"
    written = json.loads(artifact.read_text())
    project_row = written["project_row"]
    assert Decimal(str(project_row["reserved"])) == reserved, "artifact reserved drift (#101)"
    assert Decimal(str(project_row["reconciled"])) == reconciled, "artifact reconciled drift (#101)"
    assert Decimal(str(project_row["variance"])) == variance, "artifact variance drift (#101)"
