# AppArmor session guest confinement: plan (#3906)

Goal: on a Debian-family AppArmor host, each guest of the KDIVE session libvirtd runs as
`libvirt-<uuid> (enforce)` (spec
`docs/workflow/specs/2026-12-18-apparmor-session-guest-confinement-design.md`, ADR-0879).

Architecture: three root-owned deploy assets (a POSIX sh confinement shim, a stdlib Python
profile helper, a stdlib Python libvirt qemu hook), installed by the shared `local_worker_host` role (run by both host plays) with a sudoers
rule, a one-line daemon-profile rule and a `PATH` entry on all three session-daemon start
paths. No `src/` change.

Stack: POSIX sh, Python 3 standard library (host `/usr/bin/python3`), Ansible, pytest.

Expected implementation size: 1150–1300 changed lines (L) — about 220 helper, 55 shim, 30 hook,
250 role YAML and runner baseline, 20 start-path shell, 550–600 tests, 60 docs. Revised after the
build: the first estimate (650–850) counted neither the runner task baseline nor the refusal-path
and mutation-driven test cases the operator's design decision required.

Global Constraints:

- No change to `scripts/host_install_proof.py`, worker groups, worker libvirt URI, the
  provider-authority role, or SELinux tasks.
- The gate is the fact `local_worker_host_guest_apparmor`
  (`ansible_facts.os_family == 'Debian'` and `ansible_facts.apparmor.status == 'enabled'`).
  Install tasks run when it is true; removal tasks run when it is false.
- The helper and hook use only the Python standard library and run on the host's
  `/usr/bin/python3`; do not use 3.14-only syntax (such as `except A, B:` without parentheses).
- Guardrails (campaign rule): `just lint`, `just type`, focused pytest runs,
  `tests/test_test_module_dependencies.py`, `shellcheck` and `shfmt -i 2 -d` on shell; on macOS
  put Homebrew bash and GNU tools first on `PATH`. Do not run `just ci` or the full
  `just test-linux`.
- Prose: Milestone not Sprint; no "critical", "robust", "comprehensive", "elegant".
- Conventional Commits; trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

| File | Change | Owner after change |
|---|---|---|
| `deploy/ansible/roles/local_worker_host/files/kdive_guest_apparmor.py` | new | profile helper (Task 1) |
| `deploy/ansible/roles/local_worker_host/files/kdive-qemu-confine` | new | confinement shim (Task 2) |
| `deploy/ansible/roles/local_worker_host/files/kdive_guest_apparmor_hook.py` | new | libvirt hook (Task 2) |
| `tests/deploy/test_kdive_guest_apparmor.py` | new | helper tests |
| `tests/deploy/test_qemu_confine_shim.py` | new | shim and hook tests |
| `deploy/ansible/roles/local_worker_host/tasks/guest_apparmor.yml` | new | gate, install and removal (Task 3) |
| `deploy/ansible/roles/local_worker_host/tasks/main.yml` | import | Task 3 |
| `deploy/ansible/roles/local_worker_host/defaults/main.yml` | one path default | Task 3 |
| `deploy/ansible/roles/live_vm_host/tasks/main.yml` | `import_role`, unit `PATH`, comment | Task 3 |
| `deploy/ansible/tests/fixtures/runner-tasks-2391.txt`, `deploy/ansible/tests/run-local-worker-host.py` | runner task baseline and count | Task 3 |
| `deploy/ansible/roles/live_vm_host/tasks/verify.yml` | running-daemon `PATH` check, comment | Task 3 |
| `tests/deploy/test_live_worker_provisioning.py` | role and installer tests | Tasks 3–4 |
| `scripts/live-stack/lib.sh` | `ensure_session_libvirtd` `PATH`; refuse a live daemon without it | Task 4 |
| `deploy/systemd/install-live-worker-lifecycle.sh` | `_start_libvirt_daemon` `PATH`; refuse an adopted daemon without it | Task 4 |
| `tests/scripts/test_live_stack_scripts.py` | start-path test | Task 4 |
| `docs/operating/install.md`, `docs/operating/providers/local-libvirt.md`, `docs/operating/runbooks/live-testing.md` | confined posture | Task 5 |
| `docs/adr/0879-...md` | Status to Accepted after the operator decision | Task 5 |

## Task 1: profile helper

Verification:
- Refusals and the `virt-aa-helper` command sequence, including a second start after release.
  Mode: focused-test. `tests/deploy/test_kdive_guest_apparmor.py` (all cases below). Red:
  before the helper exists, the module load fails. Green:
  `uv run python -m pytest tests/deploy/test_kdive_guest_apparmor.py -q` → all pass.

Interfaces (later tasks rely on): installed as `/usr/lib/kdive/kdive-guest-apparmor`; argv
`prepare|release`; reads `SUDO_UID`; exit 0 ok, 1 refused, 2 usage.

Step 1. Write `tests/deploy/test_kdive_guest_apparmor.py`:

