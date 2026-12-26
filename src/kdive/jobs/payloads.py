"""Typed payload contracts for durable jobs.

The database stores payloads as JSONB, but the jobs boundary validates each
``JobKind`` before enqueue and handlers decode through these models instead of
sharing raw dict key conventions across modules.
"""

from __future__ import annotations

import json
import math
from datetime import datetime
from typing import Any, Final, Literal, cast
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from kdive.domain.capacity.state import SystemDeviceState
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.images import ImageVisibility
from kdive.domain.cmdline import cmdline_extra_error
from kdive.domain.external_boot_timing import LocalExternalBootTimingV1
from kdive.domain.external_boot_values import ExternalBootPlan, RootSpecV1
from kdive.domain.operations.jobs import (
    RETIRED_JOB_KINDS,
    Job,
    JobAuthorizing,
    JobKind,
    PowerAction,
)
from kdive.domain.operations.sysrq import SysRqCommand
from kdive.domain.remote_module_attempt_preparation import ModuleAttemptPreparationRequestV1
from kdive.jobs.external_boot_models import ExternalBootAuthorityMarkerV1
from kdive.providers.external_boot_authority.protocol import (
    AuthorityOperation,
    operation_is_permitted,
)
from kdive.providers.system_authority.protocol import (
    AuthoritySystemMarkerV1,
    AuthoritySystemOperation,
    SshForwardPort,
)

EXTERNAL_BOOT_AUTHORITY_MARKER_KEY: Final = "external_boot_authority_v1"
"""The top-level JSONB key an authority marker rides under (ADR-0593).

The literal is load-bearing rather than cosmetic: the claim fence, both generic finalizer
fences, ``repair_abandoned_jobs``, and the two ``SECURITY DEFINER`` authority functions all test
``payload ? 'external_boot_authority_v1'``, so renaming the field silently detaches a marked job
from every one of them.
"""

AUTHORITY_SYSTEM_MARKER_KEY: Final = "authority_system_v1"
"""The top-level JSONB key selecting activation-free System authority (ADR-0623)."""

ENQUEUEABLE_EXTERNAL_BOOT_OPERATIONS: Final[frozenset[str]] = frozenset(
    {"activate", "recover", "resolve-conflict", "release", "cleanup", "teardown"}
)
"""The marker operations a job may be enqueued for (ADR-0593 decision 4).

The marker's three remaining operations are commit points, not admissions: ``deadline`` and
``recovery-attempt`` are mid-operation commits that leave the ``jobs`` row ``running`` on purpose
(re-entry across them is #2202's), and ``fail`` is a result carrier. Defined here rather than in
``kdive.jobs.handlers.external_boot`` because the payload validator is its first consumer and
``payloads.py`` must not import from ``kdive.jobs.handlers``.
"""


class PayloadValidationError(ValueError):
    """A job payload or authorizing tuple does not match its contract."""


