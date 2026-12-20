#!/usr/bin/python3 -I
"""Load or unload a KDIVE session guest's per-domain AppArmor profile (ADR-0879).

The libvirt qemu hook runs this as root through sudo, with the domain XML on stdin:
``prepare`` before QEMU starts, ``release`` after it stops. A refusal exits 1 with one line on
stderr, and libvirt then stops the domain start. It drives virt-aa-helper as libvirt's own
AppArmor driver does: -c or -r, then -F per path, and -D, which keeps the profile file.
Standard library only: it runs on the host's /usr/bin/python3, outside any KDIVE venv.
"""

from __future__ import annotations

import os
import pwd
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

VIRT_AA_HELPER = "/usr/lib/libvirt/virt-aa-helper"
SHIM_DIR = "/usr/lib/kdive/qemu-confine"
# Paths QEMU opens by name after the hook ran, each scoped to one domain. They mirror the rules
# virt-aa-helper writes for a system-mode QEMU domain, at the session daemon's locations. The
# host-dump entry is the one unscoped path: libvirt hands QEMU an open descriptor for the
# capture file (ADR-0211), whose directory name is random, so every guest may write any capture.
DOMAIN_PATHS = (
    "{home}/.config/libvirt/qemu/lib/domain-{id}-*/*",
    "/run/kdive/live-libvirt/libvirt/qemu/run/{name}.pid",
    "/run/kdive/live-libvirt/libvirt/qemu/run/channel/{id}-*/*",
    "/var/lib/kdive/pcap/{system_id}/*.pcap",
    "/var/lib/kdive/host-dump/capture-*/vmcore",
)
MAX_XML_BYTES = 1024 * 1024
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_UUID_RE = re.compile(_UUID)
_SYSTEM_NAME_RE = re.compile(f"kdive-({_UUID})")
_NAME_RE = re.compile(r"[A-Za-z0-9._+-]+")
_EMULATOR_NAME_RE = re.compile(r"qemu-system-[a-z0-9_]+")
_OPERATIONS = ("prepare", "release")

Runner = Callable[[Sequence[str], bytes], int]


class Refused(Exception):
    """A check failed; the message names the check and the operator's remedy."""


@dataclass(frozen=True)
class Paths:
    profile_dir: Path = Path("/etc/apparmor.d/libvirt")
    marker_dir: Path = Path("/var/lib/kdive/guest-apparmor")
    proc_root: Path = Path("/proc")


@dataclass(frozen=True)
class Domain:
    uuid: str
    domain_id: str | None
    name: str
    emulator: str | None
    xml: bytes

    @property
    def profile(self) -> str:
        return f"libvirt-{self.uuid}"


def read_xml(stream: BinaryIO) -> bytes:
    data = stream.read(MAX_XML_BYTES + 1)
    if len(data) > MAX_XML_BYTES:
        raise Refused(f"domain XML exceeds {MAX_XML_BYTES} bytes")
    # The byte search below only sees declarations in an ASCII-compatible encoding. UTF-16 and
    # UTF-32 put NUL bytes in every ASCII character, and expat reads them on their own.
    if b"\0" in data:
        raise Refused("domain XML carries a NUL byte; libvirt sends UTF-8")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Refused(f"domain XML is not UTF-8: {exc.reason}") from exc
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise Refused("domain XML carries a DOCTYPE or ENTITY declaration")
    return data


def parse_domain(xml: bytes) -> Domain:
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise Refused(f"domain XML does not parse: {exc}") from exc
    if root.tag != "domain":
        raise Refused(f"XML root is <{root.tag}>, not <domain>")
    uuid = (root.findtext("uuid") or "").strip()
    if not _UUID_RE.fullmatch(uuid):
        raise Refused(f"domain uuid {uuid!r} is not a canonical lowercase UUID")
    emulator = root.findtext("devices/emulator")
    return Domain(
        uuid=uuid,
        domain_id=root.get("id"),
        name=(root.findtext("name") or "").strip(),
        emulator=emulator.strip() if emulator is not None else None,
        xml=xml,
    )


def operator_home(environ: Mapping[str, str]) -> str:
    uid = environ.get("SUDO_UID", "")
    if not uid.isdecimal():
        raise Refused("SUDO_UID is not set; run this only through the KDIVE hook's sudo rule")
    try:
        return pwd.getpwuid(int(uid)).pw_dir
    except KeyError as exc:
        raise Refused(f"SUDO_UID {uid} names no account") from exc


