"""Live proof for #747 (ADR-0233): real libvirt accepts kdive's gdbstub+preserve domain XML,
and actual GDB reads registers from the gdbstub on a preserved early-boot panic.

`live_vm`-gated (bzimage family, ADR-0392). The operator points ``KDIVE_LIVE_VM_BZIMAGE`` at a
kernel image that panics early in boot when it cannot mount its root (a bare bzImage with no
usable rootfs), optionally overriding ``KDIVE_LIBVIRT_URI`` (default ``qemu:///session`` so it
needs no root). The test renders the real provisioning XML (its SUT) with the direct-kernel
``<os>`` the install step adds in the full pipeline, sets a panic-halting cmdline, and hands the
finished XML to
``boot_gdbstub_domain`` — which starts the domain against a deliberately empty disk to
force the panic, waits for it, and tears the transient domain down. The test then makes an
actual bounded native GDB attachment and reads registers.

The rendered XML is stripped of its production ownership claim first (#1968); the unmarked tests
below hold that contract so the gated proof cannot silently regain it.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import pytest

from kdive.domain.platform.arch_traits import arch_traits
from kdive.profiles.provisioning import ProvisioningProfile
from kdive.providers.local_libvirt.lifecycle.xml import render_domain_xml
from kdive.providers.shared.libvirt_xml import KDIVE_METADATA_NS, QEMU_NS
from kdive.providers.shared.runtime_paths import system_id_from_domain_name
from kdive.testing.live_vm import boot_gdbstub_domain
from tests.live_vm import require_live_vm_bzimage, require_native_guest_arch
from tests.support import loopback_ports
from tests.support.domain_ownership import drop_ownership_metadata

# Ports for the XML-only tests, which never open them; the live test asks the OS for free ones.
_GDB_PORT = 51234
_SSH_PORT = 51235
# Non-convention name prefix, so ``system_id_from_domain_name`` rejects it — see
# ``_render_preserve_domain``. Matches the ``kdive-<purpose>-live-`` form the other live throwaway
# domains use, which keeps the domain recognisable as kdive test debris to an operator.
_DOMAIN_NAME_PREFIX = "kdive-preserve-live-"


@pytest.mark.live_vm
@pytest.mark.live_vm_throwaway
def test_live_vm_preserve_crash_stub_is_reachable(tmp_path: Path) -> None:  # pragma: no cover
    contract = require_live_vm_bzimage()
    arch = require_native_guest_arch()
    try:
        import libvirt  # noqa: F401, PLC0415  # operator-provided; presence gates the live boot
    except ImportError:
        pytest.skip("libvirt-python unavailable")

    garbage_disk = tmp_path / "garbage.qcow2"
    console = tmp_path / "console.log"
    _make_empty_qcow2(garbage_disk)
    console.write_text("")

    # QEMU binds both ports, so a fixed one fails the boot when another socket holds it. The SSH
    # forward is required on every rendered domain (ADR-0281) though this boot never reaches sshd.
    gdb_port, ssh_port = loopback_ports.ephemeral_port_pair()
    final_xml = _render_preserve_domain(
        bzimage=contract.bzimage,
        disk=garbage_disk,
        console=console,
        arch=arch,
        gdb_port=gdb_port,
        ssh_port=ssh_port,
    )

    # The harness boot both proves libvirt accepts the new pvpanic + <on_crash>preserve</on_crash>
    # + -gdb passthrough XML (createXML raising is a failure) and waits for the early-boot panic.
    with boot_gdbstub_domain(
        final_xml,
        uri=contract.libvirt_uri,
        wait_for="panic",
        console_log=console,
    ):
        # The crash signal is the console panic; the stub stays reachable on the halted vCPU
        # (domain may remain RUNNING with panic=0, so this does NOT assert VIR_DOMAIN_CRASHED).
        _assert_gdb_registers(gdb_port)


def test_preserve_domain_claims_no_production_ownership(tmp_path: Path) -> None:
    """The transient preserve domain must not self-identify as a kdive-owned System (#1968).

    ``repair_leaked_domains`` resolves ownership as ``domain.system_id or
    system_id_from_domain_name(domain.name)``, so a concurrently running production reconciler
    closes the host for this domain unless *both* signals are gone: the ``<metadata>`` ownership
    tag ``render_domain_xml`` stamps with the throwaway ``uuid4()``, and the rendered
    ``kdive-<uuid>`` name the reaper falls back to when the tag is absent. #1930 closed only the
    metadata path for the two live-debug helpers, which is enough for them because they also
    rename; this domain kept its convention-shaped name, so the fallback still matched.
    """
    root = ET.fromstring(_rendered(tmp_path))  # noqa: S314 - kdive-rendered, trusted

    assert root.find("metadata") is None, "transient domain still claims kdive ownership"
    assert KDIVE_METADATA_NS not in ET.tostring(root, encoding="unicode")
    name = root.findtext("name")
    assert name is not None and name.startswith(_DOMAIN_NAME_PREFIX), name
    assert system_id_from_domain_name(name) is None, "name still reaps by convention"


@pytest.mark.parametrize("arch", ["x86_64", "ppc64le"])
def test_preserve_domain_keeps_production_gdbstub_xml(tmp_path: Path, arch: str) -> None:
    """Disowning the domain must remove only the claim, not the production XML under test."""
    root = ET.fromstring(_rendered(tmp_path, arch=arch))  # noqa: S314 - kdive-rendered, trusted
    traits = arch_traits(arch)

    arg_path = f"./{{{QEMU_NS}}}commandline/{{{QEMU_NS}}}arg"
    args = [arg.get("value") for arg in root.findall(arg_path)]
    assert "-gdb" in args
    assert f"tcp:127.0.0.1:{_GDB_PORT}" in args
    # The preserve half of the SUT: pvpanic notifies the host, <on_crash> holds the vCPUs.
    assert root.find("./devices/panic[@model='pvpanic']") is not None
    assert root.findtext("on_crash") == "preserve"
    # One <kernel>/<cmdline>: libvirt honours only the first <cmdline>, so a second is dead.
    assert len(root.findall("./os/kernel")) == 1
    assert [el.text for el in root.findall("./os/cmdline")] == [
        f"console={traits.console_device} panic=0 root=/dev/vda"
    ]
    # The machine comes from the arch traits, not a pinned versioned machine type (#2694).
    os_type = root.find("./os/type")
    assert os_type is not None
    assert (os_type.get("arch"), os_type.get("machine")) == (arch, traits.machine)
    assert root.find("./devices/disk/source") is not None
    assert root.find("./devices/serial/log") is not None


def test_preserve_domain_name_is_unique_per_render(tmp_path: Path) -> None:
    """Two concurrent live runs must not collide on the libvirt domain name."""
    assert _name_of(_rendered(tmp_path)) != _name_of(_rendered(tmp_path))


def test_live_preserve_path_boots_and_attaches_on_os_chosen_ports(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Run the live test body with its host boundaries faked, so fixed ports cannot come back."""
    booted: list[str] = []
    attached: list[list[str]] = []
    contract = SimpleNamespace(bzimage=tmp_path / "bzImage", libvirt_uri="qemu:///session")
    module = sys.modules[__name__]
    monkeypatch.setitem(sys.modules, "libvirt", ModuleType("libvirt"))
    monkeypatch.setattr(module, "require_live_vm_bzimage", lambda: contract)
    monkeypatch.setattr(module, "require_native_guest_arch", lambda: "x86_64")
    monkeypatch.setattr(module, "_make_empty_qcow2", lambda path: None)
    monkeypatch.setattr(
        module, "boot_gdbstub_domain", lambda xml, **kwargs: nullcontext(booted.append(xml))
    )
    monkeypatch.setattr(loopback_ports, "ephemeral_port_pair", lambda: (40001, 40002))
    monkeypatch.setattr(shutil, "which", lambda name: "/test/gdb")

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        attached.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="rip 0x1234 0x1234\n", stderr="")

    monkeypatch.setattr(subprocess, "run", run)

    test_live_vm_preserve_crash_stub_is_reachable(tmp_path)

    (xml,) = booted
    root = ET.fromstring(xml)  # noqa: S314 - kdive-rendered, trusted
    arg_path = f"./{{{QEMU_NS}}}commandline/{{{QEMU_NS}}}arg"
    args = [arg.get("value", "") for arg in root.findall(arg_path)]
    assert "tcp:127.0.0.1:40001" in args
    assert any("hostfwd=tcp:127.0.0.1:40002-:22" in arg for arg in args), args
    (command,) = attached
    assert "target remote 127.0.0.1:40001" in command