class _PayloadBase(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RemoteModuleVolumeReapPayload(_PayloadBase):
    """Closed worker-maintenance payload; selects no remote authority or target."""

    schema_: Literal["remote-module-volume-reap-v1"] = Field(alias="schema")


class ObserveStrandedActivationPayload(_PayloadBase):
    """One stranded activation to observe (ADR-0816). It carries no authority marker."""

    schema_: Literal["observe-stranded-activation-v1"] = Field(alias="schema")
    system_id: str
    activation_id: str


class Authorizing(_PayloadBase):
    """Principal and project that authorized a durable job."""

    principal: str
    agent_session: str | None = None
    project: str


class SystemPayload(_PayloadBase):
    system_id: str
    authority_system_v1: AuthoritySystemMarkerV1 | None = None

    @field_validator("authority_system_v1", mode="before")
    @classmethod
    def _decode_authority_system_marker(cls, value: object) -> object:
        if isinstance(value, dict):
            return AuthoritySystemMarkerV1.model_validate_json(json.dumps(value))
        return value

    @field_validator("system_id")
    @classmethod
    def _valid_system_id(cls, value: str) -> str:
        UUID(value)
        return value

    @model_validator(mode="after")
    def _authority_marker_matches_system(self) -> SystemPayload:
        marker = self.authority_system_v1
        if marker is not None and (
            marker.system_id != UUID(self.system_id)
            or (
                type(self) is SystemPayload
                and marker.operation is not AuthoritySystemOperation.PROVISION
            )
        ):
            raise ValueError("authority System marker does not match its System")
        return self


class RecoveryRequestV1(_PayloadBase):
    """Exact public request identity and original server-clock recovery deadline."""

    request_identity: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    readiness_deadline: AwareDatetime
    local_timing: LocalExternalBootTimingV1 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class ResolveRecoveryOrphanPayload(SystemPayload):
    """Closed reference to one atomically admitted quarantine disposition request."""

    schema_: Literal["resolve-recovery-orphan-v1"] = Field(alias="schema")
    recovery_request_v1: RecoveryRequestV1 | None = None
    request_id: str
    binding_digest: str

    @field_validator("request_id")
    @classmethod
    def _valid_request_id(cls, value: str) -> str:
        UUID(value)
        return value

    @field_validator("binding_digest")
    @classmethod
    def _valid_binding_digest(cls, value: str) -> str:
        if len(value) != 71 or not value.startswith("sha256:"):
            raise ValueError("binding_digest must be a sha256 digest")
        int(value[7:], 16)
        return value


class ReprovisionPayload(SystemPayload):
    profile_digest: str


class SnapshotPayload(SystemPayload):
    """A request to capture a named checkpoint of a System (ADR-0378, #1254).

    ``snapshot_id`` is the pre-minted ``snapshots`` ledger row the handler drives
    ``creating → available|failed``.
    """

    snapshot_id: str
    name: str
    include_memory: bool

    @field_validator("snapshot_id")
    @classmethod
    def _valid_snapshot_id(cls, value: str) -> str:
        UUID(value)
        return value


class RestorePayload(SystemPayload):
    """A request to revert a System to a named checkpoint (ADR-0378, #1254)."""

    name: str
    start_paused: bool


class PlugDevicePayload(SystemPayload):
    """A request to hot-plug the ``system_devices`` row ``device_id`` (ADR-0823).

    The row is pre-minted ``plugging`` at admission; its ``kind`` and ``network``/``size_gb`` are
    read from the ledger, so the payload carries only the anchor.
    """

    device_id: str

    @field_validator("device_id")
    @classmethod
    def _valid_device_id(cls, value: str) -> str:
        UUID(value)
        return value


class UnplugDevicePayload(PlugDevicePayload):
    """A request to remove the ``system_devices`` row ``device_id`` (ADR-0823).

    ``from_state`` is the state the row held at admission (``attached``, ``failed`` or ``lost``);
    a refused un-plug returns the row to it.
    """

    from_state: SystemDeviceState

    @field_validator("from_state")
    @classmethod
    def _valid_from_state(cls, value: SystemDeviceState) -> SystemDeviceState:
        if value not in {
            SystemDeviceState.ATTACHED,
            SystemDeviceState.FAILED,
            SystemDeviceState.LOST,
        }:
            raise ValueError("from_state must be attached, failed or lost")
        return value


class SnapshotDeletePayload(SystemPayload):
    """A request to delete a named checkpoint of a System (ADR-0378, #1254).

    ``snapshot_id`` anchors the delete to the exact ledger row admission targeted, so an
    at-least-once redelivery after the name was reused by a fresh snapshot is a no-op instead of
    destroying the new checkpoint (an ABA on the ``name``).
    """

    snapshot_id: str
    name: str

    @field_validator("snapshot_id")
    @classmethod
    def _valid_snapshot_id(cls, value: str) -> str:
        UUID(value)
        return value


class AuthorizeSshKeyPayload(SystemPayload):
    """A request to authorize an agent SSH public key in a System's guest (ADR-0271).

    ``ssh_forward_port`` is set only for an authority-owned System, local or remote: the worker is
    refused the authority binding, so the server resolves the port and carries it here (ADR-0811,
    ADR-0815). ``guest`` names the guest that the request was made for (#3941); a job queued before
    this field existed has none.
    """

    public_key: str
    ssh_forward_port: SshForwardPort | None = None
    guest: str | None = None


class CheckSshReachablePayload(SystemPayload):
    """A request to probe a ready System's guest sshd reachability (ADR-0298, #972).

    ``ssh_forward_port`` is set only for an authority-owned System, local or remote (ADR-0811,
    ADR-0815).
    """

    ssh_forward_port: SshForwardPort | None = None


class ConsoleRotatePayload(SystemPayload):
    """A request to rotate a live System's growing console into redacted parts (#892).

    ``boot_id`` is a per-boot identity (the console log's ``os.stat`` ``dev:ino`` plus the
    worker's per-start boot nonce, #3254), compared only as an opaque string. The worker handler
    uses it to detect a power-cycle even when the new boot has already grown past the
    prior cursor offset (the local serial ``<log>`` truncates per power-cycle, ADR-0258). An empty
    string is a reset-forcing identity: the reconciler that enqueues this may not be co-located
    with the worker that owns the console file, so a stat it cannot take degrades to ``""``.
    """

    boot_id: str = ""


class RunPayload(_PayloadBase):
    run_id: str

    @field_validator("run_id")
    @classmethod
    def _valid_run_id(cls, value: str) -> str:
        UUID(value)
        return value


class BuildPayload(RunPayload):
    # Inert: the server-build lane was removed, but the JobKind.BUILD enum value cannot be
    # dropped from Postgres, so this payload shape is retained for the enum->payload registry.
    cmdline: str | None = None
    build_host_id: str

    @field_validator("cmdline")
    @classmethod
    def _nonblank_cmdline(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        error = cmdline_extra_error(stripped)
        if error is not None:
            raise ValueError(error)
        return stripped

    @field_validator("build_host_id")
    @classmethod
    def _valid_build_host_id(cls, value: str) -> str:
        UUID(value)
        return value


class BuildInstallBootPayload(BuildPayload):
    """Inert composite build->install->boot payload shape (retained for the JobKind enum).

    The server-build lane was removed; this payload no longer has a handler. It is kept only
    because ``JobKind.BUILD_INSTALL_BOOT`` cannot be dropped from the Postgres enum.
    """


class InstallPayload(RunPayload):
    """Payload for a `runs.install` step: the Run plus optional overrides (ADR-0299, ADR-0300).

    ``cmdline`` **replaces** the build-baked extra args for this install so an agent can iterate
    boot-parameter variants against an already-built kernel without a rebuild; ``None`` reuses the
    build-baked extra. A blank value is rejected (a caller mistake, distinct from omitting it). A
    pre-#988 install job serialized as bare ``{run_id}`` decodes here with ``cmdline=None``.

    ``crashkernel`` (#989) is the per-install kdump reservation size that replaces the per-arch
    default (``arch_traits(arch).default_crashkernel`` — 256M x86_64, 512M ppc64le; ADR-0346) in the
    platform ``crashkernel=<size>`` token; ``None`` uses that default. The token is
    opaque (a size, or a multi-range like ``1G-2G:128M,2G-:256M``), but injection-safe: a blank
    value, internal whitespace (which would inject an extra kernel token into the space-joined
    cmdline), a non-printable character (which would fail XML rendering of the domain
    ``<cmdline>``), or a leading ``crashkernel=`` prefix is rejected. This validator is the
    worker-side backstop; the tool boundary rejects the same set with per-reason
    ``configuration_error`` codes.

    An authority-marked install carries the server-derived ``root_spec`` snapshot used to compose
    the staging command line. The server reads it under the target System lock; the worker consumes
    this closed value without direct access to the immutable provenance table. The optional field
    preserves ordinary and legacy payload decoding, while an authority-marked legacy job without
    it fails closed and must be re-enqueued through ``runs.install``.
    """

    cmdline: str | None = None
    crashkernel: str | None = None
    authority_instance: str | None = None
    root_spec: RootSpecV1 | None = None

    @field_validator("authority_instance")
    @classmethod
    def _bounded_authority_instance(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped or len(stripped.encode("utf-8")) > 255:
            raise ValueError("authority_instance must contain 1 through 255 UTF-8 bytes")
        return stripped

    @field_validator("cmdline")
    @classmethod
    def _nonblank_cmdline(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        error = cmdline_extra_error(stripped)
        if error is not None:
            raise ValueError(error)
        return stripped

    @field_validator("crashkernel")
    @classmethod
    def _safe_crashkernel(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("crashkernel must not be blank")
        if stripped.split() != [stripped]:
            raise ValueError("crashkernel must be a single token with no internal whitespace")
        if not stripped.isprintable():
            raise ValueError("crashkernel must be a single printable token")
        if stripped.lower().startswith("crashkernel="):
            raise ValueError("crashkernel must not include the 'crashkernel=' prefix")
        return stripped


class PowerPayload(SystemPayload):
    action: PowerAction


class SysRqPayload(SystemPayload):
    """A `diagnostic_sysrq` job: the System plus the allowlisted command to inject (ADR-0285).

    ``command`` is a :class:`~kdive.domain.operations.sysrq.SysRqCommand` value; the tool
    validates it against the allowlist before enqueue, and the worker resolves its magic-SysRq
    trigger character.
    """

    command: SysRqCommand


WATCH_DEFAULT_DEADLINE_S = 60.0
"""Default wall-clock budget for a ``watch_for_crash`` console watch (#984, ADR-0367)."""
WATCH_MAX_DEADLINE_S = 300.0
"""Hard ceiling on a watch's wall-clock budget: a pure-wait watch holds a worker slot for its
whole duration, so the cap bounds worker-pool contention on the shared dispatch lane (ADR-0367).
The single source of truth — the tool boundary and this payload backstop both clamp to it."""


class WatchForCrashPayload(SystemPayload):
    """A ``watch_for_crash`` job: the System plus the wall-clock watch budget (ADR-0367).

    ``deadline_s`` is how long the worker polls the serial console for the boot-readiness crash
    matcher before returning a not-fired verdict. The tool boundary clamps and rejects with
    per-reason ``configuration_error`` codes; this validator is the worker-side backstop — it
    rejects a non-finite or non-positive value and clamps a value above
    :data:`WATCH_MAX_DEADLINE_S` down to the cap.
    """

    deadline_s: float = WATCH_DEFAULT_DEADLINE_S

    @field_validator("deadline_s")
    @classmethod
    def _bounded_deadline(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("deadline_s must be a finite number")
        if value <= 0:
            raise ValueError("deadline_s must be positive")
        return min(value, WATCH_MAX_DEADLINE_S)


class CaptureVmcorePayload(RunPayload):
    """A `capture_vmcore` job: the crashing Run + core method (ADR-0244).

    Run-addressed (not System-addressed): the core is owned by the Run that crashed, and the
    worker resolves the bound System from ``run_id`` to locate the live resource.
    """

    method: CaptureMethod


class CaptureTrafficPayload(RunPayload):
    """A `capture_traffic` job: the Run + capture window/size/snaplen and an optional BPF filter.

    Run-addressed (like :class:`CaptureVmcorePayload`): the pcap is owned by the Run under
    investigation, and the worker resolves the bound System from ``run_id`` to reach the live
    guest (ADR-0385).
    """

    duration_s: int
    max_bytes: int
    snaplen: int
    capture_filter: str | None = None


class ImageBuildPayload(_PayloadBase):
    """The inputs an ``IMAGE_BUILD`` job carries: provider catalog identity + row scope.

    Cataloged providers derive arch, release, source, capabilities, format, and root device from
    their catalog row at job execution. ``visibility`` is ``public`` for an operator base image;
    a private image carries ``owner`` and ``expires_at`` (the handler validates the pairing
    through the publish service and the DB CHECK constraints).
    """

    provider: str
    name: str
    packages: tuple[str, ...] = ()
    visibility: ImageVisibility = ImageVisibility.PUBLIC
    owner: str | None = None
    expires_at: datetime | None = None

    @model_validator(mode="after")
    def _scope_fields_match_visibility(self) -> ImageBuildPayload:
        private = self.visibility is ImageVisibility.PRIVATE
        if private != (self.owner is not None):
            raise ValueError("owner must be set iff visibility is private")
        if private != (self.expires_at is not None):
            raise ValueError("expires_at must be set iff visibility is private")
        return self


class DiagnosticsWorkerCheckPayload(_PayloadBase):
    """The inputs a ``DIAGNOSTICS_WORKER_CHECK`` job carries (ADR-0164).

    Only the concrete provider id (``remote-libvirt``); the handler re-resolves the host config
    from the inventory at probe time, so no host identity or secret rides on the queue.
    """

    provider: str


class ReclaimInvestigationRootfsPayload(_PayloadBase):
    """The due rootfs rows one investigation's reclaim job must attempt (ADR-0442, #1522).

    ``artifact_ids`` is the worklist the reconciler sweep selected — every committed rootfs row for
    a closed investigation past grace, or only the past-retention rows for the TTL backstop. Passing
    the selected ids keeps the grace/TTL policy in the reconciler, where its configuration lives,
    instead of duplicating it into the worker; the handler re-reads each row under the investigation
    lock, so an id whose row already drained is a no-op rather than a fault.
    """

    investigation_id: str
    artifact_ids: list[str]

    @field_validator("investigation_id")
    @classmethod
    def _valid_investigation_id(cls, value: str) -> str:
        UUID(value)
        return value

    @field_validator("artifact_ids")
    @classmethod
    def _valid_artifact_ids(cls, value: list[str]) -> list[str]:
        for artifact_id in value:
            UUID(artifact_id)
        return value


def _validated_marker_operation(marker: ExternalBootAuthorityMarkerV1) -> None:
    """Reject a marker whose operation is not an enqueueable admission for its purpose.

    Two different rejections, checked in this order because the second is the narrower one: an
    operation outside ``_PURPOSE_OPERATIONS`` for the purpose could never be committed at all,
    while ``deadline``/``recovery-attempt``/``fail`` are legal commit points that no caller may
    enqueue. Reversing the order would report the wrong reason for a marker that fails both.

    The ``AuthorityOperation(...)`` coercion is required rather than cosmetic:
    ``operation_is_permitted`` is annotated ``(purpose: str, operation: AuthorityOperation)`` and
    the marker's ``operation`` is a bare ``Literal[str]``. It doubles as the closed-set check.
    """
    if not operation_is_permitted(marker.purpose, AuthorityOperation(marker.operation)):
        raise ValueError(
            f"external boot marker operation {marker.operation!r} "
            f"is not permitted for purpose {marker.purpose!r}"
        )
    if marker.operation not in ENQUEUEABLE_EXTERNAL_BOOT_OPERATIONS:
        raise ValueError(
            f"external boot marker operation {marker.operation!r} is a commit point, "
            "not an enqueueable admission"
        )


class BootPayload(RunPayload):
    """A ``boot`` job, optionally carrying external-boot authority admission facts (ADR-0593).

    The lifecycle operations ride the existing ``boot`` kind because
    ``allocate_external_boot_authority`` refuses unless the job's kind is exactly ``boot`` or
    ``teardown`` (``0122_external_boot_authority.sql:465``), so a new ``JobKind`` member would be
    unallocatable rather than merely undesirable.
    """

    external_boot_authority_v1: ExternalBootAuthorityMarkerV1 | None = None
    external_boot_plan_v1: ExternalBootPlan | None = None
    recovery_request_v1: RecoveryRequestV1 | None = None
    local_timing: LocalExternalBootTimingV1 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    remote_module_attempt_v1: ModuleAttemptPreparationRequestV1 | None = None

    @field_validator("remote_module_attempt_v1", mode="before")
    @classmethod
    def _decode_module_attempt(cls, value: object) -> object:
        if isinstance(value, dict):
            return ModuleAttemptPreparationRequestV1.from_payload(value)
        return value

    @model_validator(mode="after")
    def _marker_agrees_with_the_job(self) -> BootPayload:
        if (
            self.remote_module_attempt_v1 is not None
            and self.remote_module_attempt_v1.module_attempt_obligation.run_id != UUID(self.run_id)
        ):
            raise ValueError("remote module attempt run_id must equal the payload run_id")
        marker = self.external_boot_authority_v1
        if marker is None:
            if self.external_boot_plan_v1 is not None:
                raise ValueError("external boot plan requires an authority marker")
            return self
        if marker.purpose == "teardown":
            raise ValueError("external boot marker purpose 'teardown' rides a teardown job")
        if marker.run_id != UUID(self.run_id):
            raise ValueError("external boot marker run_id must equal the payload run_id")
        _validated_marker_operation(marker)
        plan = self.external_boot_plan_v1
        if plan is not None and (
            marker.purpose != "activate"
            or marker.operation != "activate"
            or plan.identity != marker.plan_identity
            or plan.ownership.system_id != str(marker.system_id)
            or plan.ownership.run_id != str(marker.run_id)
        ):
            raise ValueError("external boot plan does not match its activate marker")
        return self


class TeardownPayload(SystemPayload):
    """A ``teardown`` job, optionally carrying external-boot authority admission facts (ADR-0593).

    ``teardown`` is the only kind ``allocate_external_boot_authority`` admits for the ``teardown``
    purpose (``0122_external_boot_authority.sql:465``), and the teardown purpose is the only one it
    admits on this kind.
    """

    external_boot_authority_v1: ExternalBootAuthorityMarkerV1 | None = None
    authority_system_v1: AuthoritySystemMarkerV1 | None = None
    remote_module_attempt_v1: ModuleAttemptPreparationRequestV1 | None = None

    # Only automatic stalled-System repair consumes this request allowance (ADR-0843).
    automatic_teardown_replay_v1: Literal["consumed"] | None = None

    @field_validator("remote_module_attempt_v1", mode="before")
    @classmethod
    def _decode_module_attempt(cls, value: object) -> object:
        if isinstance(value, dict):
            return ModuleAttemptPreparationRequestV1.from_payload(value)
        return value

    @model_validator(mode="after")
    def _marker_agrees_with_the_job(self) -> TeardownPayload:
        system_marker = self.authority_system_v1
        if system_marker is not None and (
            system_marker.system_id != UUID(self.system_id)
            or system_marker.operation is not AuthoritySystemOperation.PREACTIVATION_TEARDOWN
            or self.external_boot_authority_v1 is not None
            or self.remote_module_attempt_v1 is not None
        ):
            raise ValueError("authority System teardown marker does not match its job")
        if (
            self.remote_module_attempt_v1 is not None
            and self.remote_module_attempt_v1.module_attempt_obligation.system_id
            != UUID(self.system_id)
        ):
            raise ValueError("remote module attempt system_id must equal the payload system_id")
        marker = self.external_boot_authority_v1
        if marker is None:
            return self
        if marker.purpose != "teardown":
            raise ValueError("external boot marker purpose must be 'teardown' on a teardown job")
        if marker.system_id != UUID(self.system_id):
            raise ValueError("external boot marker system_id must equal the payload system_id")
        _validated_marker_operation(marker)
        return self


type _ActivePayloadModel = (
    type[SystemPayload]
    | type[ReprovisionPayload]
    | type[SnapshotPayload]
    | type[RestorePayload]
    | type[SnapshotDeletePayload]
    | type[AuthorizeSshKeyPayload]
    | type[CheckSshReachablePayload]
    | type[ConsoleRotatePayload]
    | type[RunPayload]
    | type[InstallPayload]
    | type[PowerPayload]
    | type[SysRqPayload]
    | type[WatchForCrashPayload]
    | type[CaptureVmcorePayload]
    | type[ImageBuildPayload]
    | type[DiagnosticsWorkerCheckPayload]
    | type[ReclaimInvestigationRootfsPayload]
    | type[BootPayload]
    | type[TeardownPayload]
    | type[RemoteModuleVolumeReapPayload]
    | type[ResolveRecoveryOrphanPayload]
    | type[ObserveStrandedActivationPayload]
    | type[PlugDevicePayload]
    | type[UnplugDevicePayload]
)
type ActivePayloadModel = (
    SystemPayload
    | ReprovisionPayload
    | SnapshotPayload
    | RestorePayload
    | SnapshotDeletePayload
    | AuthorizeSshKeyPayload
    | CheckSshReachablePayload
    | ConsoleRotatePayload
    | RunPayload
    | InstallPayload
    | PowerPayload
    | SysRqPayload
    | WatchForCrashPayload
    | CaptureVmcorePayload
    | ImageBuildPayload
    | DiagnosticsWorkerCheckPayload
    | ReclaimInvestigationRootfsPayload
    | BootPayload
    | TeardownPayload
    | RemoteModuleVolumeReapPayload
    | ResolveRecoveryOrphanPayload
    | ObserveStrandedActivationPayload
    | PlugDevicePayload
    | UnplugDevicePayload
)
_ACTIVE_PAYLOAD_MODELS: dict[JobKind, _ActivePayloadModel] = {
    JobKind.PROVISION: SystemPayload,
    JobKind.REPROVISION: ReprovisionPayload,
    JobKind.SNAPSHOT: SnapshotPayload,
    JobKind.RESTORE: RestorePayload,
    JobKind.DELETE_SNAPSHOT: SnapshotDeletePayload,
    JobKind.TEARDOWN: TeardownPayload,
    JobKind.INSTALL: InstallPayload,
    JobKind.BOOT: BootPayload,
    JobKind.FORCE_CRASH: SystemPayload,
    JobKind.POWER: PowerPayload,
    JobKind.DIAGNOSTIC_SYSRQ: SysRqPayload,
    JobKind.WATCH_FOR_CRASH: WatchForCrashPayload,
    JobKind.CAPTURE_VMCORE: CaptureVmcorePayload,
    JobKind.CAPTURE_TRAFFIC: CaptureTrafficPayload,
    JobKind.IMAGE_BUILD: ImageBuildPayload,
    JobKind.DIAGNOSTICS_WORKER_CHECK: DiagnosticsWorkerCheckPayload,
    JobKind.AUTHORIZE_SSH_KEY: AuthorizeSshKeyPayload,
    JobKind.CHECK_SSH_REACHABLE: CheckSshReachablePayload,
    JobKind.CONSOLE_ROTATE: ConsoleRotatePayload,
    JobKind.RECLAIM_INVESTIGATION_ROOTFS: ReclaimInvestigationRootfsPayload,
    JobKind.REMOTE_MODULE_VOLUME_REAP: RemoteModuleVolumeReapPayload,
    JobKind.RESOLVE_RECOVERY_ORPHAN: ResolveRecoveryOrphanPayload,
    JobKind.OBSERVE_STRANDED_ACTIVATION: ObserveStrandedActivationPayload,
    JobKind.PLUG_DEVICE: PlugDevicePayload,
    JobKind.UNPLUG_DEVICE: UnplugDevicePayload,
    JobKind.FORCE_UNPLUG_DEVICE: UnplugDevicePayload,
}
_HISTORICAL_RUN_PAYLOAD_MODELS: dict[JobKind, type[RunPayload]] = {
    JobKind.BUILD: BuildPayload,
    JobKind.BUILD_INSTALL_BOOT: BuildInstallBootPayload,
}
_RUN_PAYLOAD_MODELS: dict[JobKind, type[RunPayload]] = {
    JobKind.INSTALL: InstallPayload,
    JobKind.BOOT: BootPayload,
    JobKind.CAPTURE_VMCORE: CaptureVmcorePayload,
    **_HISTORICAL_RUN_PAYLOAD_MODELS,
}
# TEARDOWN stays out deliberately: TeardownPayload has no run_id, and giving it one would make
# the worker's _compensation_run_id transition a Run to failed on every ordinary System-teardown
# failure — a behaviour change nothing asked for.
_MARKED_JOB_KINDS: Final[frozenset[JobKind]] = frozenset({JobKind.BOOT, JobKind.TEARDOWN})
"""The only kinds an authority marker may ride, pinning ``0122…sql:465`` on the wire."""
_AUTHORITY_SYSTEM_JOB_KINDS: Final[frozenset[JobKind]] = frozenset(
    {JobKind.PROVISION, JobKind.TEARDOWN}
)


def _validation_error(label: str, exc: ValidationError) -> PayloadValidationError:
    error = exc.errors()[0]
    loc = ".".join(str(part) for part in error.get("loc", ()))
    detail = f"{loc}: {error['msg']}" if loc else str(error["msg"])
    return PayloadValidationError(f"invalid {label}: {detail}")


def dump_authorizing(authorizing: Authorizing | JobAuthorizing) -> JobAuthorizing:
    """Validate and serialize the authorizing tuple for JSONB persistence."""
    try:
        model = (
            authorizing
            if isinstance(authorizing, Authorizing)
            else Authorizing.model_validate(authorizing)
        )
    except ValidationError as exc:
        raise _validation_error("job authorizing", exc) from exc
    return cast(JobAuthorizing, model.model_dump(mode="json"))


def load_authorizing(job: Job) -> Authorizing:
    """Decode a persisted job's authorizing tuple."""
    try:
        return Authorizing.model_validate(job.authorizing)
    except ValidationError as exc:
        raise _validation_error("job authorizing", exc) from exc


def dump_payload(kind: JobKind, payload: ActivePayloadModel | dict[str, Any]) -> dict[str, Any]:
    """Validate and serialize a payload for ``kind``."""
    if kind in RETIRED_JOB_KINDS:
        raise PayloadValidationError(f"{kind.value} payload contract is retired")
    model_class = _ACTIVE_PAYLOAD_MODELS[kind]
    try:
        model = payload if isinstance(payload, model_class) else model_class.model_validate(payload)
    except ValidationError as exc:
        raise _validation_error(f"{kind.value} payload", exc) from exc
    dumped = model.model_dump(mode="json", exclude_none=True, by_alias=True)
    if isinstance(model, BootPayload) and model.external_boot_plan_v1 is not None:
        # The plan's explicit nulls are part of its canonical identity and must survive JSONB.
        dumped["external_boot_plan_v1"] = model.external_boot_plan_v1.model_dump(
            mode="json", by_alias=True
        )
    if EXTERNAL_BOOT_AUTHORITY_MARKER_KEY in dumped and kind not in _MARKED_JOB_KINDS:
        # Subclassing leaves one hole, closed here rather than at each of the many call sites:
        # TeardownPayload *is* a SystemPayload, so the isinstance above accepts a marked one for
        # PROVISION or FORCE_CRASH, whose registry entry is still bare SystemPayload. The marker
        # key would then ride a job that routes to the ordinary handler, provisions a System for
        # real, returns no authority result, and is unreapable afterwards. dump_payload is the
        # single chokepoint every enqueue funnels through.
        raise PayloadValidationError(
            f"{EXTERNAL_BOOT_AUTHORITY_MARKER_KEY} may not ride a {kind.value} payload"
        )
    if AUTHORITY_SYSTEM_MARKER_KEY in dumped and kind not in _AUTHORITY_SYSTEM_JOB_KINDS:
        raise PayloadValidationError(
            f"{AUTHORITY_SYSTEM_MARKER_KEY} may not ride a {kind.value} payload"
        )
    return dumped


def load_payload[T: ActivePayloadModel](job: Job, model_class: type[T]) -> T:
    """Decode ``job.payload`` as ``model_class`` after checking the job kind contract."""
    expected = _ACTIVE_PAYLOAD_MODELS.get(job.kind)
    if expected is None:
        raise PayloadValidationError(f"{job.kind.value} payload contract is retired")
    if model_class is not expected:
        raise PayloadValidationError(
            f"{model_class.__name__} does not match {job.kind.value} payload contract"
        )
    try:
        model = cast("T", model_class.model_validate(job.payload))
        if (
            AUTHORITY_SYSTEM_MARKER_KEY in job.payload
            and job.kind not in _AUTHORITY_SYSTEM_JOB_KINDS
        ):
            raise PayloadValidationError(
                f"{AUTHORITY_SYSTEM_MARKER_KEY} may not ride a {job.kind.value} payload"
            )
        return model
    except ValidationError as exc:
        raise _validation_error(f"{job.kind.value} payload", exc) from exc


def run_id_from_payload(kind: JobKind, payload: dict[str, Any]) -> UUID | None:
    """Return the payload's Run id for run-bearing job kinds, otherwise ``None``."""
    model_class = _RUN_PAYLOAD_MODELS.get(kind)
    if model_class is None:
        return None
    try:
        return UUID(model_class.model_validate(payload).run_id)
    except ValidationError as exc:
        raise _validation_error(f"{kind.value} payload", exc) from exc
