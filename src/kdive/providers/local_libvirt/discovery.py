"""Local-libvirt Discovery plane (ADR-0023).

`LocalLibvirtDiscovery` enumerates the local libvirt host over an **injected**
connection factory (so unit tests never touch a real host; the real `libvirt.open`
adapter is `live_vm`-only) and advertises arch/cpu/memory, a `gdbstub` transport, and
the per-host concurrent-Allocation cap.
"""

from __future__ import annotations

import logging
import shutil
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID

import libvirt
from defusedxml.ElementTree import fromstring as _safe_fromstring

import kdive.config as config
from kdive.domain.capacity.state import ResourceStatus
from kdive.domain.catalog.discovery import ResourceRecord
from kdive.domain.catalog.resource_capabilities import (
    CONCURRENT_ALLOCATION_CAP_KEY,
    DISK_GB_KEY,
    GUEST_ARCHES_KEY,
    HOST_CPU_KEY,
    PSERIES_FADUMP_KEY,
    SELECTABLE_CPUS_KEY,
)
from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.pcie import PCIE_DEVICES_KEY, PCIeDescriptor
from kdive.domain.platform.arch_traits import SUPPORTED_ARCHES, arch_traits
from kdive.providers.infra.reaping import HostIdProblem
from kdive.providers.local_libvirt.change_recovery import is_on_this_host
from kdive.providers.local_libvirt.lifecycle.storage import rootfs_dir
from kdive.providers.local_libvirt.settings import LIBVIRT_ALLOCATION_CAP, LIBVIRT_URI
from kdive.providers.ports.handles import OwnedInfra
from kdive.providers.shared.fadump_detect import detect_pseries_fadump
from kdive.providers.shared.host_cpu import host_cpu_dict
from kdive.providers.shared.host_id import HostIdPool, host_id_of_this_machine, read_host_id
from kdive.providers.shared.libvirt_xml import (
    KDIVE_METADATA_NS,
    parse_capabilities_arch,
    parse_guest_arches,
    parse_host_capabilities_cpu,
    parse_host_cpu,
    parse_metadata_system_id,
    parse_selectable_cpus,
)
from kdive.providers.shared.runtime_paths import system_id_from_domain_name
from kdive.serialization import JsonValue

_log = logging.getLogger(__name__)

_BYTES_PER_GB = 1024**3


def _host_disk_ceiling_gb() -> int:
    """Total capacity (GB) of the filesystem backing per-System overlays (ADR-0312).

    The disk-request ceiling admission enforces for a local-libvirt allocation. Walks up to
    the nearest existing ancestor of :func:`rootfs_dir` so discovery works before the rootfs
    directory is created (a fresh host / CI runner): the overlay lands on that same
    filesystem, so its capacity is the honest bound.

    Raises:
        CategorizedError: ``INFRASTRUCTURE_FAILURE`` if even the ancestor cannot be stat-ed.
    """
    path = Path(rootfs_dir())
    while not path.exists() and path != path.parent:
        path = path.parent
    try:
        return shutil.disk_usage(path).total // _BYTES_PER_GB
    except OSError as exc:
        raise CategorizedError(
            f"cannot stat {path} to advertise the host disk ceiling",
            category=ErrorCategory.INFRASTRUCTURE_FAILURE,
            details={"path": str(path), "error": type(exc).__name__},
        ) from exc


class _LibvirtDomain(Protocol):
    def name(self) -> str: ...
    def metadata(self, kind: int, uri: str | None, flags: int) -> str: ...


class _LibvirtNodeDevice(Protocol):
    def name(self) -> str: ...
    def XMLDesc(self, flags: int = 0) -> str: ...  # noqa: N802 - libvirt binding name


class _LibvirtConn(Protocol):
    def getInfo(self) -> list[Any]: ...
    def getCapabilities(self) -> str: ...
    def getDomainCapabilities(  # noqa: N802 - libvirt binding name
        self,
        emulatorbin: str | None = None,
        arch: str | None = None,
        machine: str | None = None,
        virttype: str | None = None,
        flags: int = 0,
    ) -> str: ...
    def listAllDevices(self, flags: int = 0) -> Sequence[_LibvirtNodeDevice]: ...
    def listAllDomains(self, flags: int = 0) -> Sequence[_LibvirtDomain]: ...
    def storagePoolLookupByName(self, name: str) -> HostIdPool: ...  # noqa: N802 - binding name