def _rendered(tmp_path: Path, *, arch: str = "x86_64") -> str:
    """The finished XML for the unmarked contract tests; the paths need not exist to render."""
    return _render_preserve_domain(
        bzimage=tmp_path / "bzImage",
        disk=tmp_path / "garbage.qcow2",
        console=tmp_path / "console.log",
        arch=arch,
        gdb_port=_GDB_PORT,
        ssh_port=_SSH_PORT,
    )


def _name_of(xml: str) -> str:
    name = ET.fromstring(xml).findtext("name")  # noqa: S314 - kdive-rendered, trusted
    assert name is not None
    return name


def _render_preserve_domain(
    *, bzimage: Path, disk: Path, console: Path, arch: str, gdb_port: int, ssh_port: int
) -> str:
    """Render the production preserve+gdbstub XML, then adapt it for a transient live boot.

    Everything libvirt is being asked to accept stays production output: the pvpanic device,
    ``<on_crash>preserve</on_crash>``, the ``-gdb`` passthrough, the SSH forward, and the disk.
    Only the ownership claim and the boot-specific values are rewritten — the direct-kernel
    ``<cmdline>`` and a writable serial log.
    """
    profile = ProvisioningProfile.parse(_profile_data(disk, arch))
    base_xml = render_domain_xml(
        uuid4(),
        profile,
        disk_path=str(disk),
        gdb_port=gdb_port,
        ssh_port=ssh_port,
        kernel_path=bzimage,
    )
    root = ET.fromstring(base_xml)  # noqa: S314 - kdive-rendered, trusted
    drop_ownership_metadata(root)
    # The second ownership signal: with the metadata gone, repair_leaked_domains falls back to
    # system_id_from_domain_name, which the rendered kdive-<uuid> name still satisfies. Nothing
    # looks this domain up by name — boot_gdbstub_domain reads it only for LiveDomain.name and
    # its timeout message — so a per-render unique, non-convention name is free to use.
    name = root.find("name")
    assert name is not None
    name.text = f"{_DOMAIN_NAME_PREFIX}{uuid4().hex[:12]}"
    # render_domain_xml already emitted the direct-kernel <kernel> and <cmdline> (kernel_path
    # above); rewrite that cmdline, since libvirt ignores a second one. No usable rootfs in the
    # empty disk -> VFS panic; panic=0 halts (does not reboot).
    cmdline = root.find("./os/cmdline")
    assert cmdline is not None
    cmdline.text = f"console={arch_traits(arch).console_device} panic=0 root=/dev/vda"
    serial_log = root.find("./devices/serial/log")
    assert serial_log is not None
    serial_log.set("file", str(console))
    return ET.tostring(root, encoding="unicode")