```python
"""Tests for the root profile helper kdive_guest_apparmor.py (ADR-0879)."""

from __future__ import annotations

import importlib.util
import io
import os
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType

import pytest

FILES = (
    Path(__file__).resolve().parents[2]
    / "deploy"
    / "ansible"
    / "roles"
    / "local_worker_host"
    / "files"
)
HELPER = FILES / "kdive_guest_apparmor.py"
UUID = "0b6c1d2e-3f40-4a5b-8c6d-7e8f9a0b1c2d"
SYSTEM = "11111111-2222-4333-8444-555555555555"
SHIM = "/usr/lib/kdive/qemu-confine"
VAH = "/usr/lib/libvirt/virt-aa-helper"
PROFILE = f"libvirt-{UUID}"


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("kdive_guest_apparmor", HELPER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ga = _module()


def _xml(
    *,
    uuid: str = UUID,
    emulator: str = f"{SHIM}/qemu-system-x86_64",
    name: str = f"kdive-{SYSTEM}",
    domain_id: str = "7",
) -> bytes:
    return (
        f"<domain type='kvm' id='{domain_id}'><name>{name}</name><uuid>{uuid}</uuid>"
        f"<devices><emulator>{emulator}</emulator></devices></domain>"
    ).encode()


class FakeHelper:
    """Stands in for virt-aa-helper: -c writes the profile file, -D keeps it (as upstream)."""

    def __init__(self, profile_dir: Path, fail_on: str | None = None) -> None:
        self.profile_dir = profile_dir
        self.fail_on = fail_on
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str], stdin: bytes) -> int:
        self.calls.append(list(argv))
        if self.fail_on is not None and self.fail_on in argv:
            return 1
        if argv[1] == "-c":
            (self.profile_dir / argv[3]).write_text("profile\n")
        return 0

    def modes(self) -> list[str]:
        return [call[1] for call in self.calls]


def _paths(tmp_path: Path) -> object:
    for name in ("profiles", "markers", "proc"):
        (tmp_path / name).mkdir(exist_ok=True)
    return ga.Paths(
        profile_dir=tmp_path / "profiles",
        marker_dir=tmp_path / "markers",
        proc_root=tmp_path / "proc",
    )


def _main(op: str, xml: bytes, paths: object, run: FakeHelper) -> int:
    environ = {"SUDO_UID": str(os.getuid())}
    return ga.main([op], io.BytesIO(xml), environ, run=run, paths=paths)


def _confine(tmp_path: Path, pid: str) -> None:
    attr = tmp_path / "proc" / pid / "attr"
    attr.mkdir(parents=True)
    (attr / "current").write_text(f"{PROFILE} (enforce)\n")


def test_prepare_creates_the_profile_then_appends_domain_paths(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    run = FakeHelper(tmp_path / "profiles")
    assert _main("prepare", _xml(), paths, run) == 0
    home = Path.home()
    assert run.calls == [
        [VAH, "-c", "-u", PROFILE],
        [VAH, "-r", "-u", PROFILE, "-F", f"{home}/.config/libvirt/qemu/lib/domain-7-*/*"],
        [
            VAH,
            "-r",
            "-u",
            PROFILE,
            "-F",
            f"/run/kdive/live-libvirt/libvirt/qemu/run/kdive-{SYSTEM}.pid",
        ],
        [
            VAH,
            "-r",
            "-u",
            PROFILE,
            "-F",
            "/run/kdive/live-libvirt/libvirt/qemu/run/channel/7-*/*",
        ],
        [VAH, "-r", "-u", PROFILE, "-F", f"/var/lib/kdive/pcap/{SYSTEM}/*.pcap"],
        [VAH, "-r", "-u", PROFILE, "-F", "/var/lib/kdive/host-dump/capture-*/vmcore"],
    ]
    assert (tmp_path / "markers" / UUID).exists()


def test_a_second_start_after_release_reloads_the_kept_profile(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    run = FakeHelper(tmp_path / "profiles")
    assert _main("prepare", _xml(), paths, run) == 0
    assert _main("release", _xml(), paths, run) == 0
    assert _main("prepare", _xml(), paths, run) == 0
    assert run.modes() == ["-c", *["-r"] * 5, "-D", *["-r"] * 6]
    assert (tmp_path / "markers" / UUID).exists()


def test_system_id_paths_are_skipped_for_other_domain_names(tmp_path: Path) -> None:
    run = FakeHelper(tmp_path / "profiles")
    assert _main("prepare", _xml(name="kdive-rootfs-build"), _paths(tmp_path), run) == 0
    assert [call[-1] for call in run.calls[1:]] == [
        f"{Path.home()}/.config/libvirt/qemu/lib/domain-7-*/*",
        "/run/kdive/live-libvirt/libvirt/qemu/run/kdive-rootfs-build.pid",
        "/run/kdive/live-libvirt/libvirt/qemu/run/channel/7-*/*",
        "/var/lib/kdive/host-dump/capture-*/vmcore",
    ]


@pytest.mark.parametrize(
    ("xml", "reason"),
    [
        (b"x" * (1024 * 1024 + 1), "exceeds"),
        (b"<!DOCTYPE d [<!ENTITY e 'x'>]><domain/>", "DOCTYPE"),
        ("<!DOCTYPE d [<!ENTITY e 'x'>]><domain/>".encode("utf-16"), "NUL byte"),
        (
            '<?xml version="1.0" encoding="UTF-16LE"?><domain/>'.encode("utf-16-le"),
            "NUL byte",
        ),
        (b"<domain>\xe9</domain>", "not UTF-8"),
        (b"<domain", "does not parse"),
        (b"<network/>", "not <domain>"),
        (_xml(uuid="0B6C1D2E-3F40-4A5B-8C6D-7E8F9A0B1C2D"), "canonical"),
        (_xml(domain_id="-1"), "not decimal"),
        (_xml(name="a b"), "domain name"),
        (_xml(emulator="/usr/bin/qemu-system-x86_64"), "not one in"),
        (_xml(emulator=f"{SHIM}/../../../bin/qemu-system-x86_64"), "not one in"),
        (_xml(emulator=f"{SHIM}/sh"), "not one in"),
    ],
)
def test_prepare_refusals_run_no_command(
    tmp_path: Path, xml: bytes, reason: str, capsys: pytest.CaptureFixture[str]
) -> None:
    run = FakeHelper(tmp_path / "profiles")
    assert _main("prepare", xml, _paths(tmp_path), run) == 1
    assert run.calls == []
    assert reason in capsys.readouterr().err


def test_prepare_refuses_a_profile_kdive_did_not_create(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    (tmp_path / "profiles" / PROFILE).write_text("profile\n")
    run = FakeHelper(tmp_path / "profiles")
    assert _main("prepare", _xml(), paths, run) == 1
    assert run.calls == []


def test_prepare_refuses_while_a_process_runs_under_the_profile(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    _confine(tmp_path, "4242")
    run = FakeHelper(tmp_path / "profiles")
    assert _main("prepare", _xml(), paths, run) == 1
    assert run.calls == []


def test_prepare_failure_unloads_and_keeps_the_marker_with_its_file(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    run = FakeHelper(tmp_path / "profiles", fail_on="-F")
    assert _main("prepare", _xml(), paths, run) == 1
    assert run.modes() == ["-c", "-r", "-D"]
    assert (tmp_path / "markers" / UUID).exists()


def test_prepare_failure_before_a_profile_file_removes_the_marker(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    run = FakeHelper(tmp_path / "profiles", fail_on="-c")
    assert _main("prepare", _xml(), paths, run) == 1
    assert run.modes() == ["-c", "-D"]
    assert not (tmp_path / "markers" / UUID).exists()


def test_release_unloads_a_kdive_profile(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    (tmp_path / "markers" / UUID).write_text("")
    run = FakeHelper(tmp_path / "profiles")
    assert _main("release", _xml(emulator="/usr/bin/qemu-system-x86_64"), paths, run) == 0
    assert run.calls == [[VAH, "-D", "-u", PROFILE]]


def test_release_without_a_marker_does_nothing(tmp_path: Path) -> None:
    run = FakeHelper(tmp_path / "profiles")
    assert _main("release", _xml(), _paths(tmp_path), run) == 0
    assert run.calls == []


def test_release_refuses_while_a_process_runs_under_the_profile(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    (tmp_path / "markers" / UUID).write_text("")
    _confine(tmp_path, "9")
    run = FakeHelper(tmp_path / "profiles")
    assert _main("release", _xml(), paths, run) == 1
    assert run.calls == []


@pytest.mark.parametrize("environ", [{}, {"SUDO_UID": "x"}, {"SUDO_UID": "4294967294"}])
def test_prepare_requires_the_sudo_caller(tmp_path: Path, environ: dict[str, str]) -> None:
    run = FakeHelper(tmp_path / "profiles")
    result = ga.main(["prepare"], io.BytesIO(_xml()), environ, run=run, paths=_paths(tmp_path))
    assert result == 1
    assert run.calls == []


@pytest.mark.parametrize("argv", [[], ["load"], ["prepare", "extra"]])
def test_usage_errors_exit_2(argv: list[str]) -> None:
    assert ga.main(argv, io.BytesIO(b""), {}) == 2
```

Step 2. Run `uv run python -m pytest tests/deploy/test_kdive_guest_apparmor.py -q`. Expect:
collection error, `FileNotFoundError` for `kdive_guest_apparmor.py`.

Step 3. Write `deploy/ansible/roles/local_worker_host/files/kdive_guest_apparmor.py`:

```python
#!/usr/bin/python3 -I
"""Load or unload a KDIVE session guest's per-domain AppArmor profile (ADR-0879).

The libvirt qemu hook runs this as root through sudo, with the domain XML on stdin:
``prepare`` before QEMU starts, ``release`` after it stops. A refusal exits 1 with one line on
stderr, and libvirt then stops the domain start. It drives virt-aa-helper as libvirt's own
AppArmor driver does: -c or -r, then -F per path, and -D, which keeps the profile file.
Standard library only: it runs on the host's /usr/bin/python3, outside any KDIVE venv.
"""

from __future__ import annotations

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
        raise Refused(f"{domain.profile} exists and KDIVE did not create it")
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
    import os

    sys.exit(main(sys.argv[1:], sys.stdin.buffer, os.environ))
```