type Connect = Callable[[], _LibvirtConn]
type FadumpProbe = Callable[[Mapping[str, Mapping[str, str]]], bool]


def _native_kvm_arch(guest_arches: Mapping[str, Mapping[str, str]], host_arch: str) -> str | None:
    """The arch that runs under KVM on this host and is the host's own arch (ADR-0369).

    accel is a per-host discovery value (``guest_arches[arch]['accel']`` — the same arch is KVM on
    one host and TCG on another). ``host_cpu`` describes the single native CPU, so it is scoped to
    that arch. ``None`` when the host arch is not advertised or is not KVM-capable (a foreign/TCG
    host has no native host CPU to advertise).
    """
    entry = guest_arches.get(host_arch)
    if entry is not None and entry.get("accel") == "kvm":
        return host_arch
    return None


def _discover_local_host_cpu(
    conn: _LibvirtConn, caps_xml: str, native_arch: str | None
) -> dict[str, JsonValue] | None:
    """The native host CPU (ADR-0369), guarded; ``None`` for a foreign/TCG-only host or any fault.

    x86 host-passthrough reads the host's own ``<host><cpu>`` (a passthrough guest gets the host
    CPU); native ppc64le host-model reads the ``getDomainCapabilities`` host-model block. A
    ``libvirtError`` or an unparseable/absent block yields ``None`` — the host still discovers.
    """
    if native_arch is None:
        return None
    if native_arch == "x86_64":
        parsed = parse_host_capabilities_cpu(caps_xml)
    else:
        try:
            dom_caps = conn.getDomainCapabilities(
                None, native_arch, arch_traits(native_arch).machine, "kvm"
            )
        except libvirt.libvirtError:
            _log.warning("getDomainCapabilities failed; omitting host_cpu", exc_info=True)
            return None
        parsed = parse_host_cpu(dom_caps)
    if parsed is None:
        return None
    return host_cpu_dict(parsed, native_arch)


def _discover_selectable_cpus(
    conn: _LibvirtConn, guest_arches: Mapping[str, Mapping[str, str]]
) -> dict[str, list[str]]:
    """The per-arch pinnable CPU model allow-list (ADR-0369), guarded per arch.

    For each advertised guest arch, read that arch's ``getDomainCapabilities`` custom-mode usable
    models with the arch-derived ``machine``/``virttype``/``emulator`` (matching the renderer). A
    per-arch ``libvirtError`` omits only that arch key; an empty usable set omits the arch too.
    """
    out: dict[str, list[str]] = {}
    for guest_arch, entry in guest_arches.items():
        virttype = "kvm" if entry.get("accel") == "kvm" else "qemu"
        emulator = entry.get("emulator") if virttype == "qemu" else None
        try:
            dom_caps = conn.getDomainCapabilities(
                emulator, guest_arch, arch_traits(guest_arch).machine, virttype
            )
        except libvirt.libvirtError:
            _log.warning(
                "getDomainCapabilities failed for %s; omitting selectable_cpus", guest_arch
            )
            continue
        models = parse_selectable_cpus(dom_caps)
        if models:
            out[guest_arch] = models
    return out


def _hex_id(raw: str) -> str:
    """Normalize a libvirt ``id='0xVVVV'`` attribute to a bare lowercase 4-hex string."""
    return raw.removeprefix("0x").lower()


def _parse_pci_descriptor(device_xml: str) -> PCIeDescriptor | None:
    """Parse one nodedev PCI XML into a static :class:`PCIeDescriptor`; ``None`` if not PCI.

    The nodedev ``<bus>/<slot>/<function>`` fields are **decimal** integers, so the BDF is
    composed with explicit hex formatting (``<slot>31</slot>`` → ``1f``). ``class_code`` is
    the full 6-hex form the matcher prefix-slices; ``label`` is the ``<product>`` text,
    falling back to ``vendor:device`` when the element is self-closing/empty.

    Parsed with ``defusedxml`` (the XML crosses the libvirtd trust boundary, as
    :func:`_parse_arch`): a non-PCI or structurally-incomplete document returns ``None`` so
    one bad device never blanks the inventory; an *attack* document raises (fail loud).
    """
    root: ET.Element = _safe_fromstring(device_xml)
    cap = root.find("./capability[@type='pci']")
    if cap is None:
        return None
    try:
        bdf = _compose_bdf(cap)
        vendor_id = _hex_id(_required_attr(cap, "vendor", "id"))
        device_id = _hex_id(_required_attr(cap, "product", "id"))
        class_code = (cap.findtext("class") or "").removeprefix("0x").lower()
    except (KeyError, TypeError, ValueError) as _exc:
        return None
    if not class_code:
        return None
    label = (cap.findtext("product") or "").strip() or f"{vendor_id}:{device_id}"
    return PCIeDescriptor(
        bdf=bdf,
        vendor_id=vendor_id,
        device_id=device_id,
        class_code=class_code,
        label=label,
    )


