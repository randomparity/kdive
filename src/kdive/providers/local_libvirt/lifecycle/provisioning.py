"""Local-libvirt Provisioning plane: define/start and destroy/undefine a tagged domain (ADR-0025).

`LocalLibvirtProvisioning` renders a domain XML from a `ProvisioningProfile` (tagged with the
System id in the kdive metadata element discovery reads), `defineXML`+`create`s it on
`provision` (then waits for the first boot's readiness marker, ADR-0680), and
`destroy`+`undefine`s it idempotently on `teardown`, over an injected
connection factory (unit tests never touch a real host; the real `libvirt.open` adapter is
`live_vm`-only). It owns no Postgres — the `systems.*` handlers drive the state machine.

Storage file lifecycle is delegated to ``lifecycle.storage`` and pure XML rendering to
``lifecycle.xml``. This facade owns materialization, libvirt define/start, and teardown
orchestration.
"""

from __future__ import annotations

import logging
import math
import socket
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID

import libvirt
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring as _safe_fromstring

import kdive.config as config
from kdive.components.references import (
    ArtifactComponentRef,
    CatalogComponentRef,
    LocalComponentRef,
)
from kdive.config.core_settings import INSTALL_STAGING
from kdive.domain.catalog.resource_capabilities import (
    GUEST_ARCHES_KEY,
    ResourceCapabilities,
    resolve_accel_emulator,
)
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.external_boot_values import RootSpecV1
from kdive.domain.platform.arch_traits import SUPPORTED_ARCHES
from kdive.profiles.provisioning import (
    ProvisioningProfile,
    RootfsSource,
    _UploadRootfs,
    validate_rootfs_reference,
)
from kdive.providers.local_libvirt.lifecycle.boot.owned_domain import require_owned_domain
from kdive.providers.local_libvirt.lifecycle.boot.readiness import (
    Readiness,
    _real_readiness,
    boot_window_polls,
    poll_readiness,
    readiness_failure_details,
)
from kdive.providers.local_libvirt.lifecycle.deadlines import tcg_deadline_multiplier
from kdive.providers.local_libvirt.lifecycle.rootfs.baseline_kernel import (
    BaselineKernel,
    ExtractBaselineKernel,
    _real_extract_baseline_kernel,
)
from kdive.providers.local_libvirt.lifecycle.rootfs.materialize import (
    CatalogFetch,
    MaterializableRootfsRef,
    RootfsMaterializationContext,
    RootfsUploadContext,
    UploadFetch,
    materialize_rootfs_base,
)
from kdive.providers.local_libvirt.lifecycle.rootfs.overlay_customize import OverlayCustomizer
from kdive.providers.local_libvirt.lifecycle.rootfs.rootfs_catalog_fetch import (
    rootfs_catalog_fetch_from_env,
)
from kdive.providers.local_libvirt.lifecycle.rootfs.upload_acquisition import (
    UploadObjectStore,
    rootfs_upload_fetch_from_env,
)
from kdive.providers.local_libvirt.lifecycle.storage import (
    UPLOADS_DIR,
    ProvisioningFiles,
    overlay_path,
    rootfs_dir,
)
from kdive.providers.local_libvirt.lifecycle.xml import render_domain_xml
from kdive.providers.local_libvirt.settings import LIBVIRT_BOOT_WINDOW_S, LIBVIRT_URI
from kdive.providers.ports.lifecycle import provision_leftovers_refusal
from kdive.providers.shared.host_cpu import host_cpu_dict
from kdive.providers.shared.libvirt_xml import (
    parse_domain_resolved_cpu,
    parse_guest_arches,
    parse_host_capabilities_cpu,
    recorded_gdb_port_from_root,
    recorded_ssh_port_from_root,
)
from kdive.providers.shared.runtime_paths import console_log_path, domain_name_for
from kdive.serialization import JsonValue
from kdive.store.assembly import UNCONFIGURED_OBJECT_STORE

__all__ = [
    "LocalLibvirtProvisioning",
    "ProvisioningFiles",
    "console_log_path",
    "domain_name_for",
    "overlay_path",
    "render_domain_xml",
]

_log = logging.getLogger(__name__)


class _LibvirtDomain(Protocol):
    def create(self) -> int: ...
    def isActive(self) -> int: ...  # noqa: N802 - mirrors the libvirt binding name
    def destroy(self) -> int: ...
    def undefine(self) -> int: ...
    def undefineFlags(self, flags: int) -> int: ...  # noqa: N802 - mirrors the binding name
    def XMLDesc(self, flags: int) -> str: ...  # noqa: N802 - mirrors the libvirt binding name


class _LibvirtConn(Protocol):
    def defineXML(self, xml: str) -> _LibvirtDomain: ...
    def lookupByName(self, name: str) -> _LibvirtDomain: ...
    def getCapabilities(self) -> str: ...
    def close(self) -> int: ...


type Connect = Callable[[], _LibvirtConn]
type FreePort = Callable[[], int]