Move `import os` to the module imports if `just lint` reports it (ruff `PLC0415` is not in the
lint set `E,F,I,UP,B,SIM`, so the local import is allowed; prefer the top-level import anyway).

Step 4. Run `uv run python -m pytest tests/deploy/test_kdive_guest_apparmor.py -q`. Expect all
pass. Run `just lint` and `just type`. Expect both clean. Break `prepare` (always use `-c`) and
confirm `test_a_second_start_after_release_reloads_the_kept_profile` fails, then restore.

Step 5. Commit `feat(deploy): add the per-domain AppArmor profile helper`.

## Task 2: confinement shim and hook

Verification:
- Shim argument handling and fail-closed exit. Mode: focused-test.
  `tests/deploy/test_qemu_confine_shim.py::test_shim_*`. Red: before the shim exists, staging
  raises `FileNotFoundError`. Green: `uv run python -m pytest tests/deploy/test_qemu_confine_shim.py -q`.
- Hook operation routing, UID guard and the single exec. Mode: focused-test, same file,
  `test_hook_*`, same red and green.

Interfaces: the shim is installed at `/usr/bin/kdive-qemu-confine`; the hook is installed at
`/etc/libvirt/hooks/qemu.d/50-kdive-guest-apparmor` with `@OPERATOR_UID@` replaced; both
consume Task 1's helper path `/usr/lib/kdive/kdive-guest-apparmor`.

Step 1. Write `tests/deploy/test_qemu_confine_shim.py`:

```python
"""Tests for the confinement shim and the libvirt hook (ADR-0879)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ASSETS = (
    Path(__file__).resolve().parents[2]
    / "deploy"
    / "ansible"
    / "roles"
    / "local_worker_host"
    / "files"
)
UUID = "0b6c1d2e-3f40-4a5b-8c6d-7e8f9a0b1c2d"


def _stage_shim(tmp_path: Path, name: str = "qemu-system-x86_64") -> tuple[Path, Path, Path]:
    real = tmp_path / "real"
    real.mkdir()
    emulator = real / name
    emulator.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$(dirname "$0")/argv"\n')
    emulator.chmod(0o755)
    attr = tmp_path / "attr"
    (attr / "apparmor").mkdir(parents=True)
    text = (ASSETS / "kdive-qemu-confine").read_text()
    text = text.replace("real_dir=/usr/bin", f"real_dir={real}")
    text = text.replace("attr_dir=/proc/self/attr", f"attr_dir={attr}")
    shim = tmp_path / "kdive-qemu-confine"
    shim.write_text(text)
    shim.chmod(0o755)
    links = tmp_path / "links"
    links.mkdir()
    (links / name).symlink_to(shim)
    return links / name, real / "argv", attr / "apparmor" / "exec"


def _run(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(path), *args], capture_output=True, text=True, check=False)


@pytest.mark.parametrize("name", ["qemu-system-x86_64", "qemu-system-ppc64le"])
def test_shim_requests_the_domain_profile_then_runs_the_named_emulator(
    tmp_path: Path, name: str
) -> None:
    link, argv, exec_attr = _stage_shim(tmp_path, name)
    result = _run(link, "-name", "guest=kdive-a", "-uuid", UUID)
    assert result.returncode == 0, result.stderr
    assert exec_attr.read_text() == f"exec libvirt-{UUID}"
    assert argv.read_text().splitlines() == ["-name", "guest=kdive-a", "-uuid", UUID]


def test_shim_passes_capability_probes_through_unchanged(tmp_path: Path) -> None:
    link, argv, exec_attr = _stage_shim(tmp_path)
    assert _run(link, "-machine", "none").returncode == 0
    assert not exec_attr.exists()
    assert argv.read_text().splitlines() == ["-machine", "none"]


@pytest.mark.parametrize(
    "args",
    [
        ("-uuid", UUID, "-uuid", UUID),
        ("-uuid", UUID.upper()),
        ("-uuid", "x"),
        ("-uuid", f"../{UUID}"),
        ("-uuid", f"{UUID}0"),
        ("-uuid",),
    ],
)
def test_shim_refuses_ambiguous_or_malformed_uuids(tmp_path: Path, args: tuple[str, ...]) -> None:
    link, argv, _ = _stage_shim(tmp_path)
    result = _run(link, *args)
    assert result.returncode == 1
    assert "kdive-qemu-confine:" in result.stderr
    assert not argv.exists()


def test_shim_fails_closed_when_the_profile_request_fails(tmp_path: Path) -> None:
    link, argv, exec_attr = _stage_shim(tmp_path)
    exec_attr.mkdir()  # a write to a directory fails for every user, root included
    result = _run(link, "-uuid", UUID)
    assert result.returncode == 1
    assert f"profile libvirt-{UUID} is not loaded" in result.stderr
    assert not argv.exists()


def test_shim_refuses_an_unexpected_invocation_name(tmp_path: Path) -> None:
    _stage_shim(tmp_path)
    assert _run(tmp_path / "kdive-qemu-confine", "-uuid", UUID).returncode == 1


def _stage_hook(tmp_path: Path, uid: int) -> tuple[Path, Path]:
    record = tmp_path / "sudo-calls"
    sudo = tmp_path / "sudo"
    sudo.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {record}\ncat >> {record}\n')
    sudo.chmod(0o755)
    text = (ASSETS / "kdive_guest_apparmor_hook.py").read_text()
    text = text.replace("@OPERATOR_UID@", str(uid)).replace('"/usr/bin/sudo"', f'"{sudo}"')
    hook = tmp_path / "hook.py"
    hook.write_text(text)
    return hook, record


def _hook(hook: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(hook), "dom", *args, "-"],
        input="<domain/>",
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("op", "sub", "expected"), [("prepare", "begin", "prepare"), ("release", "end", "release")]
)
def test_hook_runs_the_helper_for_the_operator(
    tmp_path: Path, op: str, sub: str, expected: str
) -> None:
    hook, record = _stage_hook(tmp_path, os.getuid())
    result = _hook(hook, op, sub)
    assert result.returncode == 0, result.stderr
    assert record.read_text().splitlines() == [
        "-n",
        "/usr/lib/kdive/kdive-guest-apparmor",
        expected,
        "<domain/>",
    ]


@pytest.mark.parametrize(("op", "sub"), [("start", "begin"), ("stopped", "end")])
def test_hook_ignores_other_operations(tmp_path: Path, op: str, sub: str) -> None:
    hook, record = _stage_hook(tmp_path, os.getuid())
    assert _hook(hook, op, sub).returncode == 0
    assert not record.exists()


def test_hook_ignores_other_daemon_users(tmp_path: Path) -> None:
    hook, record = _stage_hook(tmp_path, os.getuid() + 1)
    assert _hook(hook, "prepare", "begin").returncode == 0
    assert not record.exists()
```

Step 2. Run `uv run python -m pytest tests/deploy/test_qemu_confine_shim.py -q`. Expect
failures with `FileNotFoundError` for `deploy/ansible/roles/local_worker_host/files/kdive-qemu-confine`.

Step 3. Write `deploy/ansible/roles/local_worker_host/files/kdive-qemu-confine` (mode 0755 in git):