def _required_attr(cap: ET.Element, tag: str, attr: str) -> str:
    """Return ``cap/<tag>``'s ``attr``; raise ``KeyError`` if the element/attribute is absent."""
    element = cap.find(tag)
    if element is None:
        raise KeyError(tag)
    value = element.get(attr)
    if value is None:
        raise KeyError(f"{tag}@{attr}")
    return value


def _compose_bdf(cap: ET.Element) -> str:
    """Compose the canonical hex ``DDDD:BB:SS.F`` BDF from decimal nodedev address fields."""
    domain = int(cap.findtext("domain", default="0"))
    bus = int(cap.findtext("bus", default="0"))
    slot = int(cap.findtext("slot", default="0"))
    function = int(cap.findtext("function", default="0"))
    return f"{domain:04x}:{bus:02x}:{slot:02x}.{function:x}"


class LocalLibvirtDiscovery:
    """The realized discovery port for the local libvirt host."""

    def __init__(
        self,
        *,
        host_uri: str,
        connect: Connect,
        concurrent_allocation_cap: int,
        fadump_probe: FadumpProbe = detect_pseries_fadump,
    ) -> None:
        self.host_uri = host_uri
        self._connect = connect
        self.concurrent_allocation_cap = concurrent_allocation_cap
        # Injected so discovery stays hermetic in tests (the real probe spawns a bounded
        # ``qemu-system-ppc64 --version`` subprocess only when a ppc64le arch is advertised).
        self._fadump_probe = fadump_probe

    @classmethod
    def from_env(cls) -> LocalLibvirtDiscovery:
        """Build from ``KDIVE_LIBVIRT_URI`` + ``KDIVE_LIBVIRT_ALLOCATION_CAP`` (default 1).

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR`` if the cap env var is not an int.
        """
        host_uri = config.require(LIBVIRT_URI)
        raw_cap = config.require(LIBVIRT_ALLOCATION_CAP)
        try:
            cap = int(raw_cap)
        except ValueError:
            raise CategorizedError(
                f"{LIBVIRT_ALLOCATION_CAP.name}={raw_cap!r} is not an integer",
                category=ErrorCategory.CONFIGURATION_ERROR,
            ) from None
        # libvirt ships no type stubs; ty infers `virConnect` from its source, which does
        # not structurally match `_LibvirtConn` (invariant return types on the binding's
        # list-returning methods). The connection is duck-typed at the seam — scoped ignore.
        return cls(
            host_uri=host_uri,
            connect=lambda: libvirt.open(host_uri),  # ty: ignore[invalid-argument-type]
            concurrent_allocation_cap=cap,
        )

    def list_resources(self) -> list[ResourceRecord]:
        """Return one `ResourceRecord` for the host (discovery-time id = ``host_uri``)."""
        conn = self._connect()
        info = conn.getInfo()
        caps_xml = conn.getCapabilities()
        host_arch = parse_capabilities_arch(caps_xml)
        guest_arches = parse_guest_arches(caps_xml, SUPPORTED_ARCHES)
        capabilities: dict[str, Any] = {
            "arch": host_arch,
            GUEST_ARCHES_KEY: guest_arches,
            # Whether this host's QEMU implements pseries fadump (ADR-0349); fail-closed, keyed off
            # the discovered ppc64le emulator's version (no ppc64le arch → False, no subprocess).
            PSERIES_FADUMP_KEY: self._fadump_probe(guest_arches),
            "vcpus": int(info[2]),
            "memory_mb": int(info[1]),
            DISK_GB_KEY: _host_disk_ceiling_gb(),
            "transports": ["gdbstub"],
            CONCURRENT_ALLOCATION_CAP_KEY: self.concurrent_allocation_cap,
            PCIE_DEVICES_KEY: self._list_pcie_descriptors(conn),
        }
        # Agent-facing guest-CPU surfaces (ADR-0369), both guarded: an advisory field never drops
        # the host from discovery. host_cpu is the single NATIVE host CPU; selectable_cpus is the
        # per-arch pin allow-list.
        host_cpu = _discover_local_host_cpu(
            conn, caps_xml, _native_kvm_arch(guest_arches, host_arch)
        )
        if host_cpu is not None:
            capabilities[HOST_CPU_KEY] = host_cpu
        selectable = _discover_selectable_cpus(conn, guest_arches)
        if selectable:
            capabilities[SELECTABLE_CPUS_KEY] = selectable
        return [
            ResourceRecord(
                resource_id=self.host_uri,
                kind=ResourceKind.LOCAL_LIBVIRT,
                capabilities=capabilities,
                status=ResourceStatus.AVAILABLE,
            )
        ]

    def _list_pcie_descriptors(self, conn: _LibvirtConn) -> list[PCIeDescriptor]:
        """Enumerate the host's PCI node devices into static descriptors (ADR-0068).

        Each malformed/incomplete device is skipped so one bad device never blanks the
        inventory; the descriptor is static (no occupancy flag), so a re-scan is idempotent
        against live claims.
        """
        descriptors: list[PCIeDescriptor] = []
        for device in conn.listAllDevices(libvirt.VIR_CONNECT_LIST_NODE_DEVICES_CAP_PCI_DEV):
            try:
                descriptor = _parse_pci_descriptor(device.XMLDesc())
            except ET.ParseError:
                _log.warning(
                    "skipping unparseable PCI node-device XML for %s",
                    device.name(),
                    exc_info=True,
                )
                continue
            if descriptor is not None:
                descriptors.append(descriptor)
        return descriptors

    def read_host_id(self) -> UUID | HostIdProblem:
        """Read the KDIVE host ID; on this machine, check that it was made for it (ADR-0903)."""
        try:
            found = read_host_id(self._connect(), "the local libvirt")
        except libvirt.libvirtError:
            return HostIdProblem.UNREADABLE
        if not isinstance(found, UUID) or not is_on_this_host(self.host_uri):
            return found
        expected = host_id_of_this_machine()
        return HostIdProblem.COPIED if expected not in (None, found) else found

    def list_owned(self) -> list[OwnedInfra]:
        """Return ``{system_id, domain_name}`` for each kdive-owned domain.

        Ownership is the kdive metadata tag when present, else the ``kdive-<uuid>`` naming
        convention (ADR-0111): a convention-named domain whose tag is absent/empty/unparseable
        is surfaced with ``system_id=""`` (the on-the-wire ``None``) so the reconciler can
        report it. A domain that is neither tagged nor convention-named is not ours and is skipped.
        """
        conn = self._connect()
        owned: list[OwnedInfra] = []
        for domain in conn.listAllDomains():
            entry = self._owned_entry(domain)
            if entry is not None:
                owned.append(entry)
        return owned

    def _owned_entry(self, domain: _LibvirtDomain) -> OwnedInfra | None:
        """Resolve one domain to an ``OwnedInfra`` row, or ``None`` when it is not ours."""
        name = domain.name()
        try:
            meta = domain.metadata(libvirt.VIR_DOMAIN_METADATA_ELEMENT, KDIVE_METADATA_NS, 0)
        except libvirt.libvirtError as exc:
            if exc.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN_METADATA:
                return self._name_fallback_entry(name)  # no tag → try the naming convention
            raise CategorizedError(
                "libvirt error reading domain metadata",
                category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                details={"domain": name},
            ) from exc
        system_id = parse_metadata_system_id(meta)
        if system_id is None:
            return self._name_fallback_entry(name)  # empty/malformed tag → naming convention
        return OwnedInfra(system_id=system_id, domain_name=name)

    @staticmethod
    def _name_fallback_entry(name: str) -> OwnedInfra | None:
        """A convention-named domain with no usable tag is ours (``system_id=""``); else skip."""
        if system_id_from_domain_name(name) is None:
            return None  # not a kdive System domain → not ours
        return OwnedInfra(system_id="", domain_name=name)
