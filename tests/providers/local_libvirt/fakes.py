"""Reusable local-libvirt fakes for provider and MCP tests.

`FakeLibvirtConn` returns canned host info / capabilities XML / domains so discovery is
covered without a real libvirt host (no `live_vm`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID

import libvirt

from kdive.providers.shared.libvirt_xml import KDIVE_METADATA_NS
from kdive.providers.shared.runtime_paths import domain_name_for, overlay_path
from tests.support.host_id import FakePool, HostIdPools

_CAPS_XML = "<capabilities><host><cpu><arch>x86_64</arch></cpu></host></capabilities>"


def libvirt_error(code: int) -> libvirt.libvirtError:
    """Build a libvirtError whose get_error_code() returns ``code``."""
    err = libvirt.libvirtError("synthetic")
    # get_error_code() reads self.err[0]; libvirtError leaves err=None with no live error.
    err.err = (code, 0, "synthetic", 0, "", None, None, 0, 0)
    return err


@dataclass
class FakeConsoleStream:
    """A scripted console stream: ``recv`` replays ``recv_script``, then would-block (``-2``)."""

    recv_script: list[bytes | int] = field(default_factory=list)
    send_result: int | None = None  # override: bytes ``send`` reports as taken
    sent: list[bytes] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)  # "finish" / "abort", in call order
    recv_sizes: list[int] = field(default_factory=list)  # ``recv`` byte limits in call order
    raise_on: dict[str, int] = field(default_factory=dict)  # op -> libvirt error code to raise

    def _maybe_raise(self, op: str) -> None:
        code = self.raise_on.get(op)
        if code is not None:
            raise libvirt_error(code)

    def send(self, data: bytes) -> int:
        self._maybe_raise("send")
        self.sent.append(data)
        return len(data) if self.send_result is None else self.send_result

    def recv(self, nbytes: int) -> bytes | int:
        self._maybe_raise("recv")
        self.recv_sizes.append(nbytes)
        return self.recv_script.pop(0) if self.recv_script else -2

    def finish(self) -> int:
        self._maybe_raise("finish")
        self.closed.append("finish")
        return 0

    def abort(self) -> int:
        self.closed.append("abort")
        self._maybe_raise("abort")
        return 0


@dataclass
class FakeDomain:
    domain_name: str
    system_id: str | None  # None → no kdive metadata (raises VIR_ERR_NO_DOMAIN_METADATA)
    raise_code: int | None = None  # override: raise a libvirtError with this code
    calls: list[str] = field(default_factory=list)  # records control ops in call order
    raise_on: dict[str, int] = field(default_factory=dict)  # op -> libvirt error code to raise
    active: bool = False  # isActive() result; boot's "destroy if running" reads it
    sent_keys: list[tuple[int, list[int]]] = field(default_factory=list)  # (codeset, keycodes)
    xml_desc: str | None = None  # XMLDesc() result; install reads it to add a direct-kernel <os>
    run_state: int = libvirt.VIR_DOMAIN_RUNNING  # state() while active (ADR-0679 power-off)
    honours_shutdown: bool = True  # shutdown() takes the domain off at once
    console_opens: list[tuple[object, int]] = field(default_factory=list)  # (dev_name, flags)
    inactive_xml_desc: str | None = None  # XMLDesc(VIR_DOMAIN_XML_INACTIVE), if it differs

    def name(self) -> str:
        return self.domain_name

    def XMLDesc(self, flags: int = 0) -> str:  # noqa: N802 - mirrors the libvirt binding name
        self._maybe_raise("XMLDesc")
        if flags & libvirt.VIR_DOMAIN_XML_INACTIVE and self.inactive_xml_desc is not None:
            return self.inactive_xml_desc
        return (
            self.xml_desc
            if self.xml_desc is not None
            else (
                f'<domain type="kvm"><name>{self.domain_name}</name>'
                f'<memory unit="MiB">2048</memory><vcpu>2</vcpu>'
                f'<os><type arch="x86_64" machine="q35">hvm</type></os>'
                f'<devices><disk type="file" device="disk">'
                f'<source file="/var/lib/kdive/rootfs.qcow2"/>'
                f'<target dev="vda" bus="virtio"/></disk></devices></domain>'
            )
        )

    def metadata(self, kind: int, uri: str | None, flags: int) -> str:
        if self.raise_code is not None:
            raise libvirt_error(self.raise_code)
        if self.system_id is None:
            raise libvirt_error(libvirt.VIR_ERR_NO_DOMAIN_METADATA)
        return f'<kdive:system xmlns:kdive="{uri}">{self.system_id}</kdive:system>'

    def _maybe_raise(self, op: str) -> None:
        code = self.raise_on.get(op)
        if code is not None:
            raise libvirt_error(code)

    def create(self) -> int:
        self.calls.append("create")
        self._maybe_raise("create")
        return 0

    def destroy(self) -> int:
        self.calls.append("destroy")
        self._maybe_raise("destroy")
        return 0

    def undefine(self) -> int:
        self.calls.append("undefine")
        self._maybe_raise("undefine")
        return 0

    def undefineFlags(self, flags: int) -> int:  # noqa: N802 - mirrors the libvirt binding name
        self.calls.append("undefine")
        self._maybe_raise("undefine")
        return 0

    def reset(self, flags: int = 0) -> int:
        self.calls.append("reset")
        self._maybe_raise("reset")
        return 0

    def reboot(self, flags: int = 0) -> int:
        self.calls.append("reboot")
        self._maybe_raise("reboot")
        return 0

    def resume(self) -> int:
        self.calls.append("resume")
        self._maybe_raise("resume")
        return 0

    def injectNMI(self, flags: int = 0) -> int:  # noqa: N802 - mirrors the libvirt binding name
        self.calls.append("injectNMI")
        self._maybe_raise("injectNMI")
        return 0

    def isActive(self) -> int:  # noqa: N802 - mirrors the libvirt binding name
        return 1 if self.active else 0

    def shutdown(self) -> int:
        self.calls.append("shutdown")
        self._maybe_raise("shutdown")
        if self.run_state not in (libvirt.VIR_DOMAIN_RUNNING, libvirt.VIR_DOMAIN_BLOCKED):
            raise libvirt_error(libvirt.VIR_ERR_OPERATION_INVALID)  # libvirt: not running
        if self.honours_shutdown:
            self.active = False
        return 0

    def state(self, flags: int = 0) -> list[int]:
        return [self.run_state if self.active else libvirt.VIR_DOMAIN_SHUTOFF, 0]

    def sendKey(  # noqa: N802 - mirrors the libvirt binding name
        self, codeset: int, holdtime: int, keycodes: list[int], nkeycodes: int, flags: int
    ) -> int:
        self.calls.append("sendKey")
        self.sent_keys.append((codeset, list(keycodes)))
        self._maybe_raise("sendKey")
        return 0

    def openConsole(  # noqa: N802 - mirrors the libvirt binding name
        self, dev_name: object, st: object, flags: int
    ) -> int:
        self._maybe_raise("openConsole")
        self.console_opens.append((dev_name, flags))
        return 0


@dataclass
class FakeNodeDevice:
    """A libvirt node device exposing name()/XMLDesc(), for PCIe discovery tests."""

    device_name: str
    xml: str

    def name(self) -> str:
        return self.device_name

    def XMLDesc(self, flags: int = 0) -> str:  # noqa: N802 - mirrors the libvirt binding name
        return self.xml


def pci_nodedev_xml(
    *,
    name: str = "pci_0000_3b_00_0",
    cls: str = "0x020000",
    domain: int = 0,
    bus: int = 0x3B,
    slot: int = 0,
    function: int = 0,
    vendor_id: str = "0x8086",
    device_id: str = "0x1572",
    product_label: str | None = "Ethernet Controller X710",
) -> str:
    """Render a libvirt nodedev PCI XML; bus/slot/function are DECIMAL like real nodedev."""
    product = (
        f"<product id='{device_id}'>{product_label}</product>"
        if product_label is not None
        else f"<product id='{device_id}'/>"
    )
    return (
        f"<device><name>{name}</name>"
        f"<capability type='pci'>"
        f"<class>{cls}</class>"
        f"<domain>{domain}</domain><bus>{bus}</bus>"
        f"<slot>{slot}</slot><function>{function}</function>"
        f"{product}"
        f"<vendor id='{vendor_id}'>Intel Corporation</vendor>"
        f"</capability></device>"
    )


@dataclass
class FakeLibvirtConn:
    caps_xml: str = _CAPS_XML
    info: list[object] = field(default_factory=lambda: ["x86_64", 16384, 8, 2400, 1, 1, 4, 2])
    domains: list[FakeDomain] = field(default_factory=list)
    node_devices: list[FakeNodeDevice] = field(default_factory=list)  # PCI nodedev inventory
    lookup: dict[str, FakeDomain] = field(default_factory=dict)  # name -> domain for control ops
    defined_xml: list[str] = field(default_factory=list)  # captures defineXML payloads in order
    define_error: int | None = None  # libvirt error code defineXML raises, if set
    domcaps_by_arch: dict[str, str] = field(
        default_factory=dict
    )  # arch -> getDomainCapabilities XML
    domcaps_error_arches: set[str] = field(default_factory=set)  # arches whose domcaps read raises
    stream: FakeConsoleStream = field(default_factory=FakeConsoleStream)  # newStream() result
    stream_flags: list[int] = field(default_factory=list)  # newStream() flags in call order
    closes: int = 0  # close() call count
    pools: HostIdPools = field(default_factory=HostIdPools)  # the host-ID pool, by default none

    def getInfo(self) -> list[object]:
        return self.info

    def getCapabilities(self) -> str:
        return self.caps_xml

    def getDomainCapabilities(  # noqa: N802 - mirrors the libvirt binding name
        self,
        emulatorbin: str | None = None,
        arch: str | None = None,
        machine: str | None = None,
        virttype: str | None = None,
        flags: int = 0,
    ) -> str:
        if arch in self.domcaps_error_arches:
            raise libvirt_error(libvirt.VIR_ERR_NO_SUPPORT)
        return self.domcaps_by_arch.get(arch or "", "")

    def listAllDevices(self, flags: int = 0) -> list[FakeNodeDevice]:  # noqa: N802
        return self.node_devices

    def listAllDomains(self, flags: int = 0) -> list[FakeDomain]:
        return self.domains

    def storagePoolLookupByName(self, name: str) -> FakePool:  # noqa: N802
        return self.pools.storagePoolLookupByName(name)

    def lookupByName(self, name: str) -> FakeDomain:
        domain = self.lookup.get(name)
        if domain is None:
            raise libvirt_error(libvirt.VIR_ERR_NO_DOMAIN)
        return domain

    def defineXML(self, xml: str) -> FakeDomain:  # noqa: N802 - mirrors the libvirt binding name
        self.defined_xml.append(xml)
        if self.define_error is not None:
            raise libvirt_error(self.define_error)
        # Return (and register) a domain keyed on the rendered <name>, so a later
        # lookupByName(domain_name) in boot() finds the just-defined domain.
        return self.lookup.setdefault(
            _name_from_domain_xml(xml), FakeDomain(domain_name="defined", system_id=None)
        )

    def newStream(self, flags: int = 0) -> FakeConsoleStream:  # noqa: N802 - binding name
        self.stream_flags.append(flags)
        return self.stream

    def close(self) -> int:
        self.closes += 1
        return 0


def _name_from_domain_xml(xml: str) -> str:
    """Extract the <name> text from a rendered domain XML (test helper)."""
    import xml.etree.ElementTree as ET

    name_el = ET.fromstring(xml).find("name")  # noqa: S314 - trusted, self-rendered test XML
    return name_el.text or "" if name_el is not None else ""


def owned_domain_xml(
    system_id: UUID,
    *,
    name: str | None = None,
    owner: UUID | None = None,
    disk: str | None = None,
    os: str = "",
) -> str:
    """The parts of a System's domain definition that show whose it is (#3947)."""
    return (
        f"<domain><name>{name or domain_name_for(system_id)}</name>"
        f'<metadata><kdive:system xmlns:kdive="{KDIVE_METADATA_NS}">{owner or system_id}'
        "</kdive:system></metadata>"
        f"{os}<devices><disk type='file' device='disk'><driver name='qemu' type='qcow2'/>"
        f"<source file='{disk or overlay_path(system_id)}'/>"
        "<target dev='vda' bus='virtio'/></disk></devices></domain>"
    )