```sh
#!/bin/sh
# Run a KDIVE session guest's QEMU under its per-domain AppArmor profile (ADR-0879).
# libvirt execs this through /usr/lib/kdive/qemu-confine/qemu-system-<name>; the profile
# helper loaded libvirt-<uuid> in the prepare hook. Without -uuid (capability probes) the
# real emulator runs unchanged.
set -u
real_dir=/usr/bin
attr_dir=/proc/self/attr
name=${0##*/}
case $name in
qemu-system-*) ;;
*)
  echo "kdive-qemu-confine: invoked as $name, expected qemu-system-<name>" >&2
  exit 1
  ;;
esac
count=0
uuid=
expect_uuid=false
for arg in "$@"; do
  if [ "$expect_uuid" = true ]; then
    uuid=$arg
    count=$((count + 1))
    expect_uuid=false
  elif [ "$arg" = -uuid ]; then
    expect_uuid=true
  fi
done
if [ "$expect_uuid" = true ]; then
  echo "kdive-qemu-confine: -uuid has no value" >&2
  exit 1
fi
if [ "$count" -eq 0 ]; then
  exec "$real_dir/$name" "$@"
fi
if [ "$count" -ne 1 ]; then
  echo "kdive-qemu-confine: expected one -uuid, got $count" >&2
  exit 1
fi
hex='[0-9a-f]'
# shellcheck disable=SC2254 # the unquoted expansion is the glob that validates the UUID
case $uuid in
$hex$hex$hex$hex$hex$hex$hex$hex-$hex$hex$hex$hex-$hex$hex$hex$hex-$hex$hex$hex$hex-$hex$hex$hex$hex$hex$hex$hex$hex$hex$hex$hex$hex) ;;
*)
  echo "kdive-qemu-confine: -uuid $uuid is not a canonical lowercase UUID" >&2
  exit 1
  ;;
esac
attr=$attr_dir/apparmor/exec
[ -e "$attr_dir/apparmor" ] || attr=$attr_dir/exec
if ! { printf 'exec libvirt-%s' "$uuid" >"$attr"; } 2>/dev/null; then
  echo "kdive-qemu-confine: profile libvirt-$uuid is not loaded" >&2
  exit 1
fi
exec "$real_dir/$name" "$@"
```

Step 4. Write `deploy/ansible/roles/local_worker_host/files/kdive_guest_apparmor_hook.py` (mode 0755 in git):

```python
#!/usr/bin/python3
"""libvirt qemu hook: load and unload KDIVE session guests' AppArmor profiles (ADR-0879).

Every libvirt daemon on the host runs this script, inside its AppArmor profile; it acts only
for the KDIVE operator's daemons and execs nothing except sudo. The role substitutes the
operator's UID when it installs this file.
"""

from __future__ import annotations

import os
import sys

OPERATOR_UID = "@OPERATOR_UID@"
HELPER = "/usr/lib/kdive/kdive-guest-apparmor"
SUDO = "/usr/bin/sudo"
_OPERATIONS = {("prepare", "begin"): "prepare", ("release", "end"): "release"}


def main(argv: list[str]) -> int:
    operation = _OPERATIONS.get((argv[2], argv[3])) if len(argv) > 3 else None
    if operation is None or str(os.getuid()) != OPERATOR_UID:
        sys.stdin.buffer.read()
        return 0
    os.execv(SUDO, [SUDO, "-n", HELPER, operation])


if __name__ == "__main__":
    sys.exit(main(sys.argv))
```

Step 5. `chmod 0755` the shim and the hook, then run
`uv run python -m pytest tests/deploy/test_qemu_confine_shim.py -q`. Expect all pass. Run
`shellcheck deploy/ansible/roles/local_worker_host/files/kdive-qemu-confine` and
`shfmt -i 2 -d deploy/ansible/roles/local_worker_host/files/kdive-qemu-confine`. Expect no output. Run `just lint` and
`just type`. Expect both clean.

Step 6. Commit `feat(deploy): add the QEMU confinement shim and libvirt hook`.

## Task 3: shared role installation, removal and running-daemon check