def _bind_probe_free_port() -> int:  # pragma: no cover - live_vm
    """Bind a loopback socket to port 0 and return the OS-assigned port (then release it).

    The brief release-then-rebind window is accepted (loopback, single-host, single-attach): a
    collision surfaces as a clean domain-start failure the transactional ``provision`` already
    handles (ADR-0210 §2).
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _close(conn: _LibvirtConn) -> None:
    """Close a libvirt connection, swallowing a close-time error (best-effort cleanup)."""
    try:
        conn.close()
    except libvirt.libvirtError:
        _log.warning("libvirt connection close failed; continuing", exc_info=True)


def _parse_recorded_domain_xml(xml: str, *, domain_name: str, port_name: str) -> ET.Element:
    try:
        return _safe_fromstring(xml)
    except (ET.ParseError, DefusedXmlException) as exc:
        raise CategorizedError(
            f"malformed libvirt domain XML reading the recorded {port_name} port",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"domain": domain_name},
        ) from exc


# The rootfs resolution seam. ``job_id`` is the provision job the resolution runs under, threaded
# through so the ``upload`` lane's fetch lease can be fenced on its holder (ADR-0522, #1740); it is
# ``None`` on the admission-time validation lane, which owns no job.
class MaterializeRootfs(Protocol):
    # Positional-only for the first three: they were a bare ``Callable`` before ``job_id`` forced a
    # Protocol, and every existing call site (and test double) passes them by position under its own
    # parameter names. Naming them here would newly bind those names into the contract.
    def __call__(
        self, rootfs: RootfsSource, system_id: UUID, arch: str, /, *, job_id: UUID | None
    ) -> str: ...


def _materializable_rootfs(rootfs: RootfsSource) -> MaterializableRootfsRef:
    if isinstance(rootfs, LocalComponentRef | CatalogComponentRef | _UploadRootfs):
        return rootfs
    if isinstance(rootfs, ArtifactComponentRef):
        raise CategorizedError(
            "artifact-backed rootfs materialization is not wired yet",
            category=ErrorCategory.MISSING_DEPENDENCY,
        )
    raise CategorizedError(
        "unsupported rootfs component reference",
        category=ErrorCategory.CONFIGURATION_ERROR,
    )


@dataclass(frozen=True, slots=True)
class _MaterializedPreExistence:
    """Which per-System host artifacts existed before ``provision`` materialized them (ADR-0435).

    The failure reclaim removes only what this call creates, so a pre-existing artifact — which may
    back a live or recoverable prior attempt — is preserved (mirrors the overlay's
    create-only-when-absent contract, ADR-0060). The uploaded rootfs base is **not** tracked here:
    it is a shared, investigation-owned base (ADR-0441) reclaimed only by the reconciler sweeps, so
    a failing provision must never unlink it out from under a concurrently-booting sibling.
    """

    overlay: bool
    baseline: bool


class LocalLibvirtProvisioning:
    """The realized provisioning port for the local libvirt host."""

    def __init__(
        self,
        *,
        connect: Connect,
        files: ProvisioningFiles | None = None,
        allowed_roots: list[Path] | None = None,
        materialize_rootfs: MaterializeRootfs | None = None,
        catalog_fetch: CatalogFetch | None = None,
        upload_fetch: UploadFetch | None = None,
        free_port: FreePort | None = None,
        extract_baseline_kernel: ExtractBaselineKernel | None = None,
        before_extract_baseline: Callable[[BaselineKernel], None] | None = None,
        guest_egress: bool = False,
        first_boot_readiness: Readiness | None = None,
        clock: Callable[[], float] = time.monotonic,
        authority_base: bool = False,
    ) -> None:
        self._connect = connect
        self._files = files or ProvisioningFiles()
        self._allowed_roots = allowed_roots or [Path(rootfs_dir())]
        self._catalog_fetch = catalog_fetch
        self._upload_fetch = upload_fetch
        self._materialize_rootfs = materialize_rootfs or self._materialize_rootfs_base
        self._free_port = free_port or _bind_probe_free_port
        self._extract_baseline_kernel = extract_baseline_kernel or _real_extract_baseline_kernel
        self._before_extract_baseline = before_extract_baseline
        # Operator-resolved egress policy for the SSH-forward NIC (ADR-0313, #1031). Default False
        # keeps restrict=on; composition binds the per-Resource value via rebind_for_resource.
        self._guest_egress = guest_egress
        # The first-boot readiness probe (ADR-0680). None — every direct construction, including
        # the authority lane, which proves boot_ready itself — means provision does not wait.
        self._first_boot_readiness = first_boot_readiness
        self._clock = clock
        # Only the authority lane (ADR-0623) sets this: its staged base must not be relabelled.
        self._authority_base = authority_base

    @classmethod
    def from_env(
        cls,
        *,
        store: UploadObjectStore = UNCONFIGURED_OBJECT_STORE,
        guest_egress: bool = False,
    ) -> LocalLibvirtProvisioning:
        """Build from ``KDIVE_LIBVIRT_URI`` (default ``qemu:///system``); does not connect.

        Wires the ``catalog`` rootfs lane (ADR-0228): the catalog fetch lazily opens its own DB
        connection + object store per call. The ``upload`` rootfs lane captures the injected,
        process-assembled object store and lazily opens its DB connection per call. Constructing
        the provisioner opens neither connection.

        ``guest_egress`` (ADR-0313, #1031) is the operator-resolved egress opt-in for the local
        Resource this provisioner serves; the host-agnostic default is ``False`` (``restrict=on``).
        """
        host_uri = config.require(LIBVIRT_URI)
        allowed_roots = [Path(rootfs_dir())]
        # `virConnect` structurally satisfies the narrow `_LibvirtConn` Protocol (only
        # `defineXML`/`lookupByName`), so no suppression is needed at this seam.
        return cls(
            connect=lambda: libvirt.open(host_uri),
            files=ProvisioningFiles(install_staging_root=config.require(INSTALL_STAGING)),
            allowed_roots=allowed_roots,
            catalog_fetch=rootfs_catalog_fetch_from_env(allowed_roots),
            upload_fetch=rootfs_upload_fetch_from_env(store),
            guest_egress=guest_egress,
            first_boot_readiness=_real_readiness,
        )

    def provision(
        self,
        system_id: UUID,
        profile: ProvisioningProfile,
        *,
        overlay_customizers: tuple[OverlayCustomizer, ...] = (),
        bootstrap_pubkey: str | None = None,
        job_id: UUID | None = None,
        selected_gdb_port: int | None = None,
        selected_ssh_port: int | None = None,
        before_extract_baseline: Callable[[BaselineKernel], None] | None = None,
        expected_guest_arch: tuple[str, str | None] | None = None,
        root_spec: RootSpecV1 | None = None,
    ) -> str:
        """Define and start the tagged domain, wait for its first boot to be ready; return its name.

        With the first-boot readiness seam wired (``from_env``), provision returns only once the
        guest's baseline first boot has written the ``kdive-ready`` marker, so the handler commits
        ``ready`` for a guest that finished booting (ADR-0680). A failure after define/start
        destroys and undefines the domain before the ADR-0435 reclaim.

        ``bootstrap_pubkey`` (ADR-0291) is ignored here: local-libvirt injects the bootstrap key
        pre-boot via ``overlay_customizers`` (the ``virt-customize`` path), not into the running
        guest. It is accepted only to satisfy the ``Provisioner`` port.

        Idempotent: ``defineXML`` redefines an existing domain, and a ``create`` that reports
        the domain is **already running** (``VIR_ERR_OPERATION_INVALID``) is the desired
        post-state, not a failure — so a handler retry after a partial provision does not mark a
        running System failed. The overlay is created only when **absent**: a retry must never
        recreate the overlay a running QEMU holds open (qemu-img would fail the lock or truncate
        the live disk), so a present overlay is left in place (ADR-0060).

        Outside the authority lane it starts by refusing what an earlier provision left: a domain
        of the System's name, its overlay or its baseline directory (#3949). The reuse described
        above therefore applies to the authority lane.

        ``overlay_customizers`` (ADR-0289, #963) run in order against the overlay **only when
        this call created it** — never on the reuse/retry path, so a retry against a running QEMU
        never re-mutates a live disk. A customizer failure reclaims the just-created overlay, like
        any other ``CategorizedError`` raised inside this call.

        Raises:
            CategorizedError: ``CONFLICT`` for a domain of the name that is not the System's, or
                for leftovers of an earlier provision; ``CONFIGURATION_ERROR`` for invalid
                profile/rootfs input, ``MISSING_DEPENDENCY`` for unavailable rootfs
                materialization or ``qemu-img``, ``PROVISIONING_FAILURE`` for domain/rootfs
                creation failures and for a first boot that does not reach its readiness marker
                (details ``first_boot``), or
                ``INFRASTRUCTURE_FAILURE`` for provider control-plane or overlay IO faults.
        """
        del bootstrap_pubkey  # local injects pre-boot via overlay_customizers (ADR-0291)
        if not self._authority_base:
            self._refuse_leftovers(system_id)
        section = profile.provider.local_libvirt
        # Resolve accel/emulator from live capabilities BEFORE creating any artifact (ADR-0340):
        # a fail-closed arch drift or a caps-read fault rejects with zero overlay/baseline and
        # skips the expensive rootfs materialization for a System that cannot be provisioned.
        accel, emulator = self._resolve_guest_arch(profile.arch)
        if expected_guest_arch is not None:
            expected_accel, expected_emulator = expected_guest_arch
            if accel != expected_accel or (accel != "kvm" and emulator != expected_emulator):
                raise CategorizedError(
                    "authority manifest accelerator or emulator differs from live capabilities",
                    category=ErrorCategory.CONFIGURATION_ERROR,
                )
        # Snapshot which host artifacts pre-exist BEFORE materializing anything, so a failure after
        # materialization reclaims only what THIS call creates (ADR-0435): a pre-existing overlay,
        # baseline dir, or staged uploaded rootfs may back a live or recoverable prior attempt.
        pre_existing = self._snapshot_pre_existing(system_id)
        # Each flag flips to "this call created it" immediately BEFORE its creating step, so a
        # failure reclaims exactly the artifacts whose creation was reached (never a step we never
        # got to, never a pre-existing artifact) — ADR-0435. The uploaded rootfs base is a shared,
        # investigation-owned artifact (ADR-0441) and is deliberately NOT in this per-call reclaim.
        baseline_created = overlay_created = started = False
        try:
            gdb_port = self._selected_gdb_port(system_id, profile, selected_gdb_port)
            ssh_port = self._selected_ssh_port(system_id, selected_ssh_port)
            base = self._materialize_rootfs(section.rootfs, system_id, profile.arch, job_id=job_id)
            baseline_created = not pre_existing.baseline
            baseline = self._prepare_baseline_kernel(
                system_id,
                base,
                section.baseline_kernel,
                before_extract_baseline=before_extract_baseline,
                root_spec=root_spec,
            )
            overlay_created = not pre_existing.overlay
            overlay = self._files.prepare_overlay(system_id, base=base, disk_gb=profile.disk_gb)
            # The SSH forward is rendered on every domain (ADR-0281, #937), so the port is
            # always allocated. drgn-live no longer needs a profile credential — it
            # authenticates with the per-System bootstrap key (ADR-0289/0315).
            # Reuse-on-retry (_ssh_port_for) is unchanged.
            if self._guest_egress:
                # Positive, greppable signal for a security-relevant state: the operator opted
                # this resource into guest egress, so the guest NIC renders restrict=off
                # (ADR-0313).
                _log.info(
                    "provisioning System %s with guest egress enabled (restrict=off): "
                    "the guest can reach the network; the network-zone firewall is the "
                    "enforcement boundary",
                    system_id,
                )
            xml = render_domain_xml(  # validates the profile
                system_id,
                profile,
                disk_path=overlay.path,
                gdb_port=gdb_port,
                ssh_port=ssh_port,
                kernel_path=baseline.kernel,
                initrd_path=baseline.initrd,
                root_arguments=baseline.root_arguments,
                guest_egress=self._guest_egress,
                accel=accel,
                emulator=emulator,
                authority_base_path=base if self._authority_base else None,
            )
            if overlay.created:
                for customize in overlay_customizers:
                    customize(overlay.path)
            started = True
            self._define_and_start(xml, system_id)
            if self._first_boot_readiness is not None:
                self._await_first_boot(self._first_boot_readiness, system_id, accel)
        except CategorizedError:
            if started:
                # A failed System keeps no domain (ADR-0680): remove it before the file reclaim.
                self._best_effort_teardown_domain(domain_name_for(system_id))
            self._reclaim_materialized_on_failure(
                system_id,
                overlay=overlay_created,
                baseline=baseline_created,
            )
            raise
        return domain_name_for(system_id)

    def _refuse_leftovers(self, system_id: UUID) -> None:
        """Refuse a foreign domain of the name, then anything an earlier provision left (#3949)."""
        name = domain_name_for(system_id)
        conn = None
        try:
            conn = self._connect()
            domain = self._lookup_existing(conn, name)
            if domain is not None:
                require_owned_domain(domain.XMLDesc(0), name, self._files.overlay_path_for)
        except libvirt.libvirtError as exc:
            raise CategorizedError(
                "libvirt error looking up the System's domain",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"system_id": str(system_id)},
            ) from exc
        finally:
            if conn is not None:
                _close(conn)
        pre_existing = self._snapshot_pre_existing(system_id)
        found = {
            "domain": domain is not None,
            "overlay": pre_existing.overlay,
            "baseline directory": pre_existing.baseline,
        }
        if leftovers := [what for what, present in found.items() if present]:
            raise provision_leftovers_refusal(system_id, leftovers)

    def _await_first_boot(self, readiness: Readiness, system_id: UUID, accel: str) -> None:
        """Wait for the baseline first boot's readiness marker (ADR-0680).

        Bounded like ``runs.boot``: the boot window scaled by ``tcg_deadline_multiplier(accel)``
        (ADR-0341), as both a poll count and a monotonic deadline, so a slow probe cannot stretch
        the wait past the window.

        Raises:
            CategorizedError: ``PROVISIONING_FAILURE`` with ``first_boot`` ``timeout`` when the
                window elapses, or ``not_ready`` when the guest crashes or exits before the
                marker; a probe's own error propagates with its category.
        """
        scale = tcg_deadline_multiplier(accel)
        polls = math.ceil(boot_window_polls() * scale)
        deadline = self._clock() + config.require(LIBVIRT_BOOT_WINDOW_S) * scale
        outcome = poll_readiness(readiness, system_id, polls, deadline=deadline, clock=self._clock)
        result = outcome.result
        if result is not None and result.ok:
            return
        crash = None if result is None else result.crash_signature
        details = readiness_failure_details(system_id, outcome.first_probe_error, crash)
        details["first_boot"] = "timeout" if result is None else "not_ready"
        raise CategorizedError(
            "the guest's first boot did not emit its readiness marker"
            if result is None
            else "the guest's first boot failed before its readiness marker",
            category=ErrorCategory.PROVISIONING_FAILURE,
            details=details,
        )

    def _selected_gdb_port(
        self, system_id: UUID, profile: ProvisioningProfile, selected: int | None
    ) -> int | None:
        if not profile.provider.local_libvirt.debug.gdbstub:
            if selected is not None:
                raise CategorizedError(
                    "a gdbstub-disabled profile cannot select a gdbstub port",
                    category=ErrorCategory.CONFIGURATION_ERROR,
                )
            return None
        return (
            self._validate_selected_port(selected)
            if selected is not None
            else self._gdb_port_for(system_id)
        )

    def _selected_ssh_port(self, system_id: UUID, selected: int | None) -> int:
        return (
            self._validate_selected_port(selected)
            if selected is not None
            else self._ssh_port_for(system_id)
        )

    @staticmethod
    def _validate_selected_port(port: int) -> int:
        if not 1 <= port <= 65535:
            raise CategorizedError(
                "selected local-libvirt port is outside the TCP range",
                category=ErrorCategory.CONFIGURATION_ERROR,
            )
        return port

    def _snapshot_pre_existing(self, system_id: UUID) -> _MaterializedPreExistence:
        """Record which per-System host artifacts exist before materialization (ADR-0435)."""
        return _MaterializedPreExistence(
            overlay=self._files.overlay_exists(self._files.overlay_path_for(system_id)),
            baseline=self._files.baseline_exists(self._files.baseline_dir_for(system_id)),
        )

    def _reclaim_materialized_on_failure(
        self, system_id: UUID, *, overlay: bool, baseline: bool
    ) -> None:
        """Best-effort reclaim the host artifacts this failed provision created (ADR-0435).

        Removes only what this call created — a pre-existing overlay or baseline directory (or a
        step this call never reached) is left in place. The **shared uploaded rootfs base** is
        deliberately excluded (ADR-0441 supersedes ADR-0435 §1's staged-base arm): it is
        investigation-owned and reused across Systems, so a failing provision must not unlink it
        under a concurrently-booting or already-booted sibling — the reconciler sweeps reclaim it.
        Each removal swallows a secondary ``CategorizedError`` so a reclaim fault never masks the
        original provisioning error; the reconciler and a later teardown remain the backstops.
        """
        domain_name = domain_name_for(system_id)
        if overlay:
            self._best_effort_reclaim(self._files.remove_overlay_for_domain, domain_name, "overlay")
        if baseline:
            self._best_effort_reclaim(
                self._files.remove_baseline_for_domain, domain_name, "baseline directory"
            )

    def _best_effort_teardown_domain(self, domain_name: str) -> None:
        try:
            self._teardown_domain(domain_name)
        except CategorizedError:
            _log.warning(
                "failed to tear down domain %s after a failed provision; the failed System's "
                "systems.teardown or Allocation release reclaims it",
                domain_name,
                exc_info=True,
            )

    @staticmethod
    def _best_effort_reclaim(remove: Callable[[str], None], domain_name: str, what: str) -> None:
        try:
            remove(domain_name)
        except CategorizedError:
            _log.warning(
                "failed to reclaim %s after a failed provision of %s; leaving it for the "
                "reconciler/teardown backstop",
                what,
                domain_name,
                exc_info=True,
            )

    def _prepare_baseline_kernel(
        self,
        system_id: UUID,
        base: str,
        baseline_kernel: str | None,
        *,
        before_extract_baseline: Callable[[BaselineKernel], None] | None = None,
        root_spec: RootSpecV1 | None = None,
    ) -> BaselineKernel:
        """Extract the rootfs's baseline kernel once; reuse an already-extracted directory.

        The retained directory is the atomic completeness marker (ADR-0060/0272).
        For an initrd-less filesystem UUID, the authority reopens the verified base read-only
        to prove the root still fills the disk before it reuses the selected kernel.

        ``baseline_kernel`` is the optional profile hint (ADR-0310) that disambiguates a
        multi-kernel ``/boot``; it is consulted only on a fresh extraction — a reused directory
        already holds the resolved kernel, so an idempotent retry stays stable.
        """
        dest = Path(self._files.baseline_dir_for(system_id))
        callback = before_extract_baseline or self._before_extract_baseline
        retained = None
        if self._files.baseline_exists(str(dest)):
            initrd = dest / "initrd"
            present_initrd = initrd if self._files.baseline_exists(str(initrd)) else None
            retained = BaselineKernel(kernel=dest / "kernel", initrd=present_initrd)
            if root_spec is None:
                return retained
            if present_initrd is not None or not root_spec.root.startswith("UUID="):
                selected = retained.with_inspected_root(root_spec)
                if callback is not None:
                    callback(selected)
                return selected
        if callback is None and root_spec is None:
            return self._extract_baseline_kernel(Path(base), dest, baseline_kernel)
        extractor = self._extract_baseline_kernel
        if extractor is not _real_extract_baseline_kernel:
            raise CategorizedError(
                "baseline intent callback requires the real baseline extractor",
                category=ErrorCategory.CONFIGURATION_ERROR,
            )
        return _real_extract_baseline_kernel(
            Path(base),
            dest,
            baseline_kernel,
            before_extract=callback,
            retained=retained,
            root_spec=root_spec,
        )

    def _gdb_port_for(self, system_id: UUID) -> int:
        """Reuse the System's recorded gdbstub port if its domain already records one; else a
        fresh loopback port (ADR-0210 §2).

        Reuse keeps an idempotent provision retry stable — the live QEMU still listens on the
        port the first define recorded — so the resolver and the running stub never diverge.

        Raises:
            CategorizedError: ``INFRASTRUCTURE_FAILURE`` for a libvirt fault that is not the
                domain simply being absent (``VIR_ERR_NO_DOMAIN``).
        """
        existing = self._recorded_gdb_port(system_id)
        return existing if existing is not None else self._free_port()

    def _recorded_gdb_port(self, system_id: UUID) -> int | None:
        """The gdbstub port the System's already-defined domain records, or ``None`` if absent."""
        try:
            conn = self._connect()
        except libvirt.libvirtError as exc:
            raise self._infra("connecting to libvirt to read the gdbstub port", "") from exc
        name = domain_name_for(system_id)
        try:
            domain = conn.lookupByName(name)
            root = _parse_recorded_domain_xml(
                domain.XMLDesc(0), domain_name=name, port_name="gdbstub"
            )
            return recorded_gdb_port_from_root(root)
        except libvirt.libvirtError as exc:
            if exc.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
                return None
            raise self._infra("reading the recorded gdbstub port", name) from exc
        finally:
            _close(conn)

    def _resolve_guest_arch(self, arch: str) -> tuple[str, str | None]:
        """Resolve ``(accel, emulator)`` for ``arch`` from live libvirt capabilities (ADR-0340).

        Reads ``getCapabilities`` and reuses the shared :func:`resolve_accel_emulator` branch
        (the one admission uses), so the provider and admission cannot drift:

        - empty ``guest_arches`` (this host not re-discovered since ADR-0338) → fail **open** to
          ``("kvm", None)``, today's legacy x86-KVM path;
        - non-empty but ``arch`` absent (the host lost the arch's qemu binary after admission
          validated it) → fail **closed** with ``CONFIGURATION_ERROR`` naming the supported set;
        - a ``getCapabilities`` / connection ``libvirtError`` → ``INFRASTRUCTURE_FAILURE``,
          grouping this read with the other pre-define host-state reads (``_recorded_ssh_port`` /
          ``_recorded_gdb_port``) rather than the mutating define/start.

        Raises:
            CategorizedError: ``INFRASTRUCTURE_FAILURE`` for a libvirt fault reading capabilities;
                ``CONFIGURATION_ERROR`` when the host advertises guest arches but not ``arch``.
        """
        try:
            conn = self._connect()
        except libvirt.libvirtError as exc:
            raise self._infra("connecting to libvirt to read capabilities of", "") from exc
        try:
            caps_xml = conn.getCapabilities()
        except libvirt.libvirtError as exc:
            raise self._infra("reading capabilities of", "") from exc
        finally:
            _close(conn)
        # Route the raw parser output through the typed reader (as admission does), so both
        # resolution sites feed resolve_accel_emulator the same GuestArch shape (ADR-0338/0340).
        guest_arches = ResourceCapabilities.from_mapping(
            {GUEST_ARCHES_KEY: parse_guest_arches(caps_xml, SUPPORTED_ARCHES)}
        ).guest_arches()
        resolved = resolve_accel_emulator(guest_arches, arch)
        return resolved if resolved is not None else ("kvm", None)

    def _ssh_port_for(self, system_id: UUID) -> int:
        """Reuse the System's recorded forwarded SSH port if its domain already records one; else a
        fresh loopback port (ADR-0218 §3).

        Mirrors ``_gdb_port_for``: reuse keeps an idempotent provision retry stable so the resolver
        and the running QEMU's forwarded port never diverge.

        Raises:
            CategorizedError: ``INFRASTRUCTURE_FAILURE`` for a libvirt fault that is not the
                domain simply being absent (``VIR_ERR_NO_DOMAIN``).
        """
        existing = self._recorded_ssh_port(system_id)
        return existing if existing is not None else self._free_port()

    def _recorded_ssh_port(self, system_id: UUID) -> int | None:
        """The forwarded SSH port the System's already-defined domain records, or ``None``."""
        try:
            conn = self._connect()
        except libvirt.libvirtError as exc:
            raise self._infra("connecting to libvirt to read the SSH port", "") from exc
        name = domain_name_for(system_id)
        try:
            domain = conn.lookupByName(name)
            root = _parse_recorded_domain_xml(domain.XMLDesc(0), domain_name=name, port_name="SSH")
            return recorded_ssh_port_from_root(root)
        except libvirt.libvirtError as exc:
            if exc.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
                return None
            raise self._infra("reading the recorded SSH port", name) from exc
        finally:
            _close(conn)

    def read_resolved_cpu(self, system_id: UUID) -> dict[str, JsonValue] | None:
        """The running domain's resolved guest CPU (ADR-0369), best-effort — never raises.

        Reads the domain XML with ``VIR_DOMAIN_XML_UPDATE_CPU`` (libvirt expands host-model / a
        ``custom`` pin to a concrete ``<model>``). Returns the ``{model, vendor?, arch,
        baseline_level?}`` dict, or ``None`` when nothing concrete can be read:

        - a concrete ``<model>`` → that CPU (host-model / a pin / an expanding passthrough);
        - an unexpanded ``host-passthrough`` (no ``<model>``) → the host's ``getCapabilities``
          ``<cpu>`` (the passthrough guest **is** the host CPU) — the default local-x86 case;
        - a TCG machine-default (no ``<cpu>``, or a non-passthrough mode with no model) → ``None``.

        Any ``libvirt.libvirtError`` (domain gone, connection fault) or parse fault yields ``None``
        and is logged — the caller records NULL and provisioning is unaffected.
        """
        name = domain_name_for(system_id)
        try:
            conn = self._connect()
        except libvirt.libvirtError:
            _log.warning("connecting to libvirt to read resolved_cpu for %s failed", name)
            return None
        try:
            domain = conn.lookupByName(name)
            domain_xml = domain.XMLDesc(libvirt.VIR_DOMAIN_XML_UPDATE_CPU)
            mode, parsed = parse_domain_resolved_cpu(domain_xml)
            if parsed is not None:
                return host_cpu_dict(parsed, "")
            if mode == "host-passthrough":
                host = parse_host_capabilities_cpu(conn.getCapabilities())
                return host_cpu_dict(host, "") if host is not None else None
            return None
        except libvirt.libvirtError:
            _log.warning("reading resolved_cpu for %s failed; recording null", name, exc_info=True)
            return None
        finally:
            _close(conn)

    def _define_and_start(self, xml: str, system_id: UUID) -> None:
        try:
            conn = self._connect()
        except libvirt.libvirtError as exc:
            raise self._provisioning_failure(system_id) from exc
        try:
            name = domain_name_for(system_id)
            existing = self._lookup_existing(conn, name)
            if existing is not None:
                require_owned_domain(existing.XMLDesc(0), name, self._files.overlay_path_for)
            if existing is not None and existing.isActive():
                # A retry after a lease reclaim: an earlier attempt of this provision truncated
                # the console and started this boot, so its log holds the whole boot (ADR-0680).
                conn.defineXML(xml)
                _log.info("domain for System %s is already running; waiting on it", system_id)
                return
            self._files.prepare_console(system_id)  # ADR-0576: truncate before define+create
            domain = conn.defineXML(xml)
            try:
                domain.create()
            except libvirt.libvirtError as exc:
                if exc.get_error_code() == libvirt.VIR_ERR_OPERATION_INVALID:
                    return
                # Not "already running" — a real start failure. Undefine the domain we just
                # defined so provision stays transactional (a started domain or none). The
                # overlay is reclaimed by provision(), which catches this re-raise.
                try:
                    domain.undefine()
                except libvirt.libvirtError:
                    _log.warning(
                        "failed to undefine domain after a failed start; continuing",
                        exc_info=True,
                    )
                raise
        except libvirt.libvirtError as exc:
            raise self._provisioning_failure(system_id) from exc
        finally:
            _close(conn)

    @staticmethod
    def _lookup_existing(conn: _LibvirtConn, name: str) -> _LibvirtDomain | None:
        try:
            return conn.lookupByName(name)
        except libvirt.libvirtError as exc:
            if exc.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
                return None
            raise

    @staticmethod
    def _provisioning_failure(system_id: UUID) -> CategorizedError:
        return CategorizedError(
            "libvirt failed to define/start the domain",
            category=ErrorCategory.PROVISIONING_FAILURE,
            details={"system_id": str(system_id)},
        )

    def validate_rootfs_ref(self, rootfs: RootfsSource) -> None:
        """Validate that a rootfs ref is statically resolvable.

        A ``catalog`` reference is validated by name against the baseline catalog (its object is
        resolved at provision time through the DB-backed materialize fetch, ADR-0092, which needs
        a connection this admission-time validator does not hold). An ``upload`` reference is
        deferred to provision the same way (ADR-0434): the object exists only after the upload
        window, so materializing it here — with no real ``system_id`` — would issue a bogus HEAD.
        A ``local`` reference is validated by materializing it within the provider roots.
        """
        if isinstance(rootfs, _UploadRootfs):
            return
        if isinstance(rootfs, CatalogComponentRef):
            validate_rootfs_reference(rootfs)
            return
        self._materialize_rootfs_base(rootfs, UUID(int=0), job_id=None)

    def reprovision(
        self,
        system_id: UUID,
        profile: ProvisioningProfile,
        *,
        overlay_customizers: tuple[OverlayCustomizer, ...] = (),
        bootstrap_pubkey: str | None = None,
        job_id: UUID | None = None,
    ) -> str:
        """Wipe the System's current install and define+start the new profile in place.

        Destructive (ADR-0038 §3): destroys+undefines the System's current domain, then
        defines+starts the new profile under the **same** deterministic domain name (the
        ``system_id`` is stable). Built from the idempotent ``teardown``/``provision``
        primitives — an absent prior domain is swallowed by ``teardown`` (so a retry after a
        partial wipe still provisions). Provision can fail after the prior domain has been
        removed; its categorized failure propagates without restoring that domain.

        ``overlay_customizers`` (ADR-0289, #963) are forwarded to the internal ``provision``
        call: since ``teardown`` above always removes the prior overlay, ``provision`` always
        recreates it here, so the customizers always run.

        Raises:
            CategorizedError: as :meth:`teardown` and :meth:`provision`, including missing
                dependencies, invalid configuration, provisioning and infrastructure failures.
        """
        del bootstrap_pubkey  # local injects pre-boot via overlay_customizers (ADR-0291)
        self.teardown(domain_name_for(system_id))
        return self.provision(
            system_id, profile, overlay_customizers=overlay_customizers, job_id=job_id
        )

    def teardown(self, domain_name: str) -> None:
        """Destroy+undefine the domain and reclaim its per-System overlay, baseline and staging.

        The overlay, the per-System baseline-kernel directory (ADR-0272) and the System's
        install-staging directory (every installed Run's kernel/initrd under
        ``KDIVE_INSTALL_STAGING/<system_id>/``) are removed after the libvirt teardown — including
        the already-absent-domain path — so a torn-down System leaves no orphaned disk or kernel
        files (ADR-0060). The **shared uploaded rootfs base** is
        investigation-owned (ADR-0441) and is reclaimed only by the reconciler sweeps, never at a
        single System's teardown. An absent file/directory is a no-op; idempotent.

        Raises:
            CategorizedError: ``INFRASTRUCTURE_FAILURE`` on any libvirt error other than the
                achieved post-states.
        """
        self._teardown_domain(domain_name)
        self._files.remove_overlay_for_domain(domain_name)
        self._files.remove_baseline_for_domain(domain_name)
        self._files.remove_install_staging_for_domain(domain_name)

    def _materialize_rootfs_base(
        self,
        rootfs: RootfsSource,
        system_id: UUID,
        arch: str = "x86_64",
        *,
        job_id: UUID | None = None,
    ) -> str:
        rootfs = _materializable_rootfs(rootfs)
        # The upload context carries the profile's content checksum; it is consumed only on the
        # upload lane (a non-upload rootfs never reads it). Investigation resolution happens in the
        # connectionless fetch (ADR-0441 §4). ``job_id`` travels the same way and for the same
        # reason it exists at all (ADR-0522): the fetch's lease has to name a holder the reclaim can
        # test for liveness, and this seam is the only place that holder is known.
        checksum = rootfs.checksum_sha256 if isinstance(rootfs, _UploadRootfs) else ""
        return str(
            materialize_rootfs_base(
                rootfs,
                context=RootfsMaterializationContext(
                    allowed_roots=self._allowed_roots,
                    arch=arch,
                    upload=RootfsUploadContext(
                        "local", system_id, Path(UPLOADS_DIR), checksum, job_id
                    ),
                    catalog_fetch=self._catalog_fetch,
                    upload_fetch=self._upload_fetch,
                ),
            )
        )

    def _teardown_domain(self, domain_name: str) -> None:
        """Destroy and undefine the System's domain; idempotent over an already-absent domain.

        A domain of that name that is not proved to be the System's is refused untouched (#3947).

        "No such domain" on lookup/undefine and "not running" on destroy are the achieved
        post-state, so they are swallowed; any other libvirt error fails.

        Raises:
            CategorizedError: ``INFRASTRUCTURE_FAILURE`` on any other libvirt error.
        """
        try:
            conn = self._connect()
        except libvirt.libvirtError as exc:
            raise self._infra("connecting to libvirt to tear down", domain_name) from exc
        try:
            try:
                domain = conn.lookupByName(domain_name)
            except libvirt.libvirtError as exc:
                if exc.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
                    return  # already gone
                raise self._infra("looking up", domain_name) from exc
            try:
                xml = domain.XMLDesc(0)
            except libvirt.libvirtError as exc:
                if exc.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
                    return
                raise self._infra("reading", domain_name) from exc
            require_owned_domain(xml, domain_name, self._files.overlay_path_for)
            try:
                # Hard by design (ADR-0679): the overlay is reclaimed next, never read again.
                domain.destroy()
            except libvirt.libvirtError as exc:
                if exc.get_error_code() != libvirt.VIR_ERR_OPERATION_INVALID:
                    raise self._infra("destroying", domain_name) from exc
            try:
                # SNAPSHOTS_METADATA so a snapshotted domain (ADR-0378) undefines cleanly rather
                # than libvirt refusing on residual snapshot metadata; internal snapshot *data*
                # is freed with the overlay qcow2 this teardown reclaims.
                domain.undefineFlags(libvirt.VIR_DOMAIN_UNDEFINE_SNAPSHOTS_METADATA)
            except libvirt.libvirtError as exc:
                if exc.get_error_code() != libvirt.VIR_ERR_NO_DOMAIN:
                    raise self._infra("undefining", domain_name) from exc
        finally:
            _close(conn)

    @staticmethod
    def _infra(verb: str, domain_name: str) -> CategorizedError:
        return CategorizedError(
            f"libvirt error {verb} domain",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"domain": domain_name},
        )
