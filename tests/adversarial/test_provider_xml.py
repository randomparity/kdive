"""Adversarial: XML handling across the local-libvirt provider planes.

Two surfaces:
  * **Construction** — `render_domain_xml` (provisioning) and the install plane's
    direct-kernel `<os>` rewrite build XML with `ElementTree`, so a hostile profile or
    cmdline value must round-trip as data, never inject elements/attributes.
  * **Parsing of libvirtd output** — `discovery` treats libvirtd-emitted XML
    (capabilities, domain metadata) as a *trust boundary* and parses it with
    `defusedxml`, neutralizing entity-expansion (billion-laughs). The install plane
    reads the same source (`domain.XMLDesc()`); it must defend it the same way.

The install-plane entity-expansion test guards the provider boundary against XXE.
"""

from __future__ import annotations

import io
import tarfile
import xml.etree.ElementTree as ET
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st

from kdive.artifacts.storage import StreamedArtifact
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.profiles.provisioning import ProvisioningProfile
from kdive.providers.local_libvirt.lifecycle.install import LocalLibvirtInstall, ReadinessResult
from kdive.providers.local_libvirt.lifecycle.provisioning import render_domain_xml
from kdive.providers.ports.lifecycle import InstallRequest
from kdive.providers.shared.libvirt_xml import parse_capabilities_arch, parse_metadata_system_id
from tests.providers.local_libvirt.fakes import FakeDomain, FakeLibvirtConn, owned_domain_xml

_SYS = UUID("11111111-1111-1111-1111-111111111111")
_RUN = UUID("22222222-2222-2222-2222-222222222222")


def _request(*, cmdline: str) -> InstallRequest:
    return InstallRequest(system_id=_SYS, run_id=_RUN, kernel_ref="kref", cmdline=cmdline)