def profile_in_use(proc_root: Path, profile: str) -> bool:
    prefix = f"{profile} ".encode()
    for entry in proc_root.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            label = (entry / "attr" / "current").read_bytes()
        except OSError:
            continue
        if label.startswith(prefix):
            return True
    return False


def render_paths(domain_id: str, name: str, home: str) -> list[str]:
    system = _SYSTEM_NAME_RE.fullmatch(name)
    paths = []
    for template in DOMAIN_PATHS:
        if "{system_id}" in template:
            if system is None:
                continue
            template = template.replace("{system_id}", system.group(1))
        paths.append(
            template.replace("{home}", home).replace("{id}", domain_id).replace("{name}", name)
        )
    return paths


def _require_prepare_inputs(domain: Domain) -> tuple[str, str]:
    if domain.domain_id is None or not domain.domain_id.isdecimal():
        raise Refused(f"domain id {domain.domain_id!r} is not decimal")
    if not _NAME_RE.fullmatch(domain.name):
        raise Refused(f"domain name {domain.name!r} is outside [A-Za-z0-9._+-]")
    emulator = Path(domain.emulator) if domain.emulator else None
    if (
        emulator is None
        or str(emulator.parent) != SHIM_DIR
        or not _EMULATOR_NAME_RE.fullmatch(emulator.name)
    ):
        raise Refused(
            f"domain {domain.name} uses emulator {domain.emulator!r}, not one in {SHIM_DIR}; "
            "drain Systems, restart the session daemon so its PATH starts with that directory "
            "(systemctl restart kdive-libvirtd-live.service on a runner; on a local host, stop "
            "it and run just prepare-local-libvirt-host), and define the domain again"
        )
    return domain.domain_id, domain.name


def _refuse_in_use(paths: Paths, domain: Domain) -> None:
    if profile_in_use(paths.proc_root, domain.profile):
        raise Refused(f"a running process is confined by {domain.profile}")


def _helper(run: Runner, xml: bytes, *args: str) -> None:
    if run([VIRT_AA_HELPER, *args], xml) != 0:
        raise Refused(f"{VIRT_AA_HELPER} {' '.join(args)} failed")


def prepare(paths: Paths, domain: Domain, home: str, run: Runner) -> None:
    domain_id, name = _require_prepare_inputs(domain)
    _refuse_in_use(paths, domain)
    marker = paths.marker_dir / domain.uuid
    profile_file = paths.profile_dir / domain.profile
    if profile_file.exists() and not marker.exists():
        raise Refused(
            f"{domain.profile} exists without a KDIVE marker. Before reuse, verify ownership "
            "and follow the AppArmor reinstallation instructions in docs/operating/install.md"
        )
    mode = "-r" if profile_file.exists() else "-c"
    marker.touch(mode=0o600)
    try:
        _helper(run, domain.xml, mode, "-u", domain.profile)
        for path in render_paths(domain_id, name, home):
            _helper(run, domain.xml, "-r", "-u", domain.profile, "-F", path)
    except Refused as exc:
        if run([VIRT_AA_HELPER, "-D", "-u", domain.profile], b"") != 0:
            raise Refused(
                f"{exc}; unloading also failed: run sudo {VIRT_AA_HELPER} -D -u {domain.profile}"
            ) from exc
        if not profile_file.exists():
            marker.unlink(missing_ok=True)
        raise


def release(paths: Paths, domain: Domain, run: Runner) -> None:
    if not (paths.marker_dir / domain.uuid).exists():
        return
    _refuse_in_use(paths, domain)
    _helper(run, b"", "-D", "-u", domain.profile)


def _run(argv: Sequence[str], stdin: bytes) -> int:
    return subprocess.run(list(argv), input=stdin, check=False).returncode


def main(
    argv: Sequence[str],
    stdin: BinaryIO,
    environ: Mapping[str, str],
    run: Runner = _run,
    paths: Paths | None = None,
) -> int:
    if len(argv) != 1 or argv[0] not in _OPERATIONS:
        print("usage: kdive-guest-apparmor prepare|release < domain.xml", file=sys.stderr)
        return 2
    active = paths if paths is not None else Paths()
    try:
        domain = parse_domain(read_xml(stdin))
        if argv[0] == "prepare":
            prepare(active, domain, operator_home(environ), run)
        else:
            release(active, domain, run)
    except Refused as exc:
        print(f"kdive-guest-apparmor: {argv[0]}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.stdin.buffer, os.environ))
