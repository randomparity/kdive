"""Registrar for the `systems.*` MCP tools."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastmcp import FastMCP
from psycopg_pool import AsyncConnectionPool
from pydantic import Field

from kdive.domain.capacity.state import SystemState
from kdive.domain.errors import CategorizedError
from kdive.domain.labels import LABEL_MAX_LEN
from kdive.jobs.handlers.connectivity.ssh_authorize import (
    AUTHORIZE_PREFLIGHT_DEADLINE_S as _AUTHORIZE_PREFLIGHT_DEADLINE_S,
)
from kdive.jobs.handlers.devices import PLUG_WINDOW_S, UNPLUG_WINDOW_S
from kdive.mcp.auth import current_context
from kdive.mcp.responses import ToolResponse
from kdive.mcp.schema.provider_schema import assert_kind_composed
from kdive.mcp.schema.tool_payloads import ToolPayload
from kdive.mcp.tools import _docmeta
from kdive.mcp.tools._common import DEFAULT_LIST_LIMIT as _DEFAULT_LIST_LIMIT
from kdive.mcp.tools._common import MAX_LIST_LIMIT as _MAX_LIST_LIMIT
from kdive.mcp.tools.external_boot.recovery_idempotency import MAX_RECOVERY_IDEMPOTENCY_KEY_BYTES
from kdive.mcp.tools.external_boot.recovery_requests import (
    MAX_OBSERVED_IDENTITY_LENGTH as _MAX_OBSERVED_IDENTITY_LENGTH,
)
from kdive.mcp.tools.external_boot.recovery_requests import (
    SUPPORTED_RESOLUTION_OPERATION as _SUPPORTED_RESOLUTION_OPERATION,
)
from kdive.mcp.tools.external_boot.recovery_requests import resolve_conflict as _resolve_conflict
from kdive.mcp.tools.lifecycle.support._runtime_resolution import (
    with_runtime_for_allocation,
    with_runtime_for_system,
)
from kdive.mcp.tools.lifecycle.systems.admin import (
    SystemAdminHandlers as _SystemAdminHandlers,
)
from kdive.mcp.tools.lifecycle.systems.admin import (
    teardown_system as _teardown_system,
)
from kdive.mcp.tools.lifecycle.systems.conflict_evidence import MAX_CONFLICT_OBJECTS
from kdive.mcp.tools.lifecycle.systems.devices import (
    DEVICE_LIMIT,
    DISK_MAX_GB,
    DISK_MIN_GB,
    NETWORK_MAX_LEN,
)
from kdive.mcp.tools.lifecycle.systems.devices import (
    force_unplug_device as _force_unplug_device,
)
from kdive.mcp.tools.lifecycle.systems.devices import list_devices as _list_devices
from kdive.mcp.tools.lifecycle.systems.devices import plug_device as _plug_device
from kdive.mcp.tools.lifecycle.systems.devices import unplug_device as _unplug_device
from kdive.mcp.tools.lifecycle.systems.profile_examples import (
    build_profile_examples as _build_profile_examples,
)
from kdive.mcp.tools.lifecycle.systems.profile_examples import (
    load_inventory_for_examples as _load_inventory_for_examples,
)
from kdive.mcp.tools.lifecycle.systems.provision import (
    SystemProvisionHandlers as _SystemProvisionHandlers,
)
from kdive.mcp.tools.lifecycle.systems.snapshot import (
    SNAPSHOT_NAME_MAX_LEN as _SNAPSHOT_NAME_MAX_LEN,
)
from kdive.mcp.tools.lifecycle.systems.snapshot import (
    delete_snapshot as _delete_snapshot,
)
from kdive.mcp.tools.lifecycle.systems.snapshot import (
    list_snapshots as _list_snapshots,
)
from kdive.mcp.tools.lifecycle.systems.snapshot import (
    restore_system as _restore_system,
)
from kdive.mcp.tools.lifecycle.systems.snapshot import (
    snapshot_system as _snapshot_system,
)
from kdive.mcp.tools.lifecycle.systems.ssh_access import (
    authorize_ssh_key as _authorize_ssh_key,
)
from kdive.mcp.tools.lifecycle.systems.ssh_access import (
    check_ssh_reachable as _check_ssh_reachable,
)
from kdive.mcp.tools.lifecycle.systems.ssh_access import (
    ssh_info as _ssh_info,
)
from kdive.mcp.tools.lifecycle.systems.view import (
    RUN_INVESTIGATIONS_LIMIT as _RUN_INVESTIGATIONS_LIMIT,
)
from kdive.mcp.tools.lifecycle.systems.view import (
    SystemsListRequest as _SystemsListRequest,
)
from kdive.mcp.tools.lifecycle.systems.view import (
    get_system as _get_system,
)
from kdive.mcp.tools.lifecycle.systems.view import (
    list_systems as _list_systems,
)
from kdive.profiles.provisioning import ProvisioningProfile, dump_profile
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import ProviderRuntime
from kdive.providers.system_authority.routing import authority_instance_for_resource
from kdive.security.authz.rbac import Role

_LABEL_DESCRIPTION = (
    "Optional human handle for this System, echoed back as data.label in systems.get / "
    f"systems.list so you thread fewer bare UUIDs. Freeform and non-unique: 1..{LABEL_MAX_LEN} "
    "printable characters (surrounding whitespace trimmed); not a lookup key. Omit for no handle."
)

_INVESTIGATION_ID_DESCRIPTION = (
    "Optional Investigation id to bind this System to. The investigation must be open or active "
    "and in this System's own project. Binding scopes an uploaded rootfs the profile may "
    "reference to that investigation and couples the System to its close. Write-once: once set it "
    "cannot be changed; a later provision on the same Allocation must repeat the same id or omit "
    "it. Omit for a System not tied to an investigation."
)


def _with_authorize_preflight_limit(
    func: Callable[..., Awaitable[ToolResponse]],
) -> Callable[..., Awaitable[ToolResponse]]:
    """Interpolate the enforced preflight deadline before FastMCP reads the docstring."""
    if func.__doc__ is None:
        raise AssertionError("systems.authorize_ssh_key wrapper must have a docstring")
    func.__doc__ = func.__doc__.format(
        authorize_preflight_deadline_s=f"{_AUTHORIZE_PREFLIGHT_DEADLINE_S:g}"
    )
    return func


def _with_run_history_limit(
    func: Callable[..., Awaitable[ToolResponse]],
) -> Callable[..., Awaitable[ToolResponse]]:
    """Interpolate the enforced history cap before FastMCP reads the docstring."""
    if func.__doc__ is None:
        raise AssertionError("systems.get wrapper must have a docstring")
    func.__doc__ = func.__doc__.replace("{cap}", str(_RUN_INVESTIGATIONS_LIMIT)).replace(
        "{conflict_objects_cap}", str(MAX_CONFLICT_OBJECTS)
    )
    return func


class _SystemsListPayload(ToolPayload):
    """Public payload for ``systems.list`` filters and pagination."""

    project: str | None = Field(
        default=None,
        description=(
            "Optional project to narrow within the caller's readable projects; an unreadable "
            "project returns an empty collection. Omitted lists all readable projects."
        ),
    )
    allocation_id: str | None = Field(
        default=None, description="Only Systems under this Allocation id."
    )
    state: SystemState | None = Field(
        default=None, description="Only Systems in this lifecycle state."
    )
    shape: str | None = Field(
        default=None,
        description="Only Systems with this named shape, or '__custom__' for full-custom.",
    )
    pcie: str | None = Field(
        default=None,
        description="Only Systems whose Allocation claims a matching '<vendor>:<device>' spec.",
    )
    limit: int = Field(
        default=_DEFAULT_LIST_LIMIT,
        description=f"Maximum rows returned (capped at {_MAX_LIST_LIMIT}).",
    )
    cursor: str | None = Field(
        default=None, description="Opaque continuation cursor from a prior page's next_cursor."
    )

    def to_list_request(self) -> _SystemsListRequest:
        """Convert the public MCP payload into the handler request record."""
        return _SystemsListRequest(
            project=self.project,
            allocation_id=self.allocation_id,
            state=self.state,
            shape=self.shape,
            pcie=self.pcie,
            limit=self.limit,
            cursor=self.cursor,
        )


def register(app: FastMCP, pool: AsyncConnectionPool, *, resolver: ProviderResolver) -> None:
    """Register the `systems.*` tools on ``app``, bound to ``pool``."""
    _register_systems_provision(app, pool, resolver)
    _register_systems_get(app, pool, resolver)
    _register_systems_list(app, pool)
    _register_systems_profile_examples(app, resolver)
    _register_systems_teardown(app, pool, resolver)
    _register_systems_reprovision(app, pool, resolver)
    _register_systems_ssh_info(app, pool, resolver)
    _register_systems_check_ssh_reachable(app, pool, resolver)
    _register_systems_authorize_ssh_key(app, pool, resolver)
    _register_systems_snapshot(app, pool, resolver)
    _register_systems_restore(app, pool, resolver)
    _register_systems_list_snapshots(app, pool, resolver)
    _register_systems_delete_snapshot(app, pool, resolver)
    _register_systems_plug_device(app, pool, resolver)
    _register_systems_unplug_device(app, pool, resolver)
    _register_systems_force_unplug_device(app, pool, resolver)
    _register_systems_list_devices(app, pool, resolver)
    _register_systems_resolve_external_boot_conflict(app, pool, resolver)


def _rootfs_validator(runtime: ProviderRuntime):
    if runtime.rootfs is None or runtime.rootfs.validator is None:
        return lambda _rootfs: None
    return runtime.rootfs.validator


def _provision_handlers(runtime: ProviderRuntime) -> _SystemProvisionHandlers:
    return _SystemProvisionHandlers(
        runtime.profile_policy,
        runtime.support.component_sources,
        _rootfs_validator(runtime),
        authority_route=authority_instance_for_resource,
    )


def _admin_handlers(runtime: ProviderRuntime) -> _SystemAdminHandlers:
    return _SystemAdminHandlers(
        runtime.profile_policy,
        runtime.support.component_sources,
        _rootfs_validator(runtime),
        runtime.change_recovery,
    )


def _register_systems_provision(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="systems.provision",
        annotations=_docmeta.mutating(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def systems_provision(
        allocation_id: Annotated[
            str, Field(description="Granted Allocation to provision a System for.")
        ],
        profile: Annotated[
            ProvisioningProfile,
            Field(description="Provisioning profile for the System create lane."),
        ],
        idempotency_key: Annotated[
            str | None,
            Field(description="Replay-safe key; a repeated key returns the prior envelope."),
        ] = None,
        label: Annotated[
            str | None,
            Field(description=_LABEL_DESCRIPTION),
        ] = None,
        investigation_id: Annotated[
            str | None,
            Field(description=_INVESTIGATION_ID_DESCRIPTION),
        ] = None,
    ) -> ToolResponse:
        """Mint a System for a granted Allocation and enqueue its provision job — the one lane
        for creating a System. To boot an agent-uploaded rootfs, upload it against your open
        Investigation first (`artifacts.create_investigation_upload` then
        `investigations.complete_rootfs_upload`), then reference it here by `checksum_sha256`
        with `investigation_id` set. One System per Allocation: if this Allocation's
        System already failed, retrying does not mint a new one — release this Allocation and
        request a fresh one (`allocations.release`, then `allocations.request`) for a fresh
        System. Requires contributor on the Allocation's project.

        0.6.0 refuses (`capability_unsupported`) a remote-libvirt Allocation and a ppc64le
        profile that asks for fadump.

        On local-libvirt the job succeeds, and the System reaches `ready`, only after the
        guest's first boot writes its readiness marker to the console — minutes on KVM, longer
        on an emulated arch. A guest that crashes or never writes it ends `failed` with
        `provisioning_failure`.

        A profile whose `arch` the backing host cannot boot is rejected `configuration_error`
        at admission — before any capacity is committed — naming the arches the host supports;
        pick one of those or an allocation on a host that offers the arch you need. A profile
        whose `provider` section names a different kind than this Allocation's resource is
        rejected the same way, naming both; the section must match the resource you allocated.
        """
        ctx = current_context()
        try:
            assert_kind_composed(profile.provider.kind, resolver.registered_kinds())
        except CategorizedError as exc:
            return ToolResponse.failure_from_error(allocation_id, exc)
        return await with_runtime_for_allocation(
            pool,
            resolver,
            ctx,
            allocation_id,
            lambda runtime: _provision_handlers(runtime).provision_system(
                pool,
                ctx,
                allocation_id=allocation_id,
                profile=dump_profile(profile),
                idempotency_key=idempotency_key,
                label=label,
                investigation_id=investigation_id,
            ),
            required_role=Role.CONTRIBUTOR,
        )


def _register_systems_get(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="systems.get",
        annotations=_docmeta.read_only(),
        meta={"maturity": "implemented"},
    )
    @_with_run_history_limit
    async def systems_get(
        system_id: Annotated[str, Field(description="The System to render.")],
    ) -> ToolResponse:
        """Return a System the caller can view.

        ``data.investigation_id`` is the owning Investigation's id, or ``null`` when unowned.
        ``data.run_investigation_ids`` lists distinct Investigations with Runs on this System,
        across every Run state, ordered by their newest Run's creation time (newest first),
        capped at {cap} ids per response. ``data.run_investigation_ids_truncated`` is ``true`` when
        more ids were omitted. Use ``runs.list(system_id=...)`` for the complete paginated Run
        history, including the remaining Investigation ids.

        ``data.accel`` is the host-derived accelerator resolved at admission — ``kvm`` (native)
        or ``tcg`` (foreign-arch emulation) — or ``null`` when the backing host advertised no
        guest-arch capability. Expect a ``tcg`` System to boot and run notably slower.

        ``data.resolved_cpu`` is the ``{model, vendor?, arch, baseline_level?}`` guest CPU the
        System actually booted with — **live-verified** for local Systems (read from the running
        domain; a host-passthrough guest resolves to the host CPU, a TCG machine-default the host
        does not expand reads ``null``), and the **mint-time snapshot** for remote Systems.
        ``null`` means unrecorded/unreadable — treat as unknown. ``baseline_level``
        (``x86-64-vN``) is a nominal upper bound (see ``resources.describe``), not a guaranteed
        floor — confirm a hard instruction-set requirement against the guest.

        ``data.supports_snapshots`` is whether the backing provider can checkpoint/restore this
        System (``systems.snapshot`` / ``systems.restore``); ``false`` for a provider with no
        snapshot support. ``data.supports_traffic_capture`` likewise reports whether the provider
        can capture this System's traffic. ``data.hotplug_devices`` is the sorted list of device
        kinds (``nic``, ``disk``) the provider can hot-plug with ``systems.plug_device``; an empty
        list means none. ``data.forced_unplug_devices`` is the sorted subset a forced un-plug
        (``systems.force_unplug_device``) can remove; empty on every provider but fault-inject.
        All four capability fields are absent when the System's provider is no
        longer registered.

        ``data.supported_capture_methods`` is the sorted list of the provider's capture methods
        that this System's guest architecture can use (``fadump`` is dropped on ``x86_64``). It
        is compatibility only: it does not prove the firmware, kernel, image or current System
        state is capture-ready, and ``vmcore.fetch`` still accepts only core-producing methods.
        Absent means unknown (provider unregistered or profile unreadable); ``[]`` means known
        empty. Unlike ``resources.describe``'s provider-wide set, this is the per-System view.

        ``data.recovery`` appears when a change to the System did not finish and nobody seems
        to be at work on it any more. Until that is settled, other changes are refused or wait.
        ``last_confirmed_step`` is the last step on record for the change.
        ``missing_evidence`` lists what must still be proved: ``worker_ended`` or
        ``service_ended`` (the worker or service that made it is finished or dead) and
        ``provider_idle`` (the provider can no longer act on it).
        ``next_step`` says what to do.

        ``data.external_boot_conflict`` appears only for a caller holding admin on the System's
        project, and only while the System's external-boot recovery is in conflict: it carries
        ``activation_id``, ``attempt_id``, ``observation_id``, ``composite_state``, ``observed_at``
        and the observed ``objects`` (at most {conflict_objects_cap}; ``objects_truncated`` is
        ``true`` when more were recorded). Pass ``composite_state`` as ``observed_identity`` to
        ``systems.resolve_external_boot_conflict``. Other callers read the System unchanged.
        """
        return await _get_system(pool, current_context(), system_id, resolver=resolver)


def _register_systems_ssh_info(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="systems.ssh_info",
        annotations=_docmeta.read_only(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def systems_ssh_info(
        system_id: Annotated[
            str, Field(description="The ready System to return SSH coordinates for.")
        ],
    ) -> ToolResponse:
        """Return SSH coordinates (user, host, port, jump_host, host_scope) for a ready System.

        Available on any ready System whose provider exposes an SSH forward: local-libvirt always,
        and remote-libvirt only when the host is configured for SSH parity. Reports
        ``ssh_not_provisioned`` when there is no forward. A **local-libvirt** System with no
        libvirt domain on the libvirt connection this server reads reports
        ``system_domain_not_found`` instead — an endpoint or liveness fault, not a provisioning
        gap. For a remote System the endpoint is read live from the host, so an unreachable host
        surfaces as a transport failure rather than a cached value.

        An **authority-owned** System reports the port its authority stored, with no libvirt
        read, from its first provision: on loopback for local-libvirt, on the instance's
        ``ssh_addr`` for remote-libvirt. It reports ``authority_ssh_forward_unreported`` when
        no port was stored and ``authority_system_not_attachable`` once ownership leaves ``ready``
        and ``activated``.

        ``host_scope`` is a locality signal for ``host``/``port``. ``worker_loopback`` means the
        coordinates are the worker host's own loopback — reachable only from a caller co-located
        with the worker, or via a populated ``jump_host`` — so a remote agent must not dial its
        own ``127.0.0.1`` expecting to reach the guest. ``jump_host`` is ``null`` for
        ``worker_loopback`` today (single-host deployment; the agent is co-located with the
        worker). A future ``routable`` scope will populate ``jump_host`` as ``{host, port,
        user}`` for ``ssh -J <jump_host> ...``, without a contract change.
        """
        return await _ssh_info(pool, current_context(), system_id, resolver=resolver)


def _register_systems_check_ssh_reachable(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="systems.check_ssh_reachable",
        annotations=_docmeta.read_only(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def systems_check_ssh_reachable(
        system_id: Annotated[
            str, Field(description="The ready System whose guest sshd reachability to probe.")
        ],
    ) -> ToolResponse:
        """Probe whether a ready System's guest sshd is answering right now.

        Enqueues a worker job and returns a job handle; poll ``jobs.wait`` until it is
        ``succeeded``, then read the verdict from ``refs.result`` — a compact JSON object
        ``{"reachable": bool, "checked_at", "endpoint": {host, port}, "detail", "layer",
        "checks"}``. On ``reachable=false``, ``layer`` names the lowest failing probe layer
        (``tcp_connect`` — nothing accepted the connection; or ``ssh_banner`` — connected but no
        ``SSH-`` banner) and ``checks`` lists each layer's pass/fail up to that point; ``layer``
        is ``null`` when reachable. ``reachable=false`` is a normal answer (a successful
        measurement), not an error. Each call is a fresh point-in-time measurement (a new job), so
        re-poll rather than reuse an old result. The probe tolerates the brief window after
        ``ready`` before sshd binds, so a single ``false`` right after provisioning may become
        ``true`` on a repeat call. Available on any ready System whose provider exposes an SSH
        forward; reports ``ssh_not_provisioned`` otherwise, or ``system_domain_not_found`` when a
        **local-libvirt** System has no libvirt domain on the libvirt connection this server reads.

        An **authority-owned** System is probed on its stored port, and only after its first
        activation: before that the call reports
        ``authority_system_preactivation_mutation_fenced``. It reports
        ``authority_ssh_forward_unreported`` when no port was stored.

        ``reachable`` confirms sshd is answering, not that your key is authorized — the probe
        sends no handshake and attempts no login. Call ``systems.authorize_ssh_key`` if a real
        SSH attempt is denied with ``Permission denied (publickey)``.
        """
        return await _check_ssh_reachable(pool, current_context(), system_id, resolver=resolver)


def _register_systems_authorize_ssh_key(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="systems.authorize_ssh_key",
        annotations=_docmeta.mutating(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    @_with_authorize_preflight_limit
    async def systems_authorize_ssh_key(
        system_id: Annotated[str, Field(description="The ready System to authorize the key on.")],
        public_key: Annotated[
            str,
            Field(description="The agent SSH public key to authorize in the guest root account."),
        ],
    ) -> ToolResponse:
        """Authorize an agent SSH public key in a ready System's guest root account.

        Enqueues a worker job and returns a job handle; poll ``jobs.wait`` until it is
        ``succeeded`` before connecting — the key is not installed, and SSH will not
        authenticate with it, until the job completes. Once the job succeeds, use
        ``systems.ssh_info`` for the connection coordinates.

        A repeated call with the same key returns the earlier job, unless that job failed or was
        canceled, or the System was reprovisioned since; then it starts a new attempt. A
        reprovisioned guest has none of the keys that were added before. While the key is being
        added, other changes to the System wait or are refused. The job fails ``guest_replaced`` if
        the System was reprovisioned after the call, and ``system_not_ready`` if a teardown
        of the System is waiting or its allocation has ended. After an install, boot, power action
        or SysRq command with an unknown result it fails ``change_result_unknown``;
        ``systems.reprovision`` and ``systems.teardown`` are the ways out. After a debugger call
        with an unknown result it fails ``debugger_result_unknown``, and ``runs.boot`` with
        ``force=true`` is a way out too. A new request is then refused.

        Each authorization job gives guest sshd up to {authorize_preflight_deadline_s} seconds on
        the worker's monotonic clock to answer its preflight, including reconnecting a forward
        that accepts before sshd starts. The limit applies once per attempt. If it expires, the job
        fails terminally with ``transport_failure``; confirm that the guest is answering with
        ``systems.check_ssh_reachable``, then call this tool again.

        Reports ``ssh_not_provisioned`` when the System's provider exposes no SSH forward, and
        ``system_domain_not_found`` when a **local-libvirt** System has no libvirt domain on the
        libvirt connection this server reads — an endpoint or liveness fault, not a provisioning
        gap.

        An **authority-owned** System is reached on its stored port, and only after its first
        activation: before that the call reports
        ``authority_system_preactivation_mutation_fenced``. It reports
        ``authority_ssh_forward_unreported`` when no port was stored, and its job fails
        ``system_not_ready`` if the System leaves ``ready`` first. It cannot be reprovisioned.
        """
        return await _authorize_ssh_key(
            pool, current_context(), system_id, public_key, resolver=resolver
        )


def _register_systems_list(app: FastMCP, pool: AsyncConnectionPool) -> None:
    @app.tool(
        name="systems.list",
        annotations=_docmeta.read_only(),
        meta={"maturity": "implemented"},
    )
    async def systems_list(
        request: Annotated[
            _SystemsListPayload | None,
            Field(description="Systems list filters and pagination request."),
        ] = None,
    ) -> ToolResponse:
        """List the caller's Systems, filterable by allocation/state/shape/PCIe. Requires viewer.

        Keyset-paginated: when ``data.truncated`` is true, pass ``data.next_cursor`` back as
        ``request.cursor`` for the next page.
        """
        return await _list_systems(
            pool,
            current_context(),
            (request or _SystemsListPayload()).to_list_request(),
        )


def _register_systems_profile_examples(app: FastMCP, resolver: ProviderResolver) -> None:
    @app.tool(
        name="systems.profile_examples",
        annotations=_docmeta.read_only(),
        meta={"maturity": "implemented"},
    )
    async def systems_profile_examples() -> ToolResponse:
        """Return example profiles per configured provider. Requires a token.

        An operational provider returns a ready-to-edit profile. BYO returns status=unavailable
        with data.provider='byo-host', data.available=false, data.profile=null and a note:
        provisioning is unavailable in this build. Do not use another provider's profile for it.
        """
        # Auth-only (ADR-0117): the verifier already gated the transport; enforce token presence as
        # defence-in-depth. No platform/project gate, no audit — the projection is non-sensitive
        # inventory identifiers only (ADR-0124).
        current_context()
        return _build_profile_examples(_load_inventory_for_examples(), resolver.registered_kinds())


def _register_systems_teardown(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="systems.teardown",
        annotations=_docmeta.destructive(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def systems_teardown(
        system_id: Annotated[str, Field(description="The System to tear down.")],
        idempotency_key: Annotated[
            str | None,
            Field(
                description=(
                    "Replay-safe key; a repeated key returns the prior envelope unless a new "
                    "external-boot history routes teardown through its recorded authority."
                )
            ),
        ] = None,
    ) -> ToolResponse:
        """Enqueue teardown for a System. Requires admin on the System's project.

        Teardown drives the System to `torn_down` but leaves its Allocation `active`; once the
        teardown job succeeds, release the freed Allocation with `allocations.release` (the
        completed job and the already-`torn_down` replay both name it in
        `suggested_next_actions`). If this System has external-boot history, the returned teardown
        job is authority-marked and the authority destroys its private artifacts before the
        durable terminal record commits. The authority route must remain configured; otherwise the
        tool returns `configuration_error` and enqueues no ordinary teardown job. A System without
        external-boot history may be torn down while it is `reprovisioning`: the job waits for a
        provider call that is already running. The rebuild may still finish first.

        Ordinary teardown permits one automatic recovery admission per current request after
        worker-confirmed retryable exhaustion or reaper-confirmed lease exhaustion, using the
        job's existing attempt budget. This
        is a durable admission limit, with no timed retry promise. Terminal or unknown failures
        and `teardown_automatic_replay_exhausted` stop automatic recovery. Inspect the job's
        failure details, correct the cause, then call systems.teardown with a new or omitted
        idempotency_key and poll jobs.wait; the original key replays its recorded response.
        A live job replay preserves its allowance; an actual explicit restart of a failed or
        canceled job resets it. This call restarts a canceled ordinary teardown. By itself it
        restarts only if it was canceled before the allocation ended, once, after that end.
        """
        return await _teardown_system(
            pool, current_context(), system_id, idempotency_key=idempotency_key, resolver=resolver
        )


def _register_systems_reprovision(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="systems.reprovision",
        annotations=_docmeta.mutating(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def systems_reprovision(
        system_id: Annotated[str, Field(description="The ready System to reprovision in place.")],
        profile: Annotated[
            ProvisioningProfile,
            Field(description="New provisioning profile to re-stage on the READY System."),
        ],
        idempotency_key: Annotated[
            str | None,
            Field(description="Replay-safe key; a repeated key returns the prior envelope."),
        ] = None,
    ) -> ToolResponse:
        """Enqueue in-place reprovision for a ready System; not for creating a new System —
        use `systems.provision` instead. Requires contributor on the System's project (no
        destructive_ops opt-in).

        0.6.0 refuses (`capability_unsupported`) a System on a remote-libvirt host and a ppc64le
        profile that asks for fadump; the System stays `ready`. A System that the provider-host
        authority owns is refused before that, with `conflict` (`reason:
        authority_system_reprovision_unsupported`).

        Sizes (`vcpu`, `memory_mb`, `disk_gb`) follow the rules of `systems.provision`: omitted ones
        are filled from the System's Allocation, a different size is refused `configuration_error`,
        and an Allocation without recorded sizes needs all three. A refusal leaves the System
        unchanged.

        The System's resource kind is fixed by its allocation, so a profile whose `provider`
        section names a different kind is rejected `configuration_error` before the System
        leaves `ready`, naming both; keep the section the System was provisioned with.

        On local-libvirt the job succeeds, and the System returns to `ready`, only after the
        rebuilt guest's first boot writes its readiness marker to the console — minutes on KVM,
        longer on an emulated arch. A guest that crashes or never writes it ends `failed` with
        `provisioning_failure`.

        A `crashing` System is accepted too, once its `control.force_crash` job has ended. **This
        destroys all evidence in the old guest**, including a dump that is still being written, so
        read the console first. Until the job has ended the call is refused with `conflict`
        (`reason: crash_in_progress`). A `crashed` System cannot be reprovisioned.

        A `ready` System whose teardown job is queued or running is refused with `conflict`
        (`reason: teardown_in_progress`) and left unchanged. The teardown normally ends the
        System; reprovision only if `systems.get` shows it still `ready` after the teardown job
        failed or was canceled.

        Re-applying a profile the System applied before runs a fresh attempt of that
        profile's job.

        Refused with `configuration_error` (`reason: provider_change_not_recoverable`), and the
        System stays `ready`, on a provider that cannot yet report whether an interrupted change
        has ended. Also refused, with `conflict` (`reason:
        external_boot_reprovision_not_supported`), if the provider-host authority still owns the
        System's domain after an external boot. Tear it down and provision another.

        If the job ends before the rebuild does, for example because it was canceled, the System
        becomes `failed` (`reprovision_incomplete` unless the job has a better reason). A teardown
        of what the rebuild left is queued, unless the rebuild had changed nothing, it is unknown
        whether the old guest was removed, or the System already has a teardown job. In those
        cases, and after a provider error, call `systems.teardown`.
        """
        ctx = current_context()
        try:
            assert_kind_composed(profile.provider.kind, resolver.registered_kinds())
        except CategorizedError as exc:
            return ToolResponse.failure_from_error(system_id, exc)
        return await with_runtime_for_system(
            pool,
            resolver,
            ctx,
            system_id,
            lambda runtime: _admin_handlers(runtime).reprovision_system(
                pool,
                ctx,
                system_id=system_id,
                profile=dump_profile(profile),
                idempotency_key=idempotency_key,
            ),
            required_role=Role.CONTRIBUTOR,
        )


_SNAPSHOT_NAME_DESCRIPTION = (
    f"Checkpoint label, unique per System: 1..{_SNAPSHOT_NAME_MAX_LEN} characters of letters, "
    "digits, '.', '_', '-'. Reuse is guarded — capturing over an existing available checkpoint is "
    "rejected (systems.delete_snapshot it first); a failed one is auto-reclaimed."
)


def _register_systems_snapshot(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="systems.snapshot",
        annotations=_docmeta.mutating(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def systems_snapshot(
        system_id: Annotated[str, Field(description="The READY System to checkpoint.")],
        name: Annotated[str, Field(description=_SNAPSHOT_NAME_DESCRIPTION)],
        include_memory: Annotated[
            bool,
            Field(
                description="Capture live RAM+CPU as well as disk (default true), so "
                "systems.restore can resume the guest exactly where it was — including a paused "
                "restore for a debugger attach. Set false for a disk-only checkpoint (smaller, "
                "faster); restoring a disk-only checkpoint rolls back the filesystem and reboots "
                "the guest, and cannot be pause-restored."
            ),
        ] = True,
    ) -> ToolResponse:
        """Checkpoint a READY System's disk (and, by default, live RAM+CPU) so you can roll it
        back later with `systems.restore` — capture a fully-configured guest once, then restore in
        seconds between reproducer attempts instead of reprovisioning. Requires contributor.
        Allowed during a live run (snapshotting mid-debug is the point); a RAM capture briefly
        pauses the guest while its memory is written, so an in-flight SSH stalls then resumes.
        Enqueues a job and returns `{job_id, status: queued}` — poll `jobs.wait` until it is
        `succeeded`, then the checkpoint is listed by `systems.list_snapshots`. The System stays
        READY throughout.

        0.6.0 switches this off for ppc64le guests and remote-libvirt hosts
        (`capability_unsupported`)."""
        ctx = current_context()
        return await with_runtime_for_system(
            pool,
            resolver,
            ctx,
            system_id,
            lambda runtime: _snapshot_system(
                pool, ctx, runtime, system_id=system_id, name=name, include_memory=include_memory
            ),
            required_role=Role.CONTRIBUTOR,
        )


def _register_systems_restore(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="systems.restore",
        annotations=_docmeta.mutating(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def systems_restore(
        system_id: Annotated[str, Field(description="The READY System to roll back.")],
        name: Annotated[
            str, Field(description="An existing available checkpoint from systems.list_snapshots.")
        ],
        start_paused: Annotated[
            bool,
            Field(
                description="Leave the guest suspended after the revert instead of running it, so "
                "you can attach a gdbstub `debug.start_session` and set breakpoints before "
                'execution resumes; resume with `control.power(action="resume")`. Requires a '
                "RAM+CPU (include_memory) checkpoint — rejected against a disk-only one. Default "
                "false runs the guest immediately."
            ),
        ] = False,
    ) -> ToolResponse:
        """Roll a READY System back to a named checkpoint. Requires contributor. Refused while a
        run holds the System, while a snapshot capture/restore/delete is in progress, or while a
        debug session is attached (end it first, then attach a fresh session after the restore) —
        each would be corrupted by the revert. A RAM+CPU checkpoint resumes the guest exactly
        where it was; a disk-only checkpoint rolls back the filesystem and reboots (so
        `start_paused` is rejected for it). Enqueues a job and returns `{job_id, status: queued}` —
        poll `jobs.wait`. With `start_paused=true` the System lands PAUSED for a gdbstub attach
        (drgn-live over SSH does not work on a paused guest; use `debug.*`); resume it with
        `control.power(action="resume")`.

        0.6.0 switches this off for ppc64le guests and remote-libvirt hosts
        (`capability_unsupported`)."""
        ctx = current_context()
        return await with_runtime_for_system(
            pool,
            resolver,
            ctx,
            system_id,
            lambda runtime: _restore_system(
                pool, ctx, runtime, system_id=system_id, name=name, start_paused=start_paused
            ),
            required_role=Role.CONTRIBUTOR,
        )


def _register_systems_list_snapshots(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="systems.list_snapshots",
        annotations=_docmeta.read_only(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def systems_list_snapshots(
        system_id: Annotated[str, Field(description="The System whose checkpoints to list.")],
    ) -> ToolResponse:
        """List a System's checkpoints newest first — each item carries `name`, `state`
        (`creating`/`available`/`failed`), `include_memory`, and `created_at`. Requires viewer.
        Only an `available` checkpoint can be restored. Returns an empty collection for a System
        with none."""
        ctx = current_context()
        return await with_runtime_for_system(
            pool,
            resolver,
            ctx,
            system_id,
            lambda runtime: _list_snapshots(pool, ctx, runtime, system_id=system_id),
            required_role=Role.VIEWER,
        )


def _register_systems_delete_snapshot(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="systems.delete_snapshot",
        annotations=_docmeta.mutating(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def systems_delete_snapshot(
        system_id: Annotated[str, Field(description="The System whose checkpoint to delete.")],
        name: Annotated[str, Field(description="The checkpoint to delete, freeing its name+disk.")],
    ) -> ToolResponse:
        """Delete a System's checkpoint, freeing its name for reuse and reclaiming its disk before
        teardown. Requires contributor. Refused for a `creating` checkpoint (cancel the capture
        first) or while the System is being restored. Enqueues a job and returns
        `{job_id, status: queued}` — poll `jobs.wait`; freeing a large RAM checkpoint takes time,
        so this is a background op.

        0.6.0 switches this off for ppc64le guests and remote-libvirt hosts
        (`capability_unsupported`)."""
        ctx = current_context()
        return await with_runtime_for_system(
            pool,
            resolver,
            ctx,
            system_id,
            lambda runtime: _delete_snapshot(pool, ctx, runtime, system_id=system_id, name=name),
            required_role=Role.CONTRIBUTOR,
        )


_HOTPLUG_LIMITS = (
    f"Limits: a System holds at most {DEVICE_LIMIT} device rows in any state, counted per System "
    "(a ninth plug is refused `conflict`, `reason: device_limit`, `data.limit`; un-plug a "
    "`failed`, `lost` or `attached` row to make room). The window bounds observation per "
    "attempt, in seconds on the worker's monotonic clock from provider-step start (queue "
    "and System-lock wait excluded). `systems.list_devices` shows the absolute "
    "`settle_deadline` against its `server_time`. Expiry stops further observation. A started "
    "mutation, including disk absence cleanup, retains the System lock until it finishes, "
    "so settlement may be later. A definitive completed outcome is recorded; an outcome still "
    "pending at expiry fails `control_failure` (`reason: settle_timeout`); the row becomes "
    "`failed` with available recovery evidence. Call `systems.list_devices`, then "
    "`systems.unplug_device` (safe to repeat) or plug again."
)

_HOTPLUG_ADMISSION = (
    "READY Systems only (`conflict`, `reason: system_not_ready` otherwise). Refused `conflict` "
    "with `reason: device_op_in_flight` while another plug, un-plug or forced un-plug job is "
    "queued or running on the System; `control.power`, `systems.snapshot`, `systems.restore` and "
    "`systems.reprovision` are refused the same way while a device job is active "
    "(`systems.teardown` is not). A provider that cannot hot-plug the kind is refused "
    "`configuration_error` (`reason: capability_unsupported`, `data.supported`); "
    "`systems.get` reports `data.hotplug_devices` and `data.forced_unplug_devices`."
)


def _with_hotplug_limits(
    *, window_s: float
) -> Callable[[Callable[..., Awaitable[ToolResponse]]], Callable[..., Awaitable[ToolResponse]]]:
    """Interpolate the shared admission/limit text and the enforced window into the docstring.

    Applied under ``@app.tool`` so FastMCP reads the finished text.
    """

    def apply(
        func: Callable[..., Awaitable[ToolResponse]],
    ) -> Callable[..., Awaitable[ToolResponse]]:
        if func.__doc__ is None:
            raise AssertionError("systems device wrapper must have a docstring")
        func.__doc__ = (
            func.__doc__.replace("__WINDOW__", f"{window_s:g} s")
            .replace("__ADMISSION__", _HOTPLUG_ADMISSION)
            .replace("__LIMITS__", _HOTPLUG_LIMITS)
        )
        return func

    return apply


def _register_systems_plug_device(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="systems.plug_device",
        annotations=_docmeta.mutating(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    @_with_hotplug_limits(window_s=PLUG_WINDOW_S)
    async def systems_plug_device(
        system_id: Annotated[str, Field(description="The READY System to add a device to.")],
        kind: Annotated[
            str,
            Field(
                description="Device kind: `nic` (a network interface) or `disk` (a new, empty "
                "scratch disk that kdive creates and removes). Anything else is "
                "`configuration_error`, `reason: invalid_kind`."
            ),
        ],
        network: Annotated[
            str | None,
            Field(
                description=f"nic only: the provider network to attach to, 1..{NETWORK_MAX_LEN} "
                "characters of letters, digits, '.', '_', '-'. Omit for the provider default. "
                "Passing it with kind=disk is `parameter_mismatch`; a bad value is "
                "`invalid_network`; a network the provider does not know fails the job "
                "`configuration_error` (`reason: unknown_network`)."
            ),
        ] = None,
        size_gb: Annotated[
            int | None,
            Field(
                description=f"disk only, required: size in gigabytes, an integer "
                f"{DISK_MIN_GB}..{DISK_MAX_GB} (one device). Out of range or missing is "
                "`invalid_size`; passing it with kind=nic is `parameter_mismatch`."
            ),
        ] = None,
        idempotency_key: Annotated[
            str | None,
            Field(
                description="Replay-safe key; a repeated key returns the prior envelope with the "
                "same device_id. Without a key every call plugs a new device."
            ),
        ] = None,
    ) -> ToolResponse:
        """Hot-plug a NIC or a new scratch disk into a running READY System, so a driver can be
        tested against a device appearing live. Requires contributor. Enqueues a job and returns
        `status: running` with `data.job_id`, `data.device_id`, `data.kind`, `data.state:
        plugging` and `data.settle_timeout_s` (__WINDOW__); poll `jobs.wait` with the job
        id, then read the result with `systems.list_devices` (`attached` on success, `failed`
        with `detail` otherwise). The device is live-only: a power OFF or cycle and a snapshot
        restore turn `attached` rows into `lost`, and the boot disk and SSH NIC are never
        listed or touched. Not cancelable once enqueued. __ADMISSION__ __LIMITS__

        0.6.0 switches this off for ppc64le guests and remote-libvirt hosts
        (`capability_unsupported`)."""
        ctx = current_context()
        return await with_runtime_for_system(
            pool,
            resolver,
            ctx,
            system_id,
            lambda runtime: _plug_device(
                pool,
                ctx,
                runtime,
                system_id=system_id,
                kind=kind,
                network=network,
                size_gb=size_gb,
                idempotency_key=idempotency_key,
            ),
            required_role=Role.CONTRIBUTOR,
        )


def _register_systems_unplug_device(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="systems.unplug_device",
        annotations=_docmeta.mutating(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    @_with_hotplug_limits(window_s=UNPLUG_WINDOW_S)
    async def systems_unplug_device(
        system_id: Annotated[str, Field(description="The READY System that holds the device.")],
        device_id: Annotated[
            str,
            Field(
                description="A device_id from systems.plug_device or systems.list_devices; an id "
                "that is not a device of this System is `not_found`. Only `attached`, `failed` "
                "and `lost` rows can be un-plugged."
            ),
        ],
        idempotency_key: Annotated[
            str | None,
            Field(
                description="Replay-safe key; a repeated key returns the prior envelope. Without "
                "a key a retry after a finished job enqueues fresh work."
            ),
        ] = None,
    ) -> ToolResponse:
        """Gracefully remove a device that systems.plug_device added, freeing a scratch disk's
        storage once it is gone; never forced, so a guest that is using the device can refuse.
        Requires contributor. Enqueues a job and returns `status: running` with `data.job_id`,
        `data.device_id`, `data.state: unplugging` and `data.settle_timeout_s`
        (__WINDOW__); poll `jobs.wait`, then `systems.list_devices`: on success the row is
        gone. If the guest or HMC refuses (`unplug_refused`), the row returns to the state it
        started from and the job fails `control_failure`; the device stays in the guest. Repeating
        the call on a `failed` or `lost` row is safe and clears it once the device is gone. Not
        cancelable once enqueued. __ADMISSION__ __LIMITS__

        0.6.0 switches this off for ppc64le guests and remote-libvirt hosts
        (`capability_unsupported`)."""
        ctx = current_context()
        return await with_runtime_for_system(
            pool,
            resolver,
            ctx,
            system_id,
            lambda runtime: _unplug_device(
                pool,
                ctx,
                runtime,
                system_id=system_id,
                device_id=device_id,
                idempotency_key=idempotency_key,
            ),
            required_role=Role.CONTRIBUTOR,
        )


def _register_systems_force_unplug_device(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="systems.force_unplug_device",
        annotations=_docmeta.destructive(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    @_with_hotplug_limits(window_s=UNPLUG_WINDOW_S)
    async def systems_force_unplug_device(
        system_id: Annotated[str, Field(description="The READY System that holds the device.")],
        device_id: Annotated[
            str,
            Field(
                description="A device_id from systems.plug_device or systems.list_devices; an id "
                "that is not a device of this System is `not_found`. Only `attached` and `failed` "
                "rows can be forced; a `lost` row is `device_not_forceable`."
            ),
        ],
        idempotency_key: Annotated[
            str | None,
            Field(
                description="Replay-safe key; a repeated key returns the prior envelope, but only "
                "while the caller still passes the gate. Without a key a retry after a finished "
                "job enqueues fresh work."
            ),
        ] = None,
    ) -> ToolResponse:
        """Forcibly remove a device that systems.plug_device added, without waiting for the guest
        to release it, so a driver can be tested against a device vanishing under it. DESTRUCTIVE:
        it can wedge or crash the guest. Requires the project's admin role AND the System's
        provisioning profile opting in (`destructive_ops: ["force_unplug_device"]`); a denial
        names every missing factor (`authorization_denied`, `data.missing_checks`) and is
        audited. Only the fault-inject provider forces an un-plug today: local-libvirt and
        remote-libvirt advertise no forced kind and answer `configuration_error` (`reason:
        capability_unsupported`), even with the opt-in; `systems.get` reports
        `data.forced_unplug_devices`. Enqueues a job and returns `status: running` with
        `data.job_id`, `data.device_id`, `data.kind`, `data.state: unplugging`,
        `data.settle_timeout_s` (__WINDOW__) and `data.forced: true`; poll `jobs.wait`, then
        `systems.list_devices`: on success the row is gone. If the provider refuses
        (`unplug_refused`), the row returns to the state it started from and the job fails
        `control_failure`. A `lost` row is refused `conflict` (`reason: device_not_forceable`):
        clear it with `systems.unplug_device`. Not cancelable once enqueued. __ADMISSION__
        __LIMITS__

        0.6.0 switches this off for ppc64le guests and remote-libvirt hosts
        (`capability_unsupported`)."""
        ctx = current_context()
        return await with_runtime_for_system(
            pool,
            resolver,
            ctx,
            system_id,
            lambda runtime: _force_unplug_device(
                pool,
                ctx,
                runtime,
                resolver,
                system_id=system_id,
                device_id=device_id,
                idempotency_key=idempotency_key,
            ),
            # Membership only: the destructive-operation gate judges the admin role.
            required_role=Role.VIEWER,
        )


def _register_systems_list_devices(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="systems.list_devices",
        annotations=_docmeta.read_only(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def systems_list_devices(
        system_id: Annotated[str, Field(description="The System whose devices to list.")],
    ) -> ToolResponse:
        """List the devices kdive hot-plugged into a System (a database read, no provider
        call). Requires viewer. `data` carries `devices`, `device_count`, `device_limit` (8)
        and `server_time`. Each device has `device_id`, `kind`, `state` (`plugging`, `attached`,
        `unplugging`, `failed`, `lost`), `network`, `size_gb`, `identity` (`mac` for a nic,
        `serial` for a disk; empty until attached), `detail` (redacted provider text, set on
        `failed`), `settle_deadline` (ISO-8601 UTC; set only while `plugging` or `unplugging`
        and the job has started, else null; compare it with `server_time`, not your own clock),
        `created_at` and `updated_at`. `lost` means a power OFF/cycle or snapshot restore
        replaced the running guest: un-plug the row to clear it. The boot disk and SSH NIC are
        never listed. Refused `configuration_error` (`capability_unsupported`) on a provider
        that cannot hot-plug."""
        ctx = current_context()
        return await with_runtime_for_system(
            pool,
            resolver,
            ctx,
            system_id,
            lambda runtime: _list_devices(pool, ctx, runtime, system_id=system_id),
            required_role=Role.VIEWER,
        )


def _register_systems_resolve_external_boot_conflict(
    app: FastMCP, pool: AsyncConnectionPool, resolver: ProviderResolver
) -> None:
    @app.tool(
        name="systems.resolve_external_boot_conflict",
        annotations=_docmeta.mutating(),
        meta=_docmeta.maturity_meta("implemented"),
    )
    async def systems_resolve_external_boot_conflict(
        system_id: Annotated[
            str,
            Field(description="The System whose external-boot recovery conflict to resolve."),
        ],
        operation: Annotated[
            str,
            Field(
                description=(
                    "The resolution to apply; the only accepted value is "
                    f"'{_SUPPORTED_RESOLUTION_OPERATION}', which puts the recorded source "
                    "state back."
                )
            ),
        ],
        observed_identity: Annotated[
            str,
            Field(
                max_length=_MAX_OBSERVED_IDENTITY_LENGTH,
                description=(
                    "The composite state identity from your most recent systems.get "
                    "(data.external_boot_conflict.composite_state, shown to admins), as "
                    "'sha256:<64 lowercase hex>'. It is durably bound to the request; the worker "
                    "must freshly observe and match this exact identity before changing state."
                ),
            ),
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
        """Enqueue an idempotent recovery-conflict resolution job.

        This call checks your role, the `operation` and `observed_identity` you passed, the
        System-wide external-boot admission matrix, and the System's durable provider-authority
        binding. It returns a queued job. Repeating the exact System, operation, and observed
        identity returns that same job. The worker freshly observes provider state and changes
        the activation only when the identity still matches; otherwise the job fails and leaves
        the conflict and its evidence intact. Poll with `jobs.wait`.

        `data.recovery_readiness_deadline` is an absolute server-clock timestamp for this
        request's recovery job. For local libvirt it contains the configured console readiness
        window, scaled for TCG; other providers retain their own deadline. Expiry fails the job
        without renewing it. Read `data.external_boot_conflict.composite_state` from
        `systems.get` for a fresh composite identity, then submit a
        new `systems.resolve_external_boot_conflict` request with a new idempotency key, or use
        `systems.teardown` if recovery is unavailable. The same key replays the original job.
        `systems.get` shows `data.external_boot_conflict` only while the activation is in
        `recovery_conflict`, so resubmit only while it is present. A job that fails after it has
        begun the recovery usually ends the activation in `recovery_failed`, where only
        `systems.teardown` applies; a `conflict` failure instead returns it to
        `recovery_conflict`. If the block is absent, a resubmission with a new idempotency key is
        refused and its error names the state in `data.activation_state`.

        Requires admin on the System's project. Only an activation in `recovery_conflict` is
        admissible. `runs.get` reports the owning Run's current state; `systems.teardown` remains
        the recovery action when the conflict cannot be resolved.

        In 0.6.0 new activations are refused on ppc64le; recovery stays available.
        """
        return await _resolve_conflict(
            pool,
            current_context(),
            resolver=resolver,
            system_id=system_id,
            operation=operation,
            observed_identity=observed_identity,
            idempotency_key=idempotency_key,
        )
