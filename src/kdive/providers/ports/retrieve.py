"""Retrieve, crash-postmortem, and introspection provider contracts."""

from __future__ import annotations

from typing import NamedTuple, Protocol
from uuid import UUID

from kdive.artifacts.storage import StoredArtifact
from kdive.domain.capture import CaptureMethod
from kdive.domain.errors import CategorizedError, ErrorCategory


class CaptureOutput(NamedTuple):
    """The stored pair. Each object carries the SHA-256 that was sent with it.

    ``vmcore_build_id`` is read from the core. It is empty where the provider cannot read it there.

    ``core_written_at`` is when a core that was read from the guest disk was written there, as
    seconds since the epoch, by the guest's clock. It is ``None`` for a core that the call made
    itself, and where the provider cannot tell.
    """

    raw: StoredArtifact
    redacted: StoredArtifact
    vmcore_build_id: str
    raw_size_bytes: int
    core_written_at: float | None


def guest_still_running(system_id: UUID) -> CategorizedError:
    """A kdump capture whose guest has not turned itself off, so its dump may be unfinished."""
    return CategorizedError(
        "the guest has not turned itself off, so its dump may not be finished. KDIVE left the "
        "guest on and did not read its disk. A finished core stays on that disk, and KDIVE reads "
        "it only when the guest is off; then call vmcore.fetch again. If the guest stays on, turn "
        "it off with an SSH key authorized before the crash, or ask the host operator, but only "
        "after the dump has ended or hangs: turning the guest off during a dump loses the core",
        category=ErrorCategory.READINESS_FAILURE,
        details={"reason": "kdump_guest_still_running", "system_id": str(system_id)},
    )


def core_time_unknown(system_id: UUID) -> CategorizedError:
    """A core from the guest disk whose file time the provider could not read."""
    return CategorizedError(
        "the time of the core on the guest disk is unknown, so it cannot be compared with the "
        "forced crash. The core is still on the guest disk",
        category=ErrorCategory.INFRASTRUCTURE_FAILURE,
        details={"reason": "vmcore_time_unknown", "system_id": str(system_id)},
    )


class CrashResult(NamedTuple):
    exit_status: int
    stdout: bytes
    stderr: bytes


class CrashOutput(NamedTuple):
    results: dict[str, object]
    transcript: str
    truncated: bool


class IntrospectOutput(NamedTuple):
    tasks: dict[str, object]
    modules: dict[str, object]
    sysinfo: dict[str, object]
    truncated: bool


class LiveScriptOutput(NamedTuple):
    """The byte-capped stdout of a caller-supplied live drgn script (ADR-0240)."""

    output: str
    truncated: bool


class Retriever(Protocol):
    """Capture port: ``system_id`` finds the live resource, ``run_id`` owns the core (ADR-0244)."""

    def capture(
        self, system_id: UUID, run_id: UUID, method: CaptureMethod, *, execution_id: UUID
    ) -> CaptureOutput:
        """Capture, store, and redact a vmcore.

        ``system_id`` locates the live domain/overlay/volume; ``run_id`` sets the artifact owner
        (``owner_kind='runs'``) so the core is attributed to the crashing Run.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for build-id provenance mismatch or
                invalid capture input, ``MISSING_DEPENDENCY`` for unavailable provider/store
                seams, ``READINESS_FAILURE`` when no complete vmcore is available, or
                ``INFRASTRUCTURE_FAILURE`` for object-store IO failures.
        """
        ...


class CrashPostmortem(Protocol):
    """Crash postmortem port for command batches over a captured vmcore."""

    def run_crash_postmortem(
        self,
        *,
        vmcore_ref: str,
        vmcore_version_id: str,
        debuginfo_ref: str,
        debuginfo_version_id: str | None = None,
        expected_build_id: str,
        commands: list[str],
    ) -> CrashOutput:
        """Run a bounded crash-command batch over a captured vmcore.

        ``vmcore_version_id`` is the object version that the capture recorded. When it is gone,
        the port raises ``vmcore_version_gone``; it never reads another version of the key.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for malformed refs, command batches, or
                build-id mismatch, ``MISSING_DEPENDENCY`` for unavailable object-store or
                crash seams, ``STALE_HANDLE`` when an object is gone, or
                ``INFRASTRUCTURE_FAILURE`` for object-store IO failures.
        """
        ...


class VmcoreIntrospector(Protocol):
    """Offline introspection port for captured vmcores."""

    def from_vmcore(
        self,
        *,
        vmcore_ref: str,
        vmcore_version_id: str,
        debuginfo_ref: str,
        debuginfo_version_id: str | None = None,
        expected_build_id: str,
    ) -> IntrospectOutput:
        """Inspect a captured vmcore through the provider's offline helper.

        ``vmcore_version_id`` is bound as in :meth:`CrashPostmortem.run_crash_postmortem`.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for malformed refs or build-id
                mismatch, ``MISSING_DEPENDENCY`` for unavailable object-store or helper
                seams, ``STALE_HANDLE`` when an object is gone, or ``INFRASTRUCTURE_FAILURE``
                for object-store IO failures.
        """
        ...


class LiveIntrospector(Protocol):
    """Live introspection port over an existing transport handle."""

    def introspect_live(
        self, *, transport_handle: str, helper: str, key_path: str
    ) -> IntrospectOutput:
        """Inspect a live guest through an existing debug transport.

        ``key_path`` is the per-System SSH bootstrap private key (ADR-0289), already loaded and
        materialized to a caller-owned temp file by the MCP tool boundary; an SSH-based realization
        (local-libvirt) uses it as the ``root`` identity, a guest-agent-based realization
        (remote-libvirt) ignores it — every realization accepts it to keep the tool's call site
        uniform across providers.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for malformed handles or unknown
                helpers, ``MISSING_DEPENDENCY`` for unavailable helper seams, or
                ``DEBUG_ATTACH_FAILURE`` for live attach faults.
        """
        ...

    def run_script(
        self, *, transport_handle: str, script: str, timeout_sec: float, key_path: str
    ) -> LiveScriptOutput:
        """Run a caller-supplied drgn script in-guest; return its byte-capped stdout (ADR-0240).

        ``key_path`` carries the same per-System bootstrap key as ``introspect_live``.

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` for a malformed handle,
                ``MISSING_DEPENDENCY`` off the ``live_vm`` gate, ``TRANSPORT_FAILURE`` for an
                unreachable transport or timeout, or ``DEBUG_ATTACH_FAILURE`` for a non-zero
                in-guest drgn exit.
        """
        ...