`local_worker_host` owns the parts, because both host plays run it: `local-libvirt-host.yml`
(`just prepare-local-libvirt-host`, the host-install cell's path) through the role's `main.yml`,
and `runner.yml` through `live_vm_host`'s `import_role` of the same task file, as it already
imports `worker_groups.yml` and `worker_install_dirs.yml`. The systemd unit and its running-daemon check stay in
`live_vm_host`, the only role with that unit.

Verification:
- The gate, both imports, the link discovery of files and symlinks, the sudoers validation,
  the daemon-profile rules and the removal branch. Mode: focused-test.
  `tests/deploy/test_live_worker_provisioning.py::test_guest_apparmor_*`. Red: the task file is
  absent. Green: `uv run python -m pytest tests/deploy/test_live_worker_provisioning.py -q -k guest_apparmor`.
- The unit sets the shim `PATH` only when the gate is true. Mode: focused-test,
  `test_session_libvirtd_unit_puts_the_shim_first_when_gated`, renders the unit content with
  Jinja for both gate values. Red: no `PATH` line. Green: `... -q -k shim_first`.
- verify.yml refuses a running daemon without that `PATH`. Mode: focused-test,
  `test_verify_requires_the_shim_on_the_running_daemon_path`, evaluates the assert expression
  with plain Jinja against current and stale environments. Red: task absent. Green:
  `... -q -k running_daemon_path`.

Interfaces: consumes the role files of Tasks 1–2
(`deploy/ansible/roles/local_worker_host/files/{kdive-qemu-confine,kdive_guest_apparmor.py,kdive_guest_apparmor_hook.py}`);
sets fact `local_worker_host_guest_apparmor` (bool); default
`local_worker_host_guest_apparmor_shim_dir: /usr/lib/kdive/qemu-confine`; reads
`local_worker_host_operator_user`, which `local-libvirt-host.yml` already sets and which
`live_vm_host` maps from `live_vm_host_operator_user`.

Step 0. Tasks 1–2 first committed their files under `deploy/apparmor/`. Move them to the
role, keeping their modes, and point the two test path constants at the new place:

```bash
mkdir -p deploy/ansible/roles/local_worker_host/files
git mv deploy/apparmor/kdive-qemu-confine deploy/apparmor/kdive_guest_apparmor.py \
  deploy/apparmor/kdive_guest_apparmor_hook.py deploy/ansible/roles/local_worker_host/files/
```

In `tests/deploy/test_kdive_guest_apparmor.py` set
`HELPER = Path(__file__).resolve().parents[2] / "deploy/ansible/roles/local_worker_host/files" / "kdive_guest_apparmor.py"`, and in
`tests/deploy/test_qemu_confine_shim.py` set
`ASSETS = Path(__file__).resolve().parents[2] / "deploy/ansible/roles/local_worker_host/files"`. Run both test files; expect all pass.
`deploy/apparmor/` is then empty and gone.

Step 1. Add to `tests/deploy/test_live_worker_provisioning.py`, replacing any earlier
`guest_apparmor` tests in that file (it already imports `re`,
`yaml`, `pytest`, `cast`, `Any`, `Environment`, `StrictUndefined`, and defines `ROLE`,
`LOCAL_WORKER`, `MAIN_TASKS`, `VERIFY_TASKS`, `_text` and `_task(tasks, name)`):

```python
GUEST_APPARMOR_TASKS = LOCAL_WORKER / "tasks" / "guest_apparmor.yml"


def _guest_apparmor_tasks() -> list[dict[str, Any]]:
    return yaml.safe_load(GUEST_APPARMOR_TASKS.read_text(encoding="utf-8"))


def _guest_apparmor_task(name: str) -> dict[str, Any]:
    for block in _guest_apparmor_tasks():
        for task in block.get("block", []):
            if task["name"] == name:
                return {**task, "when": block["when"]}
    raise AssertionError(f"no task named {name!r}")


def test_guest_apparmor_gate_is_debian_with_apparmor_enabled() -> None:
    fact = _task(
        _guest_apparmor_tasks(), "Decide whether session guests get per-domain AppArmor profiles"
    )
    expression = cast(dict[str, str], fact["ansible.builtin.set_fact"])[
        "local_worker_host_guest_apparmor"
    ]
    env = Environment(undefined=StrictUndefined)
    for family, status, expected in [
        ("Debian", "enabled", "True"),
        ("Debian", "disabled", "False"),
        ("RedHat", "enabled", "False"),
    ]:
        facts = {"os_family": family, "apparmor": {"status": status}}
        assert env.from_string(expression).render(ansible_facts=facts).strip() == expected
    no_fact = env.from_string(expression).render(ansible_facts={"os_family": "Debian"})
    assert no_fact.strip() == "False"


def test_guest_apparmor_runs_on_both_host_plays() -> None:
    local = yaml.safe_load((LOCAL_WORKER / "tasks" / "main.yml").read_text(encoding="utf-8"))
    local_import = _task(local, "Confine session guests with per-domain AppArmor profiles")
    assert local_import["ansible.builtin.import_tasks"] == "guest_apparmor.yml"
    runner = yaml.safe_load(MAIN_TASKS.read_text(encoding="utf-8"))
    runner_import = _task(runner, "Import reusable session guest AppArmor confinement")
    assert runner_import["ansible.builtin.import_role"] == {
        "name": "local_worker_host",
        "tasks_from": "guest_apparmor.yml",
    }
    assert runner_import["vars"] == {
        "local_worker_host_operator_user": "{{ live_vm_host_operator_user }}"
    }
    names = [t["name"] for t in runner]
    assert names.index("Import reusable session guest AppArmor confinement") < names.index(
        "Install the boot-persistent session libvirtd system unit"
    )


def test_guest_apparmor_role_files_exist() -> None:
    for task_name in ("Install the QEMU confinement shim", "Install the AppArmor profile helper"):
        source = _guest_apparmor_task(task_name)["ansible.builtin.copy"]["src"]
        assert (LOCAL_WORKER / "files" / source).is_file()
    hook = _guest_apparmor_task("Install the KDIVE libvirt qemu hook")
    assert "'kdive_guest_apparmor_hook.py'" in hook["ansible.builtin.copy"]["content"]
    assert (LOCAL_WORKER / "files" / "kdive_guest_apparmor_hook.py").is_file()


def test_guest_apparmor_links_every_emulator_name() -> None:
    find = _guest_apparmor_task("Find the host's QEMU system emulator names")
    assert find["when"] == "local_worker_host_guest_apparmor"
    assert cast(dict[str, str], find["ansible.builtin.find"])["file_type"] == "any"


def test_guest_apparmor_sudoers_and_daemon_rules() -> None:
    sudoers = _guest_apparmor_task(
        "Allow the operator to run exactly the profile helper operations"
    )
    copy = cast(dict[str, str], sudoers["ansible.builtin.copy"])
    assert copy["validate"] == "visudo -cf %s"
    assert copy["mode"] == "0440"
    assert copy["content"].count("NOPASSWD:") == 1
    assert (
        "/usr/lib/kdive/kdive-guest-apparmor prepare, /usr/lib/kdive/kdive-guest-apparmor release"
        in copy["content"]
    )
    rule = _guest_apparmor_task(
        "Let the libvirtd profile exec sudo for the hook and the confinement shim"
    )
    block = cast(dict[str, str], rule["ansible.builtin.blockinfile"])
    assert block["path"] == "/etc/apparmor.d/local/usr.sbin.libvirtd"
    assert block["block"].splitlines() == [
        "{{ local_worker_host_sudo_binary.stdout }} PUx,",
        "/usr/bin/kdive-qemu-confine PUx,",
    ]


def test_guest_apparmor_removal_branch_covers_every_installed_path() -> None:
    removal = _guest_apparmor_task("Remove the session guest AppArmor files")
    assert removal["when"] == "not local_worker_host_guest_apparmor"
    assert set(removal["loop"]) == {
        "/etc/libvirt/hooks/qemu.d/50-kdive-guest-apparmor",
        "/etc/sudoers.d/kdive-guest-apparmor",
        "{{ local_worker_host_guest_apparmor_shim_dir }}",
        "/usr/bin/kdive-qemu-confine",
        "/usr/lib/kdive/kdive-guest-apparmor",
    }
    rule = _guest_apparmor_task("Remove the hook's sudo and shim rules from the libvirtd profile")
    assert rule["ansible.builtin.blockinfile"]["state"] == "absent"


def test_guest_apparmor_hook_gets_the_operator_uid() -> None:
    hook = _guest_apparmor_task("Install the KDIVE libvirt qemu hook")
    copy = cast(dict[str, str], hook["ansible.builtin.copy"])

    def role_file(_kind: str, name: str) -> str:
        return (LOCAL_WORKER / "files" / name).read_text(encoding="utf-8")

    rendered = (
        Environment(undefined=StrictUndefined)
        .from_string(copy["content"])
        .render(
            lookup=role_file,
            local_worker_host_operator_user="op",
            ansible_facts={
                "getent_passwd": {"op": ["x", "1234", "1234", "", "/home/op", "/bin/sh"]}
            },
        )
    )
    assert 'OPERATOR_UID = "1234"' in rendered
    assert "@OPERATOR_UID@" not in rendered
    assert (copy["dest"], copy["mode"]) == (
        "/etc/libvirt/hooks/qemu.d/50-kdive-guest-apparmor",
        "0755",
    )


def _session_unit_content(gated: bool) -> str:
    tasks = yaml.safe_load(_text(MAIN_TASKS))
    install = _task(tasks, "Install the boot-persistent session libvirtd system unit")
    content = cast(dict[str, str], install["ansible.builtin.copy"])["content"]
    env = Environment(undefined=StrictUndefined, trim_blocks=True)
    return env.from_string(content).render(
        live_vm_host_operator_user="op",
        live_vm_host_worker_libvirt_group="kdive-live-libvirt",
        local_worker_host_guest_apparmor=gated,
        local_worker_host_guest_apparmor_shim_dir="/usr/lib/kdive/qemu-confine",
    )


def test_session_libvirtd_unit_puts_the_shim_first_when_gated() -> None:
    assert (
        "Environment=PATH=/usr/lib/kdive/qemu-confine:/usr/local/sbin:/usr/local/bin:"
        "/usr/sbin:/usr/bin:/sbin:/bin\n"
    ) in _session_unit_content(True)
    assert "Environment=PATH=" not in _session_unit_content(False)


@pytest.mark.parametrize(
    ("environ", "passes"),
    [
        ("XDG_RUNTIME_DIR=/run\0PATH=/usr/lib/kdive/qemu-confine:/usr/bin\0", True),
        ("PATH=/usr/lib/kdive/qemu-confine:/usr/bin\0", True),
        ("PATH=/usr/local/sbin:/usr/bin\0", False),
        ("LD_LIBRARY_PATH=/usr/lib/kdive/qemu-confine:\0", False),
    ],
)
def test_verify_requires_the_shim_on_the_running_daemon_path(environ: str, passes: bool) -> None:
    tasks = yaml.safe_load(_text(VERIFY_TASKS))
    check = _task(tasks, "Require the confinement shim first on the session libvirtd PATH")
    assert check["when"] == "local_worker_host_guest_apparmor"
    that = cast(dict[str, list[str]], check["ansible.builtin.assert"])["that"]
    env = Environment(undefined=StrictUndefined)
    env.filters["b64decode"] = lambda value: value
    rendered = env.from_string("{{ " + that[0] + " }}").render(
        live_vm_host_system_libvirt_environ={"content": environ},
        local_worker_host_guest_apparmor_shim_dir="/usr/lib/kdive/qemu-confine",
    )
    assert rendered == str(passes)
```

Step 2. Run `uv run python -m pytest tests/deploy/test_live_worker_provisioning.py -q -k "guest_apparmor or shim_first or running_daemon_path"`.
Expect failures: `FileNotFoundError` for `guest_apparmor.yml` and `StopIteration` for the
missing tasks.

Step 3. Add to `deploy/ansible/roles/local_worker_host/defaults/main.yml`:

```yaml
# Per-domain AppArmor confinement of session guests on AppArmor hosts (ADR-0879).
local_worker_host_guest_apparmor_shim_dir: /usr/lib/kdive/qemu-confine
```

Step 4. Create `deploy/ansible/roles/local_worker_host/tasks/guest_apparmor.yml`:

```yaml
---
# Per-domain AppArmor profiles for the session daemon's guests (ADR-0879). Both host plays run
# this before a session daemon starts: libvirt reads hook scripts only at daemon start.
- name: Decide whether session guests get per-domain AppArmor profiles
  ansible.builtin.set_fact:
    local_worker_host_guest_apparmor: >-
      {{ ansible_facts.os_family == 'Debian'
         and (ansible_facts.apparmor | default({})).status | default('') == 'enabled' }}

- name: Install session guest AppArmor confinement
  when: local_worker_host_guest_apparmor
  block:
    - name: Look up the operator account for the hook
      ansible.builtin.getent:
        database: passwd
        key: "{{ local_worker_host_operator_user }}"

    - name: Inspect libvirt's AppArmor profile tools
      ansible.builtin.stat:
        path: "{{ item }}"
      loop:
        - /usr/lib/libvirt/virt-aa-helper
        - /etc/apparmor.d/libvirt/TEMPLATE.qemu
        - /etc/apparmor.d/usr.sbin.libvirtd
      register: local_worker_host_guest_apparmor_tools

    - name: Require libvirt's AppArmor profile tools
      ansible.builtin.assert:
        that: local_worker_host_guest_apparmor_tools.results | rejectattr('stat.exists') | list | length == 0
        fail_msg: >-
          /usr/lib/libvirt/virt-aa-helper, /etc/apparmor.d/libvirt/TEMPLATE.qemu or
          /etc/apparmor.d/usr.sbin.libvirtd is missing. Install the distro libvirt daemon
          package that ships them and rerun.
        quiet: true

    - name: Find the host's QEMU system emulator names
      ansible.builtin.find:
        paths: /usr/bin
        patterns: "qemu-system-*"
        file_type: any
      register: local_worker_host_qemu_emulators

    - name: Require a QEMU system emulator
      ansible.builtin.assert:
        that: local_worker_host_qemu_emulators.files | length > 0
        fail_msg: No /usr/bin/qemu-system-* emulator exists; install the distro QEMU package and rerun.
        quiet: true

    - name: Install the QEMU confinement shim
      ansible.builtin.copy:
        src: kdive-qemu-confine
        dest: /usr/bin/kdive-qemu-confine
        owner: root
        group: root
        mode: "0755"

    - name: Create the confined emulator directory
      ansible.builtin.file:
        path: "{{ local_worker_host_guest_apparmor_shim_dir }}"
        state: directory
        owner: root
        group: root
        mode: "0755"

    - name: Link each emulator name to the confinement shim
      ansible.builtin.file:
        src: /usr/bin/kdive-qemu-confine
        dest: "{{ local_worker_host_guest_apparmor_shim_dir }}/{{ item.path | basename }}"
        state: link
        force: true
        owner: root
        group: root
      loop: "{{ local_worker_host_qemu_emulators.files }}"
      loop_control:
        label: "{{ item.path | basename }}"

    - name: Find confined emulator links
      ansible.builtin.find:
        paths: "{{ local_worker_host_guest_apparmor_shim_dir }}"
        file_type: link
      register: local_worker_host_qemu_confine_links

    - name: Remove links for emulator names the host no longer has
      ansible.builtin.file:
        path: "{{ item.path }}"
        state: absent
      loop: >-
        {{ local_worker_host_qemu_confine_links.files
           | rejectattr('path', 'in', local_worker_host_qemu_emulators.files
                        | map(attribute='path') | map('basename')
                        | map('regex_replace', '^', local_worker_host_guest_apparmor_shim_dir ~ '/')
                        | list)
           | list }}
      loop_control:
        label: "{{ item.path | basename }}"

    - name: Create the KDIVE library directory
      ansible.builtin.file:
        path: /usr/lib/kdive
        state: directory
        owner: root
        group: root
        mode: "0755"

    - name: Install the AppArmor profile helper
      ansible.builtin.copy:
        src: kdive_guest_apparmor.py
        dest: /usr/lib/kdive/kdive-guest-apparmor
        owner: root
        group: root
        mode: "0755"

    - name: Create the profile ownership marker directory
      ansible.builtin.file:
        path: /var/lib/kdive/guest-apparmor
        state: directory
        owner: root
        group: root
        mode: "0700"

    - name: Allow the operator to run exactly the profile helper operations
      ansible.builtin.copy:
        dest: /etc/sudoers.d/kdive-guest-apparmor
        content: |
          # ADR-0879: the KDIVE session libvirtd hook loads and unloads per-domain guest profiles.
          {{ local_worker_host_operator_user }} ALL=(root) NOPASSWD: /usr/lib/kdive/kdive-guest-apparmor prepare, /usr/lib/kdive/kdive-guest-apparmor release
        owner: root
        group: root
        mode: "0440"
        validate: visudo -cf %s

    # The hook runs inside the libvirtd profile, which execs only listed paths. Ubuntu's
    # default sudo can resolve outside /usr/bin (sudo-rs), and AppArmor matches the resolved path.
    # The shim runs unconfined and requests libvirt-<uuid> itself, so the daemon profile needs no
    # change_profile rule; its explicit rule does not depend on the profile's /usr/bin/* glob.
    - name: Resolve the sudo binary the hook execs
      ansible.builtin.command:
        argv: [readlink, -f, /usr/bin/sudo]
      register: local_worker_host_sudo_binary
      changed_when: false

    - name: Let the libvirtd profile exec sudo for the hook and the confinement shim
      ansible.builtin.blockinfile:
        path: /etc/apparmor.d/local/usr.sbin.libvirtd
        create: true
        owner: root
        group: root
        mode: "0644"
        marker: "# {mark} KDIVE ADR-0879 session guest AppArmor hook"
        block: |
          {{ local_worker_host_sudo_binary.stdout }} PUx,
          /usr/bin/kdive-qemu-confine PUx,
      register: local_worker_host_libvirtd_local_rule

    # Not a handler: the rules must be loaded before this play starts a session daemon, which
    # happens before any handler flush. It runs on every converge, so a reload that failed after
    # the block changed is retried by the next run instead of skipped as unchanged.
    - name: Reload the libvirtd profile with the hook's rules
      ansible.builtin.command:
        argv: [apparmor_parser, -r, /etc/apparmor.d/usr.sbin.libvirtd]
      changed_when: local_worker_host_libvirtd_local_rule.changed

    - name: Create the libvirt qemu hook directory
      ansible.builtin.file:
        path: /etc/libvirt/hooks/qemu.d
        state: directory
        owner: root
        group: root
        mode: "0755"

    - name: Install the KDIVE libvirt qemu hook
      ansible.builtin.copy:
        dest: /etc/libvirt/hooks/qemu.d/50-kdive-guest-apparmor
        content: >-
          {{ lookup('ansible.builtin.file', 'kdive_guest_apparmor_hook.py')
             | replace('@OPERATOR_UID@', ansible_facts.getent_passwd[local_worker_host_operator_user][1]) }}
        owner: root
        group: root
        mode: "0755"

- name: Remove session guest AppArmor confinement
  when: not local_worker_host_guest_apparmor
  block:
    - name: Remove the session guest AppArmor files
      ansible.builtin.file:
        path: "{{ item }}"
        state: absent
      loop:
        - /etc/libvirt/hooks/qemu.d/50-kdive-guest-apparmor
        - /etc/sudoers.d/kdive-guest-apparmor
        - "{{ local_worker_host_guest_apparmor_shim_dir }}"
        - /usr/bin/kdive-qemu-confine
        - /usr/lib/kdive/kdive-guest-apparmor
        - /var/lib/kdive/guest-apparmor

    - name: Inspect the libvirtd local AppArmor rules
      ansible.builtin.stat:
        path: /etc/apparmor.d/local/usr.sbin.libvirtd
      register: local_worker_host_libvirtd_local_rules

    - name: Remove the hook's sudo and shim rules from the libvirtd profile
      ansible.builtin.blockinfile:
        path: /etc/apparmor.d/local/usr.sbin.libvirtd
        marker: "# {mark} KDIVE ADR-0879 session guest AppArmor hook"
        state: absent
      when: local_worker_host_libvirtd_local_rules.stat.exists
```

`lookup('ansible.builtin.file')` drops the file's final newline; the installed hook is still
valid Python.

Step 5. In `deploy/ansible/roles/local_worker_host/tasks/main.yml`, after the import of
`selinux_image_labels.yml`, add:

```yaml
- name: Confine session guests with per-domain AppArmor profiles
  ansible.builtin.import_tasks: guest_apparmor.yml
```

Step 6. In `deploy/ansible/roles/live_vm_host/tasks/main.yml`, immediately before
`- name: Install the session libvirt runtime tmpfiles policy`, insert:

```yaml
- name: Import reusable session guest AppArmor confinement
  ansible.builtin.import_role:
    name: local_worker_host
    tasks_from: guest_apparmor.yml
  vars:
    local_worker_host_operator_user: "{{ live_vm_host_operator_user }}"
```

In the unit content, after `Environment=XDG_RUNTIME_DIR=/run/kdive/live-libvirt`, insert:

```text
      {% if local_worker_host_guest_apparmor %}
      Environment=PATH={{ local_worker_host_guest_apparmor_shim_dir }}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
      {% endif %}
```

Replace the comment block that starts `# Ubuntu session guests have no per-domain AppArmor
confinement (ADR-0741)` with:

```yaml
# On AppArmor hosts each session guest runs under its own libvirt-<uuid> profile
# (local_worker_host guest_apparmor.yml, ADR-0879). On SELinux hosts, local_worker_host applies
# svirt_image_t to the image directories for session mode (ADR-0640), not this runner role.
```

Step 7. In `deploy/ansible/roles/live_vm_host/tasks/verify.yml`, after the task `Require an
unlimited selected session libvirtd memlock limit`, insert:

```yaml
- name: Read the selected session libvirtd environment
  ansible.builtin.slurp:
    src: "/proc/{{ live_vm_host_system_libvirt_main_pid.stdout }}/environ"
  register: live_vm_host_system_libvirt_environ
  when: local_worker_host_guest_apparmor

# A daemon started before the unit carried this PATH also predates the hook. Restarting ends
# every guest it runs, so the converge never does it.
- name: Require the confinement shim first on the session libvirtd PATH
  ansible.builtin.assert:
    that:
      - >-
        ('\0PATH=' ~ local_worker_host_guest_apparmor_shim_dir ~ ':')
        in ('\0' ~ (live_vm_host_system_libvirt_environ.content | b64decode))
    fail_msg: >-
      kdive-libvirtd-live.service must start with {{ local_worker_host_guest_apparmor_shim_dir }}
      first on its PATH, or its guests cannot start under their per-domain AppArmor profiles
      (ADR-0879). Drain Systems on the selected endpoint, then run
      systemctl restart kdive-libvirtd-live.service, which stops every guest the daemon runs,
      and rerun provisioning.
    quiet: true
  when: local_worker_host_guest_apparmor
```

Replace the verify.yml comment that ends `session guests lack per-domain AppArmor confinement
(ADR-0741). Group/runtime checks below do not prove guest confinement.` with
`# Part 2: the delta check-local-libvirt.sh does not cover. On the Ubuntu target there is no
static disk label to assert; guest confinement comes from per-domain AppArmor profiles
(ADR-0879). Group/runtime checks below do not prove it.`

Step 8. The runner play gains the imported tasks, so the ordered baseline in
`deploy/ansible/tests/fixtures/runner-tasks-2391.txt` and the count `397` in
`deploy/ansible/tests/run-local-worker-host.py` change. Regenerate the fixture from
`ansible-playbook deploy/ansible/playbooks/runner.yml --list-tasks` in the same format the
script compares (task name, tab, tags; the Python probe line removed), insert the new
`local_worker_host : …` lines at the import point only, and set the count to the new length.
Run `uv run --with 'ansible-core==2.21.1' python3 deploy/ansible/tests/run-local-worker-host.py`;
expect `ok runner: <n> ordered task names and tags match the updated baseline`.

Step 9. Run `uv run python -m pytest tests/deploy/test_live_worker_provisioning.py -q` and the
local-worker role tests (`uv run python -m pytest tests/deploy -q -k "local_worker or local_libvirt_host"`).
Expect all pass. Run `just lint-ansible`. Expect clean.

Step 10. Commit `feat(deploy): install per-domain AppArmor confinement for session guests`.

## Task 4: direct-start paths

Verification:
- `ensure_session_libvirtd` puts the shim first on `PATH` for libvirtd when the directory
  exists, and not otherwise. Mode: focused-test.
  `tests/scripts/test_live_stack_scripts.py::test_ensure_session_libvirtd_puts_the_confinement_shim_first`.
  Red: the recorded `PATH` lacks the directory. Green: `uv run python -m pytest
  tests/scripts/test_live_stack_scripts.py -q -k ensure_session_libvirtd`.
- The standalone installer passes the same `PATH` for libvirtd. Mode: focused-test.
  `tests/deploy/test_live_worker_provisioning.py::test_installer_starts_debian_libvirtd_with_the_confinement_path`.
  Red: the start command has no `PATH=`. Green: `uv run python -m pytest
  tests/deploy/test_live_worker_provisioning.py -q -k confinement_path`.

Step 1. In `tests/scripts/test_live_stack_scripts.py`: in `_session_daemon_stage`, add a stub
line that appends `env | grep '^PATH='` to the calls file; give `_ensure_session_libvirtd` a
`confine: Path | None = None` keyword that appends `f' "{confine}"'` to `args` when set; in
`test_ensure_session_libvirtd_starts_the_operator_owned_daemon`, compare the recorded lines with
the `PATH=` line filtered out. Then add:

```python
@pytest.mark.parametrize("present", (True, False))
def test_ensure_session_libvirtd_puts_the_confinement_shim_first(
    tmp_path: Path, present: bool
) -> None:
    """ADR-0879: the fallback daemon must find the confinement shim before the real QEMU."""
    confine = tmp_path / "qemu-confine"
    if present:
        confine.mkdir()
    with _session_daemon_stage(tmp_path) as calls:
        result = _ensure_session_libvirtd(tmp_path, confine=confine)
        assert result.returncode == 0, result.stderr
        lines = calls.read_text(encoding="utf-8").splitlines()
        path = next(line for line in lines if line.startswith("PATH="))
        assert path.startswith(f"PATH={confine}:") is present
```

Step 2. Add to `tests/deploy/test_live_worker_provisioning.py`:

```python
def test_installer_starts_debian_libvirtd_with_the_confinement_path() -> None:
    text = _text(INSTALLER)
    start = text[text.index("_start_libvirt_daemon() {") :]
    start = start[: start.index("\n}\n")]
    assert 'env PATH="$daemon_path" XDG_RUNTIME_DIR="$runtime_root"' in start
    assert "$_libvirt_daemon == libvirtd && -d /usr/lib/kdive/qemu-confine" in start
```

Step 3. Run both focused commands. Expect the new tests to fail as stated.

Step 4. In `scripts/live-stack/lib.sh` `ensure_session_libvirtd`, after the `runtime` local,
add `local confine="${4:-/usr/lib/kdive/qemu-confine}"`, name it in the comment's list of
positional overrides, and replace the last line with:

```bash
  # ADR-0879: on an AppArmor host the shim directory exists and must precede the real QEMU, or
  # the profile helper refuses this daemon's guests.
  local daemon_path="$PATH"
  if [[ $daemon == libvirtd && -d $confine ]]; then
    daemon_path="$confine:$PATH"
  fi
  PATH="$daemon_path" XDG_RUNTIME_DIR="$runtime" "$bin" --daemon --config "$conf" --pid-file "$pidfile"
```

Step 5. In `deploy/systemd/install-live-worker-lifecycle.sh` `_start_libvirt_daemon`, before
the `prlimit` launch, add:

```bash
  # ADR-0879: the shim directory must precede the real QEMU on an AppArmor host.
  local daemon_path=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
  if [[ $_libvirt_daemon == libvirtd && -d /usr/lib/kdive/qemu-confine ]]; then
    daemon_path="/usr/lib/kdive/qemu-confine:$daemon_path"
  fi
```

and change `env XDG_RUNTIME_DIR="$runtime_root" \` to
`env PATH="$daemon_path" XDG_RUNTIME_DIR="$runtime_root" \`.

Step 6. Run both focused commands, `shellcheck scripts/live-stack/lib.sh
deploy/systemd/install-live-worker-lifecycle.sh` and `shfmt -i 2 -d` on both. Expect pass and
no output.

Step 7. Commit `feat(live-stack): start the session daemon with the confinement path`.

## Task 5: documentation and record status

Verification:
- Operator docs describe the confined posture. Mode: task-test-not-applicable. Surface:
  `docs/operating/install.md`, `docs/operating/providers/local-libvirt.md`,
  `docs/operating/runbooks/live-testing.md`. Reason: prose read by operators; no executable
  consumer validates its meaning, and the repository's doc guards check links and shape only.

Step 1. In `docs/operating/install.md`, replace the paragraph that starts `On the supported
Ubuntu AppArmor session deployment` with:

```markdown
On Debian-family hosts with AppArmor enabled, each guest of the KDIVE session daemon runs under
its own `libvirt-<uuid>` profile in enforce mode
([ADR-0879](../adr/0879-apparmor-session-guests-get-per-domain-profiles.md)).
`just prepare-local-libvirt-host` (and the runner play) installs these root-owned files on such
a host:

- the profile helper `/usr/lib/kdive/kdive-guest-apparmor`;
- the sudoers rule `/etc/sudoers.d/kdive-guest-apparmor`, which lets the operator account run
  only `kdive-guest-apparmor prepare` and `kdive-guest-apparmor release` as root;
- the QEMU shim `/usr/bin/kdive-qemu-confine` and its links in `/usr/lib/kdive/qemu-confine/`;
- the libvirt hook `/etc/libvirt/hooks/qemu.d/50-kdive-guest-apparmor`;
- a marked block in `/etc/apparmor.d/local/usr.sbin.libvirtd` that lets the `libvirtd` profile
  run `sudo` and the shim.

Workers receive no new access. When the same play runs on a host that is not Debian-family or
has AppArmor disabled, it removes the helper, the sudoers rule, the shim, its links, the hook and
the marked block. It keeps the profiles in `/etc/apparmor.d/libvirt/`, as libvirt does.

A session daemon that was already running before this change has the wrong `PATH` and does not
run the hook, so its guests would start unconfined. Provisioning, the local installer and
`demo-up.sh` each refuse to continue with such a daemon and name the remedy. Drain its Systems and
start it again: on a runner, `systemctl restart kdive-libvirtd-live.service`; on a local host,
stop it as the operator with `kill "$(cat /run/kdive/live-libvirt/libvirt/libvirtd.pid)"` and rerun
`just prepare-local-libvirt-host` to start it with the new `PATH`. Once the endpoint is ready,
run `examples/local-libvirt/demo-up.sh` again. A guest operation
that makes QEMU open a new file outside its profile, such as disk
hotplug, fails with an AppArmor denial (`journalctl -k | grep 'apparmor="DENIED"'`). Guests of
the provider-authority session daemon (`kdive-libvirtd-external-boot-authority.service`) are
not covered and keep the ADR-0741 posture.
```

Step 2. In `docs/operating/providers/local-libvirt.md`, replace the Ubuntu bullet with
`- **Ubuntu 26.04:** installed and booted; session guests now run under per-domain AppArmor
profiles (ADR-0879, #3906). The cell is requalified on x86_64 and ppc64le.` Do not claim a pass
before the lead's runs are recorded.

Step 3. In `docs/operating/runbooks/live-testing.md`, replace the confinement paragraph that
cites ADR-0741 with the per-mode statement: SELinux session guests run as `svirt_t`
(ADR-0640); AppArmor session guests run as `libvirt-<uuid> (enforce)` (ADR-0879); name the
restart remedy for a daemon started before the change.

Step 4. After the lead's `DECISION:` accepts the design, change ADR-0879's Status to
`Accepted (<decision date>)` and add an operator-decision line.

Step 5. Commit `docs: describe per-domain AppArmor guest confinement`.

## Lead-run live verification (not a forge task)

Run by the campaign lead on native hosts; results go on #3906.

1. Premises, before build, on each Debian host: the five premise commands and pass conditions
   in the spec's Validation section.
2. After build, on the ppc64le host: the spec's `domcapabilities` check.
3. Host-install cell, x86_64 and ppc64le, per `docs/development/coverage-qualification.md`:
   `uv run python -m scripts.host_install_proof run --target "$user@$host" --known-hosts
   "$known_hosts" --family debian --candidate <PR head SHA> --bundle "$bundle" --guest-image
   <arch's Debian-cell guest image> --output "$run_dir"`. Pass: `confinement` passed in both
   boots.
4. On a failed start: the spec's journal command and the domain log. Report the denied paths;
   the worker adds only paths that fit the spec's domain-path rule, and anything else returns
   to design.