def _profile_data(disk: Path, arch: str) -> dict[str, object]:
    return {
        "schema_version": 1,
        "arch": arch,
        "vcpu": 2,
        "memory_mb": 1024,
        "disk_gb": 5,
        "boot_method": "direct-kernel",
        "kernel_source_ref": "git+https://git.kernel.org/pub/scm/linux.git#v6.9",
        "provider": {
            "local-libvirt": {
                "rootfs": {"kind": "local", "path": str(disk)},
                "debug": {"gdbstub": True, "preserve_on_crash": True},
            }
        },
    }


def _make_empty_qcow2(path: Path) -> None:
    subprocess.run(
        ["qemu-img", "create", "-f", "qcow2", str(path), "1G"],
        check=True,
        capture_output=True,
    )


def _assert_gdb_registers(gdb_port: int) -> None:
    gdb = shutil.which("gdb")
    assert gdb is not None, (
        "panic-stub qualification requires native gdb; install the live prerequisites"
    )
    result = subprocess.run(
        [
            gdb,
            "--nx",
            "--batch",
            "-ex",
            "set confirm off",
            "-ex",
            "set remotetimeout 2",
            "-ex",
            f"target remote 127.0.0.1:{gdb_port}",
            "-ex",
            "info registers",
            "-ex",
            "disconnect",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert re.search(r"(?m)^(?:rip|eip|pc|nip)\s+0x[0-9a-fA-F]+", result.stdout), (
        "actual gdb attachment returned no program-counter register"
    )


@pytest.mark.parametrize("output", ["rip 0x1234 0x1234\n", "pc 0x1234 0x1234\n", ""])
def test_panic_stub_assertion_requires_actual_register_observation(
    monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "/test/gdb")
    seen: list[list[str]] = []

    def run(command: list[str], *, check: bool, capture_output: bool, text: bool, timeout: int):
        assert check and capture_output and text
        assert timeout == 10
        seen.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    if output:
        _assert_gdb_registers(_GDB_PORT)
    else:
        with pytest.raises(AssertionError, match="no program-counter"):
            _assert_gdb_registers(_GDB_PORT)
    assert seen == [
        [
            "/test/gdb",
            "--nx",
            "--batch",
            "-ex",
            "set confirm off",
            "-ex",
            "set remotetimeout 2",
            "-ex",
            f"target remote 127.0.0.1:{_GDB_PORT}",
            "-ex",
            "info registers",
            "-ex",
            "disconnect",
        ]
    ]


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.TimeoutExpired("gdb", 10),
        subprocess.CalledProcessError(1, "gdb"),
    ],
)
def test_panic_stub_assertion_propagates_subprocess_failure(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "/test/gdb")

    def run(*args: object, **kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(type(failure)):
        _assert_gdb_registers(_GDB_PORT)


def test_panic_stub_assertion_requires_existing_gdb(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(AssertionError, match="requires native gdb"):
        _assert_gdb_registers(_GDB_PORT)