def _combined_kernel_tar() -> bytes:
    """The unified `kernel` artifact: a gzip tar of boot/vmlinuz + lib/modules/<ver>/."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in (
            ("boot/vmlinuz", b"\x00" * 0x202 + b"HdrS" + b"\x00" * 16),
            ("lib/modules/6.9.0/modules.dep", b""),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


# A DOCTYPE + nested-entity document: the seed of a billion-laughs expansion. stdlib
# ElementTree expands it; defusedxml refuses it.
# The definition of an owned domain, so that only the DOCTYPE can get it refused.
_ENTITY_BOMB_OS = """<?xml version="1.0"?>
<!DOCTYPE domain [
  <!ENTITY a "AAAAAAAAAA">
  <!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">
]>
""" + owned_domain_xml(
    _SYS, os="<os><type arch='x86_64' machine='q35'>hvm</type></os><description>&b;</description>"
)


def _profile(
    *, arch: str = "x86_64", rootfs: str = "/var/lib/kdive/rootfs.qcow2"
) -> ProvisioningProfile:
    return ProvisioningProfile.parse(
        {
            "schema_version": 1,
            "arch": arch,
            "vcpu": 2,
            "memory_mb": 2048,
            "disk_gb": 20,
            "boot_method": "direct-kernel",
            "kernel_source_ref": "git+https://git.kernel.org/pub/scm/linux.git#v6.9",
            "provider": {
                "local-libvirt": {
                    "domain_xml_params": {},
                    "rootfs": {"kind": "local", "path": rootfs},
                    "crashkernel": "256M",
                }
            },
        }
    )


# --- construction: hostile values are data, not markup -------------------------------

_hostile = st.sampled_from(
    [
        'x"/></source><evil for="injection"/><source file="',
        "</domain><domain><name>pwned</name>",
        "a & b < c > d",
        "'; <!ENTITY x SYSTEM 'file:///etc/passwd'>",
        "quote\"and'apos",
        "normal-value",
    ]
)


@given(rootfs=_hostile)
def test_render_domain_xml_never_lets_a_profile_value_inject_markup(rootfs: str) -> None:
    rootfs_path = f"/var/lib/kdive/{rootfs}"
    # Drive the hostile value through both the disk attr and the new baseline <kernel> text path.
    xml = render_domain_xml(
        _SYS, _profile(), disk_path=rootfs_path, kernel_path=Path(rootfs_path), ssh_port=22022
    )
    root = ET.fromstring(xml)  # noqa: S314 - self-rendered, asserting structure
    # Exactly one disk source, and its file attr equals the hostile value verbatim — the
    # value crossed as an attribute, creating no new elements.
    sources = root.findall("./devices/disk/source")
    assert len(sources) == 1
    assert sources[0].get("file") == rootfs_path
    # The hostile value also crossed as <kernel> text (Path-normalized), spawning no new elements.
    kernels = root.findall("./os/kernel")
    assert len(kernels) == 1
    assert kernels[0].text == str(Path(rootfs_path))
    assert root.find("evil") is None and root.tag == "domain"


def test_console_log_element_pins_append_on() -> None:
    # ADR-0576: append='on' keeps virtlogd attached to the worker-created console inode —
    # under libvirt 12 an append='off' start unlinks+recreates the log as root:0600, which
    # fixed non-root workers cannot read. The stale-prior-boot hazard is answered by the
    # worker's identity-checked per-start truncate, not by virtlogd truncation.
    domain = ET.fromstring(  # noqa: S314 - self-rendered
        render_domain_xml(
            _SYS,
            _profile(),
            disk_path="/var/lib/kdive/rootfs/base.qcow2",
            kernel_path=Path("/var/lib/kdive/rootfs/k/kernel"),
            ssh_port=22022,
        )
    )
    logs = domain.findall("./devices/serial/log")
    assert logs, "the always-on serial console <log> tee must be present (ADR-0049 §4)"
    for log in logs:
        assert log.get("append") == "on"


# --- parsing libvirtd output: install must defend XMLDesc like discovery does --------


@contextmanager
def _stream_combined(_ref: str, _version_id: str | None = None) -> Generator[StreamedArtifact]:
    yield StreamedArtifact(io.BytesIO(_combined_kernel_tar()), Sensitivity.SENSITIVE, "build")


def _installer(conn: FakeLibvirtConn, staging_root: Path) -> LocalLibvirtInstall:
    return LocalLibvirtInstall(
        connect=lambda: conn,
        stream_kernel=_stream_combined,
        fetch_initrd=lambda ref, dest, version_id: dest.write_bytes(b"i"),  # ty: ignore[invalid-argument-type]
        readiness=lambda system_id: ReadinessResult(answered=True, ok=True),
        staging_root=staging_root,
        boot_window_polls=3,
        prepare_console=lambda _sid: None,
    )


def test_install_rejects_entity_expansion_in_domain_xmldesc(tmp_path: Path) -> None:
    # A domain whose XMLDesc carries a DOCTYPE + entities must be refused: its ownership cannot
    # be read, and it is never silently entity-expanded the way stdlib ElementTree does.
    domain = FakeDomain(domain_name=f"kdive-{_SYS}", system_id=str(_SYS), xml_desc=_ENTITY_BOMB_OS)
    conn = FakeLibvirtConn(lookup={domain.domain_name: domain})
    inst = _installer(conn, tmp_path)
    with pytest.raises(CategorizedError) as exc:
        inst.install(_request(cmdline="console=ttyS0"))
    assert exc.value.category is ErrorCategory.CONFLICT
    assert exc.value.details["reason"] == "domain_ownership_unproved"
    # And it never reached defineXML with an expanded document.
    assert conn.defined_xml == []


def test_install_still_accepts_a_benign_xmldesc(tmp_path: Path) -> None:
    # Guard against over-rejecting: a normal libvirt XMLDesc (no DOCTYPE) still installs.
    benign = owned_domain_xml(_SYS, os="<os><type arch='x86_64' machine='q35'>hvm</type></os>")
    domain = FakeDomain(domain_name=f"kdive-{_SYS}", system_id=str(_SYS), xml_desc=benign)
    conn = FakeLibvirtConn(lookup={domain.domain_name: domain})
    inst = _installer(conn, tmp_path)
    inst.install(_request(cmdline="console=ttyS0 crashkernel=256M"))
    assert len(conn.defined_xml) == 1
    os_el = ET.fromstring(conn.defined_xml[0]).find("os")  # noqa: S314 - self-rendered
    assert os_el is not None and os_el.find("kernel") is not None


# --- discovery: the documented trust-boundary parse contract -------------------------

_CAPS_BOMB = """<?xml version="1.0"?>
<!DOCTYPE capabilities [ <!ENTITY a "AAAA"> <!ENTITY b "&a;&a;&a;&a;&a;"> ]>
<capabilities><host><cpu><arch>&b;</arch></cpu></host></capabilities>"""

_META_BOMB = """<?xml version="1.0"?>
<!DOCTYPE kdive [ <!ENTITY a "AAAA"> <!ENTITY b "&a;&a;&a;&a;&a;"> ]>
<kdive:system xmlns:kdive="https://kdive.dev/libvirt/1">&b;</kdive:system>"""


def test_parse_arch_reads_valid_caps_and_unknowns_malformed() -> None:
    valid = "<capabilities><host><cpu><arch>aarch64</arch></cpu></host></capabilities>"
    assert parse_capabilities_arch(valid) == "aarch64"
    assert parse_capabilities_arch("<capabilities><host/></capabilities>") == "unknown"
    assert parse_capabilities_arch("<not-closed") == "unknown"


def test_parse_arch_returns_unknown_for_forbidden_xml() -> None:
    assert parse_capabilities_arch(_CAPS_BOMB) == "unknown"


def test_parse_system_id_reads_valid_and_none_on_malformed() -> None:
    meta = '<kdive:system xmlns:kdive="https://kdive.dev/libvirt/1">abc-123</kdive:system>'
    assert parse_metadata_system_id(meta) == "abc-123"
    empty = '<kdive:system xmlns:kdive="https://kdive.dev/libvirt/1"></kdive:system>'
    assert parse_metadata_system_id(empty) is None
    assert parse_metadata_system_id("<broken") is None


def test_parse_system_id_returns_none_for_forbidden_xml() -> None:
    assert parse_metadata_system_id(_META_BOMB) is None
