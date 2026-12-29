"""Behavioral tests for scripts/check-setup-deps.sh.

The script's value is its per-distro install hints, so these tests drive it with a
synthetic os-release (via KDIVE_OS_RELEASE) and a controlled PATH, then assert the
package names and exit status for each distro family. The script uses only shell
builtins, so an empty PATH makes every external dependency look missing without
needing stubs.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from tests.host_capabilities import requires_bash

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check-setup-deps.sh"
BASH = shutil.which("bash")

# The script stops below Bash 4.4, the developer-host floor (ADR-0673).
pytestmark = requires_bash(4, 4, "the developer-host Bash floor")

# run_privileged only escalates via sudo when EUID != 0; under a root pytest (some CI
# containers) sudo is skipped and the sudo-log assertions have no file to read.
skip_if_root = pytest.mark.skipif(os.geteuid() == 0, reason="sudo path only runs as non-root")


def _with_bash(path: str, tmp_path: Path) -> str:
    """Append a directory holding only the real ``bash`` to ``path``.

    The checker's Bash floor runs the ``bash`` on ``PATH``, so every controlled PATH needs one.
    A directory of its own, not the real bash's parent, keeps ``/usr/bin`` tools out of reach.
    """
    assert BASH is not None, "bash is required to run the checker"
    bash_dir = tmp_path / "bash-only"
    if not bash_dir.exists():
        bash_dir.mkdir()
        os.symlink(BASH, bash_dir / "bash")
    return os.pathsep.join(p for p in (path, str(bash_dir)) if p)


def _run(
    os_release_id: str,
    path: str,
    tmp_path: Path,
    extra_env: dict[str, str] | None = None,
    args: list[str] | None = None,
    os_release_like: str = "",
) -> subprocess.CompletedProcess[str]:
    """Run the checker with a forced distro and a controlled PATH."""
    assert BASH is not None, "bash is required to run the checker"
    os_release = tmp_path / "os-release"
    os_release.write_text(f'ID={os_release_id}\nID_LIKE="{os_release_like}"\n')
    env = {
        "PATH": _with_bash(path, tmp_path),
        "KDIVE_OS_RELEASE": str(os_release),
        "HOME": str(tmp_path),
        # Pin the off-PATH emulator location to an absent path. Its default is the real
        # /usr/libexec/qemu-kvm, which qemu-kvm-core installs on the whole RHEL family — leaving
        # it unset would make these tests read the host and fail on exactly the distros this
        # change exists to support. Tests that want it present override it via extra_env.
        "KDIVE_QEMU_LIBEXEC": str(tmp_path / "absent-qemu-kvm"),
        # Pin the host-kernel probe at an absent directory for the same reason: its default is
        # the real /boot, and a runner shipping 0600 kernels would otherwise add a hint to
        # every case in this module. Tests that want kernels present override it.
        "KDIVE_BOOT_DIR": str(tmp_path / "absent-boot"),
        **(extra_env or {}),
    }
    script = SCRIPT
    if args == ["--setup"]:
        scripts = tmp_path / "scripts"
        scripts.mkdir(exist_ok=True)
        script = scripts / SCRIPT.name
        shutil.copy2(SCRIPT, script)
        shutil.copy2(SCRIPT.parent / "shfmt.sh", scripts / "shfmt.sh")
    return subprocess.run(
        [BASH, str(script), *(args or [])],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _sudo_stub(bindir: Path, log: Path, *, preflight_ok: bool = True) -> None:
    """A sudo stub that logs its argv, strips leading -n/-v, then dispatches.

    Production calls `sudo -n <cmd>` / `sudo -n true` / `sudo -v`; a naive `exec "$@"` would run
    `exec -n …` (invalid option), so the stub must strip the flag first.
    """
    fail = "exit 1\n" if not preflight_ok else ""
    body = (
        "#!/bin/sh\n"
        f'echo "sudo $@" >> "{log}"\n'
        f"{fail}"
        'while [ "$1" = -n ] || [ "$1" = -v ]; do shift; done\n'
        "[ $# -eq 0 ] && exit 0\n"  # `sudo -v` (now empty) = credential preflight OK
        '[ "$1" = true ] && exit 0\n'  # `sudo -n true` preflight OK
        'exec "$@"\n'
    )
    _stub(bindir, "sudo", body)


def _coreutils_dir(tmp_path: Path) -> Path:
    """Expose only ln/chmod/touch (via Python symlinks) for fix-effect tests, appended AFTER the
    stub bindir so stubs still shadow and genuinely-absent deps (pkg-config) stay absent."""
    d = tmp_path / "coreutils"
    d.mkdir()
    for name in ("ln", "chmod", "touch"):
        target = shutil.which(name)
        assert target is not None, f"{name} is required for the fix-effect tests"
        os.symlink(target, d / name)
    return d


def _bin(tmp_path: Path) -> Path:
    """A bindir with uv + pkg-config present so the Required tier is otherwise satisfiable."""
    b = tmp_path / "bin"
    b.mkdir()
    _stub(b, "uv", "#!/bin/sh\nexit 0\n")
    _stub(b, "pkg-config", "#!/bin/sh\nexit 0\n")
    return b


def _sys_site(tmp_path: Path, *, present: bool) -> Path:
    """A fake system dist-packages dir; when present it carries the libguestfs binding files."""
    d = tmp_path / "dist-packages"
    d.mkdir()
    if present:
        (d / "guestfs.py").write_text("")
        (d / "libguestfsmod.cpython-314.so").write_text("")
    return d


def _venv_python_stub(tmp_path: Path, *, site: Path, minor: str, is_venv: bool = True) -> Path:
    """A ${PY} stub dispatching on its -c argument (four answers the script probes for).

    ``import guestfs`` succeeds only once ``site/guestfs.py`` exists (models the venv importing the
    binding after it is symlinked in), so probe_guestfs reads ``unlinked`` before a link and ``ok``
    on the post-link re-probe.
    """
    ident = "exit 0" if is_venv else "exit 1"
    body = (
        "#!/bin/sh\n"
        'case "$*" in\n'
        f'  *"import guestfs"*) [ -e "{site}/guestfs.py" ] && exit 0 || exit 1 ;;\n'
        f"  *base_prefix*) {ident} ;;\n"
        f'  *purelib*) echo "{site}" ;;\n'
        f'  *version_info*) echo "{minor}" ;;\n'
        "  *) exit 0 ;;\n"
        "esac\n"
    )
    p = tmp_path / "venv-python"
    p.write_text(body)
    p.chmod(0o755)
    return p


@pytest.mark.parametrize(
    ("distro_id", "manager", "libvirt_package"),
    [
        ("fedora", "dnf install", "libvirt-devel"),
        ("debian", "apt install", "libvirt-dev"),
        ("arch", "pacman -S", "libvirt"),
        ("opensuse", "zypper install", "libvirt-devel"),
    ],
)
def test_all_missing_emits_required_hint_per_distro(
    distro_id: str, manager: str, libvirt_package: str, tmp_path: Path
) -> None:
    """With nothing on PATH, the required tier names the right package manager."""
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    result = _run(distro_id, str(empty), tmp_path)

    assert result.returncode == 1, result.stderr
    assert "Required dependencies missing" in result.stderr
    assert manager in result.stderr
    assert libvirt_package in result.stderr
    # Tools the distro does not package are routed to manual hints, not the
    # package-manager line.
    assert "uv tool install prek" in result.stderr
    assert f"{manager} prek" not in result.stderr


@pytest.mark.parametrize("distro_id", ["fedora", "rhel"])
def test_redhat_unavailable_tools_use_manual_hints_and_name_crb(
    distro_id: str, tmp_path: Path
) -> None:
    """EL-only package gaps stay out of the collapsed RedHat install line."""
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    result = _run(distro_id, str(empty), tmp_path)

    assert result.returncode == 1, result.stderr
    dnf_lines = [line for line in result.stderr.splitlines() if "dnf install" in line]
    unavailable_packages = ("ShellCheck", "shfmt")
    assert all(package not in line for line in dnf_lines for package in unavailable_packages)
    assert "libvirt-devel" in dnf_lines[0]
    assert "shellcheck: https://github.com/koalaman/shellcheck#installing" in result.stderr
    assert "shfmt: go install mvdan.cc/sh/v3/cmd/shfmt@latest" in result.stderr
    assert (
        "libvirt-devel: sudo dnf config-manager --set-enabled crb (Enterprise Linux only)"
        in result.stderr
    )


@pytest.mark.parametrize(
    ("distro_id", "distro_like", "manager", "docker_package"),
    [
        ("fedora", "", "dnf install", "moby-engine"),
        ("debian", "", "apt install", "docker.io"),
        ("ubuntu", "debian", "apt install", "docker.io"),
        ("opensuse-tumbleweed", "opensuse suse", "zypper install", "docker"),
        ("arch", "", "pacman -S", "docker"),
    ],
)
def test_docker_hint_names_a_package_the_family_ships(
    distro_id: str, distro_like: str, manager: str, docker_package: str, tmp_path: Path
) -> None:
    """The docker hint must name an installable package, not the bare `docker` everywhere (#2505).

    Fedora ships `moby-engine`, not `docker`, so the old mapping printed a package the
    distribution does not provide. These are the exact IDs whose engine package is known;
    everything else keeps the manual hint.
    """
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    result = _run(distro_id, str(empty), tmp_path, os_release_like=distro_like)

    assert result.returncode == 1, result.stderr
    install_lines = [line for line in result.stderr.splitlines() if manager in line]
    assert any(docker_package in line for line in install_lines), result.stderr
    assert "docker: install Docker from" not in result.stderr


@pytest.mark.parametrize(
    ("distro_id", "distro_like", "manager"),
    [
        # Enterprise Linux packages no engine in baseos, appstream, extras or CRB.
        ("rhel", "", "dnf install"),
        # An unrecognized distro has no package name to assert at all.
        ("voidlinux", "", ""),
        # ID_LIKE derivatives collapse onto a family whose engine package they do not ship:
        # Amazon Linux 2023 and Oracle Linux resolve to `fedora` without `moby-engine`, and
        # SLES resolves to `opensuse` while keeping Docker in the Containers Module.
        ("amzn", "fedora", "dnf install"),
        ("ol", "fedora", "dnf install"),
        ("sles", "suse", "zypper install"),
    ],
)
def test_families_without_a_docker_package_keep_the_manual_hint(
    distro_id: str, distro_like: str, manager: str, tmp_path: Path
) -> None:
    """Naming a package the distribution does not ship is the defect under repair, and it is worse
    than naming none: the tier installs as one transaction, so a bad name takes `git` and `make`
    with it. Only exact IDs whose engine package is known are named."""
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    result = _run(distro_id, str(empty), tmp_path, os_release_like=distro_like)

    assert result.returncode == 1, result.stderr
    install_lines = [
        line
        for line in result.stderr.splitlines()
        if (manager or "your distribution package manager") in line
    ]
    assert install_lines, result.stderr
    assert all("docker" not in line for line in install_lines), result.stderr
    assert (
        "docker: install Docker from https://docs.docker.com/engine/install/ "
        "or use podman with podman-docker" in result.stderr
    )


@pytest.mark.parametrize("distro_id", ["fedora", "rhel"])
def test_installed_libvirt_headers_do_not_emit_missing_dependency(
    distro_id: str, tmp_path: Path
) -> None:
    result = _run(distro_id, str(_bin(tmp_path)), tmp_path)

    assert result.returncode == 0, result.stderr
    assert "libvirt-devel" not in result.stderr
    assert "config-manager --set-enabled crb" not in result.stderr


def test_unknown_distro_falls_back_to_generic_hint(tmp_path: Path) -> None:
    """An unrecognized ID yields the generic, manager-agnostic instruction."""
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    result = _run("voidlinux", str(empty), tmp_path)

    assert result.returncode == 1
    assert "your distribution package manager" in result.stderr
    assert "libvirt-dev" in result.stderr


def _stub(bindir: Path, name: str, body: str) -> None:
    stub = bindir / name
    stub.write_text(body)
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def test_ppc64le_future_hint_names_the_power_qemu_package(tmp_path: Path) -> None:
    """On a ppc64le host the future tier asks for qemu-system-ppc, not the x86 emulator.

    The QEMU binary name is arch-derived (ppc64le -> qemu-system-ppc64), so a stubbed
    ``uname -m`` reporting ppc64le must route the debian install hint to qemu-system-ppc.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _stub(bindir, "uv", "#!/bin/sh\nexit 0\n")
    _stub(bindir, "pkg-config", "#!/bin/sh\nexit 0\n")
    _stub(bindir, "uname", "#!/bin/sh\necho ppc64le\n")

    result = _run("debian", str(bindir), tmp_path)

    assert "qemu-system-ppc" in result.stderr, result.stderr
    assert "qemu-system-x86" not in result.stderr


def _run_with_uname(
    distro_id: str,
    host_arch: str,
    present: tuple[str, ...],
    tmp_path: Path,
    extra_env: dict[str, str] | None = None,
    os_release_like: str = "",
) -> subprocess.CompletedProcess[str]:
    """Run the checker with a stubbed ``uname -m`` and a controlled set of present binaries.

    ``uv`` + ``pkg-config`` are always stubbed present so the required tier is satisfied and the
    cross-arch advisory (which runs regardless) is reached on a clean exit.
    """
    # A unique bindir per call so a test may invoke the checker more than once (e.g. the
    # symmetric present/absent pair) without the second mkdir colliding on the first.
    bindir = tmp_path / f"bin-{host_arch}-{'-'.join(present) or 'none'}"
    bindir.mkdir()
    _stub(bindir, "uname", f"#!/bin/sh\necho {host_arch}\n")
    for tool in ("uv", "pkg-config", *present):
        _stub(bindir, tool, "#!/bin/sh\nexit 0\n")
    return _run(
        distro_id,
        str(bindir),
        tmp_path,
        extra_env=extra_env,
        os_release_like=os_release_like,
    )


def test_advisory_shows_host_arch_first(tmp_path: Path) -> None:
    """The advisory names the host arch first, then guest arches (native/host before foreign)."""
    kvm = tmp_path / "kvm"
    kvm.write_text("")
    result = _run_with_uname(
        "debian",
        "x86_64",
        ("qemu-system-x86_64", "qemu-system-ppc64"),
        tmp_path,
        extra_env={"KDIVE_KVM_NODE": str(kvm)},
    )
    out = result.stdout
    assert "Host architecture: x86_64 (supported kdive provisioning arch)" in out
    assert out.index("guest arch x86_64:") < out.index("guest arch ppc64le:")
    # The native line reports the RESOLVED path, not the name looked for: on the RedHat family
    # the arch-named binary does not exist and the emulator lives at /usr/libexec/qemu-kvm
    # (ADR-0641 decision 3). Here that resolves to the stub on the test PATH.
    native = re.search(
        r"guest arch x86_64: available natively via (\S+) \(/dev/kvm accessible", out
    )
    assert native is not None, out
    assert native.group(1).endswith("/qemu-system-x86_64")
    assert "guest arch ppc64le: available via TCG only (qemu-system-ppc64)" in out


def test_advisory_native_line_when_kvm_absent(tmp_path: Path) -> None:
    """Native emulator present but /dev/kvm inaccessible → the TCG-fallback native line."""
    result = _run_with_uname(
        "debian",
        "x86_64",
        ("qemu-system-x86_64",),
        tmp_path,
        extra_env={"KDIVE_KVM_NODE": str(tmp_path / "nokvm")},
    )
    assert "guest arch x86_64: native emulator present, /dev/kvm not accessible" in result.stdout


def test_advisory_native_line_when_qemu_absent(tmp_path: Path) -> None:
    """No native emulator → name the package to install for native guests."""
    result = _run_with_uname("debian", "x86_64", (), tmp_path)
    want = "guest arch x86_64: not available; install qemu-system-x86 for native guests"
    assert want in result.stdout


# ── Task 2: opt-in package auto-install ──────────────────────────────────────


def test_non_tty_without_yes_stays_report_only(tmp_path: Path) -> None:
    """No -y and piped stdin => no install/sudo command ever runs (report-only contract)."""
    b = _bin(tmp_path)
    log = tmp_path / "cmd.log"
    _stub(b, "apt-get", f'#!/bin/sh\necho "$@" >> "{log}"\nexit 0')
    _stub(b, "sudo", f'#!/bin/sh\necho "$@" >> "{log}"\nexit 0')
    _run("debian", str(b), tmp_path)  # missing recommended/future deps, but no fix offered
    assert not log.exists()


@skip_if_root
def test_yes_installs_with_refresh_and_noninteractive_flag_and_sudo_n(tmp_path: Path) -> None:
    b = _bin(tmp_path)
    log = tmp_path / "cmd.log"
    sudolog = tmp_path / "sudo.log"
    _stub(b, "apt-get", f'#!/bin/sh\necho "apt-get $@" >> "{log}"\nexit 0')
    _sudo_stub(b, sudolog)
    _run("debian", str(b), tmp_path, args=["-y"])
    logged = log.read_text()
    assert "apt-get update" in logged
    assert "apt-get install -y" in logged
    assert "sudo -n" in sudolog.read_text()  # non-root path uses sudo -n under -y


@skip_if_root
def test_yes_sudo_preflight_failure_skips_with_message_no_hang(tmp_path: Path) -> None:
    b = _bin(tmp_path)
    log = tmp_path / "cmd.log"
    _stub(b, "apt-get", f'#!/bin/sh\necho installed >> "{log}"\nexit 0')
    _sudo_stub(b, tmp_path / "sudo.log", preflight_ok=False)  # sudo -n true fails (no NOPASSWD)
    r = _run("debian", str(b), tmp_path, args=["-y"])
    assert "passwordless sudo" in r.stderr
    assert not log.exists()  # install never attempted


@skip_if_root
def test_yes_install_failure_reported_not_fatal(tmp_path: Path) -> None:
    b = _bin(tmp_path)
    _stub(b, "apt-get", "#!/bin/sh\nexit 100")
    _sudo_stub(b, tmp_path / "sudo.log")
    r = _run("debian", str(b), tmp_path, args=["-y"])
    assert "failed to install" in r.stderr  # reported
    # script did not abort mid-run: the advisory still printed. _bin stubs no `uname`, so
    # host_arch is empty and the advisory takes its unsupported-host branch.
    assert "not a supported kdive provisioning arch" in r.stdout


@skip_if_root
def test_manual_hint_tools_not_auto_installed_under_yes(tmp_path: Path) -> None:
    b = _bin(tmp_path)
    log = tmp_path / "curl.log"
    _stub(b, "curl", f'#!/bin/sh\necho ran >> "{log}"\nexit 0')
    _sudo_stub(b, tmp_path / "sudo.log")
    _stub(b, "apt-get", "#!/bin/sh\nexit 0")
    _run("debian", str(b), tmp_path, args=["-y"])
    assert not log.exists()  # uv/rustup/just/prek curl|sh never executed


@skip_if_root
def test_reverify_after_install_exits_zero(tmp_path: Path) -> None:
    """A required item missing at start, materialized by the install stub, is found on re-probe."""
    b = tmp_path / "bin"
    b.mkdir()
    _stub(b, "uv", "#!/bin/sh\nexit 0\n")  # required manual-hint tool present
    _sudo_stub(b, tmp_path / "sudo.log")
    # pkg-config MISSING initially (so Required is unsatisfied); the install "creates" it,
    # and the new pkg-config exits 0 so the header probes pass too.
    apt = (
        "#!/bin/sh\n"
        f'printf "#!/bin/sh\\nexit 0\\n" > "{b}/pkg-config"\n'
        f'chmod 0755 "{b}/pkg-config"\n'
        "exit 0\n"
    )
    _stub(b, "apt-get", apt)
    path = f"{b}:{_coreutils_dir(tmp_path)}"  # chmod available for the install stub
    r = _run("debian", path, tmp_path, args=["-y"])
    assert r.returncode == 0, r.stderr
    assert "re-checking after fixes" in r.stderr
    recheck = r.stderr.split("re-checking after fixes")[1]
    assert "Required dependencies missing" not in recheck


@skip_if_root
def test_interactive_accept_uses_plain_sudo(tmp_path: Path) -> None:
    """A TTY operator who answers 'y' gets plain sudo (password allowed), not sudo -n."""
    import pty

    b = _bin(tmp_path)
    log = tmp_path / "cmd.log"
    sudolog = tmp_path / "sudo.log"
    _stub(b, "apt-get", f'#!/bin/sh\necho installed >> "{log}"\nexit 0')
    _sudo_stub(b, sudolog)
    # guestfs importable → no guestfs prompt, so the prompt count is deterministic
    venv_py = _stub_python(b, "venv-python", imports_ok=True)
    os_release = tmp_path / "os-release"
    os_release.write_text("ID=debian\n")
    env = {
        "PATH": _with_bash(str(b), tmp_path),
        "KDIVE_OS_RELEASE": str(os_release),
        "HOME": str(tmp_path),
        "KDIVE_PYTHON": str(venv_py),
        # Not via _run, so pin the host-kernel probe here too (see _run for why).
        "KDIVE_BOOT_DIR": str(tmp_path / "absent-boot"),
    }
    assert BASH is not None
    controller, worker = pty.openpty()
    os.write(controller, b"y\n" * 6)  # generously more y's than prompts; extras are harmless
    proc = subprocess.Popen(
        [BASH, str(SCRIPT)],
        stdin=worker,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
    )
    os.close(worker)
    proc.communicate(timeout=30)  # drains pipes concurrently (no deadlock)
    os.close(controller)
    logged = sudolog.read_text().splitlines()
    assert "sudo apt-get update" in logged  # the command itself is never run with -n at a TTY
    assert "sudo -v" not in logged  # this stub needs no password, so none is asked for (#4054)
    assert "installed" in log.read_text()


@pytest.mark.parametrize(
    ("without_password", "password_accepted", "status", "calls"),
    [
        (True, False, 0, ["-n true", "install-it"]),
        (False, True, 0, ["-n true", "-v", "install-it"]),
        (False, False, 77, ["-n true", "-v"]),
    ],
    ids=["no-password-needed", "password-accepted", "authentication-failed"],
)
@skip_if_root
def test_interactive_escalation_asks_for_a_password_only_when_sudo_needs_one(
    tmp_path: Path, without_password: bool, password_accepted: bool, status: int, calls: list[str]
) -> None:
    b = _bin(tmp_path)
    log = tmp_path / "sudo.log"
    _stub(
        b,
        "sudo",
        "#!/bin/sh\n"
        f'echo "$*" >> "{log}"\n'
        'case "$*" in\n'
        f'  "-n true") exit {0 if without_password else 1} ;;\n'
        f"  -v) exit {0 if password_accepted else 1} ;;\n"
        "esac\n"
        "exit 0",
    )
    assert BASH is not None
    # The function alone: the whole script would need a distro and a TTY to reach it.
    harness = (
        'source <(sed -n "/^run_privileged()/,/^}/p" "$1")\n'
        'command_exists() { command -v "$1" >/dev/null; }\n'
        "ASSUME_YES=0\n"
        "run_privileged install-it\n"
    )
    result = subprocess.run(
        [BASH, "-c", harness, "bash", str(SCRIPT)],
        env={"PATH": f"{b}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == status, result.stderr
    assert log.read_text().splitlines() == calls
    assert ("sudo authentication failed" in result.stderr) == (status == 77)


def test_report_only_output_unchanged(tmp_path: Path) -> None:
    """A non-TTY, no-arg run does not enter the fix path (no re-check, no double report)."""
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    result = _run("debian", str(empty), tmp_path)
    assert "re-checking after fixes" not in result.stderr
    # the 'missing' report appears exactly once per tier (no double render)
    assert result.stderr.count("Required dependencies missing") == 1


# ── Task 3: opt-in guestfs venv symlink (three-state) ────────────────────────


def test_installed_but_unlinked_shows_symlink_not_install_hint(tmp_path: Path) -> None:
    """Package present system-wide, venv can't import → symlink remedy, NOT an install hint."""
    b = _bin(tmp_path)
    venv_py = _stub_python(b, "venv-python", imports_ok=False)  # venv can't import guestfs
    sys_site = _sys_site(tmp_path, present=True)  # but the package IS present system-wide
    r = _run(
        "debian",
        str(b),
        tmp_path,
        extra_env={"KDIVE_PYTHON": str(venv_py), "KDIVE_GUESTFS_SYS_SITE": str(sys_site)},
    )
    # guestfs must NOT appear in any package-install hint line (it is present, just unlinked)...
    install_lines = [
        ln for ln in r.stderr.splitlines() if "install" in ln and "python3-guestfs" in ln
    ]
    assert not install_lines, install_lines
    # ...and the real remedy (the symlink) IS surfaced.
    assert "symlink" in r.stderr
    assert "python3-guestfs" in r.stderr


def test_guestfs_skips_when_py_is_not_a_venv(tmp_path: Path) -> None:
    """A system (non-venv) ${PY} must never be symlinked into."""
    site = tmp_path / "sys-site"
    site.mkdir()
    sysython = _venv_python_stub(tmp_path, site=site, minor="3.14", is_venv=False)
    sys_site = _sys_site(tmp_path, present=True)
    b = _bin(tmp_path)
    _sudo_stub(b, tmp_path / "sudo.log")
    r = _run(
        "debian",
        f"{b}:{_coreutils_dir(tmp_path)}",
        tmp_path,
        args=["-y"],
        extra_env={
            "KDIVE_PYTHON": str(sysython),
            "KDIVE_GUESTFS_SYS_SITE": str(sys_site),
            "KDIVE_SYSTEM_PY_MINOR": "3.14",
        },
    )
    assert not (site / "guestfs.py").exists()  # no symlink into the system interpreter
    assert "not a venv" in r.stderr


def test_yes_links_guestfs_when_package_present_and_venv_ok_abi(tmp_path: Path) -> None:
    """-y with matching ABI creates the symlink into the venv site-packages."""
    site = tmp_path / "venv-site"
    site.mkdir()
    venv_py = _venv_python_stub(tmp_path, site=site, minor="3.14")
    sys_site = _sys_site(tmp_path, present=True)
    b = _bin(tmp_path)
    _sudo_stub(b, tmp_path / "sudo.log")
    _run(
        "debian",
        f"{b}:{_coreutils_dir(tmp_path)}",  # ln available
        tmp_path,
        args=["-y"],
        extra_env={
            "KDIVE_PYTHON": str(venv_py),
            "KDIVE_GUESTFS_SYS_SITE": str(sys_site),
            "KDIVE_SYSTEM_PY_MINOR": "3.14",
        },
    )
    assert (site / "guestfs.py").is_symlink()
    assert list(site.glob("libguestfsmod*.so"))


def test_abi_mismatch_fails_loud_no_symlink(tmp_path: Path) -> None:
    """System/venv Python minor differ → report both versions, create no (broken) link."""
    site = tmp_path / "venv-site"
    site.mkdir()
    venv_py = _venv_python_stub(tmp_path, site=site, minor="3.14")
    sys_site = _sys_site(tmp_path, present=True)
    b = _bin(tmp_path)
    _sudo_stub(b, tmp_path / "sudo.log")
    r = _run(
        "debian",
        f"{b}:{_coreutils_dir(tmp_path)}",
        tmp_path,
        args=["-y"],
        extra_env={
            "KDIVE_PYTHON": str(venv_py),
            "KDIVE_GUESTFS_SYS_SITE": str(sys_site),
            "KDIVE_SYSTEM_PY_MINOR": "3.12",  # mismatch
        },
    )
    assert "3.12" in r.stderr and "3.14" in r.stderr
    assert not (site / "guestfs.py").exists()  # no broken link


def test_link_is_idempotent(tmp_path: Path) -> None:
    """A pre-existing correct link does not abort the run under set -e."""
    site = tmp_path / "venv-site"
    site.mkdir()
    venv_py = _venv_python_stub(tmp_path, site=site, minor="3.14")
    sys_site = _sys_site(tmp_path, present=True)
    (site / "guestfs.py").symlink_to(sys_site / "guestfs.py")  # pre-existing link
    b = _bin(tmp_path)
    _sudo_stub(b, tmp_path / "sudo.log")
    r = _run(
        "debian",
        f"{b}:{_coreutils_dir(tmp_path)}",
        tmp_path,
        args=["-y"],
        extra_env={
            "KDIVE_PYTHON": str(venv_py),
            "KDIVE_GUESTFS_SYS_SITE": str(sys_site),
            "KDIVE_SYSTEM_PY_MINOR": "3.14",
        },
    )
    assert r.returncode == 0, r.stderr
    assert (site / "guestfs.py").is_symlink()


def test_fresh_host_installs_then_links_in_one_run(tmp_path: Path) -> None:
    """Package absent at start; -y installs then links it in one run (re-probe closes the gap)."""
    site = tmp_path / "venv-site"
    site.mkdir()
    venv_py = _venv_python_stub(tmp_path, site=site, minor="3.14")
    sys_site = _sys_site(tmp_path, present=False)  # binding absent initially
    b = _bin(tmp_path)
    _sudo_stub(b, tmp_path / "sudo.log")
    # install stub materializes the binding into sys_site (`: >` is a builtin, no touch needed)
    apt = (
        "#!/bin/sh\n"
        f': > "{sys_site}/guestfs.py"\n'
        f': > "{sys_site}/libguestfsmod.cpython-314.so"\n'
        "exit 0\n"
    )
    _stub(b, "apt-get", apt)
    _run(
        "debian",
        f"{b}:{_coreutils_dir(tmp_path)}",
        tmp_path,
        args=["-y"],
        extra_env={
            "KDIVE_PYTHON": str(venv_py),
            "KDIVE_GUESTFS_SYS_SITE": str(sys_site),
            "KDIVE_SYSTEM_PY_MINOR": "3.14",
        },
    )
    assert (site / "guestfs.py").is_symlink()  # linked in the SAME run


def test_symlink_only_fix_clears_the_hint(tmp_path: Path) -> None:
    """Binding present+unlinked, all else present: -y link clears the 'symlink' hint on re-check."""
    site = tmp_path / "venv-site"
    site.mkdir()
    venv_py = _venv_python_stub(tmp_path, site=site, minor="3.14")
    sys_site = _sys_site(tmp_path, present=True)
    b = _bin(tmp_path)
    _sudo_stub(b, tmp_path / "sudo.log")
    r = _run(
        "debian",
        f"{b}:{_coreutils_dir(tmp_path)}",
        tmp_path,
        args=["-y"],
        extra_env={
            "KDIVE_PYTHON": str(venv_py),
            "KDIVE_GUESTFS_SYS_SITE": str(sys_site),
            "KDIVE_SYSTEM_PY_MINOR": "3.14",
        },
    )
    assert (site / "guestfs.py").is_symlink()
    recheck = r.stderr.split("re-checking after fixes")[1]
    assert "symlink" not in recheck


def test_cross_arch_advisory_names_foreign_package_when_absent_on_x86(tmp_path: Path) -> None:
    """On x86_64 with no ppc64 emulator, the advisory names the exact ppc64 package (stdout)."""
    result = _run_with_uname("debian", "x86_64", (), tmp_path)
    assert "guest arch ppc64le: not available; install qemu-system-ppc for" in result.stdout
    # An informational advisory must not leak into the missing-dependency (stderr) channel.
    assert "guest arch ppc64le" not in result.stderr


def test_cross_arch_advisory_reports_tcg_available_when_foreign_qemu_present(
    tmp_path: Path,
) -> None:
    """With the foreign qemu present, the advisory says 'available via TCG only', not install."""
    result = _run_with_uname("debian", "x86_64", ("qemu-system-ppc64",), tmp_path)
    assert "guest arch ppc64le: available via TCG only (qemu-system-ppc64)" in result.stdout
    assert "install qemu-system-ppc" not in result.stdout


def test_cross_arch_advisory_is_symmetric_on_ppc64le_host(tmp_path: Path) -> None:
    """On a ppc64le host the foreign arch is x86_64; absent → name the x86 package (debian)."""
    absent = _run_with_uname("debian", "ppc64le", (), tmp_path)
    assert "guest arch x86_64: not available; install qemu-system-x86 for" in absent.stdout
    present = _run_with_uname("debian", "ppc64le", ("qemu-system-x86_64",), tmp_path)
    assert "guest arch x86_64: available via TCG only (qemu-system-x86_64)" in present.stdout


def test_cross_arch_advisory_uses_opensuse_package_names(tmp_path: Path) -> None:
    """openSUSE splits the packages differently (qemu-ppc), matching package_for."""
    result = _run_with_uname("opensuse", "x86_64", (), tmp_path)
    assert "guest arch ppc64le: not available; install qemu-ppc" in result.stdout


def test_unsupported_host_arch_skips_native_qemu_and_advisory(tmp_path: Path) -> None:
    """An aarch64 host is told it is unsupported; no x86 fallback, no cross-arch advisory."""
    result = _run_with_uname("debian", "aarch64", (), tmp_path)
    assert "host arch aarch64 is not a supported kdive provisioning arch" in result.stdout
    assert "guest arch" not in result.stdout  # no cross-arch advisory
    # The future tier must not demand a native qemu for an unsupported host arch.
    assert "qemu-system-x86" not in result.stderr
    assert "qemu-system-ppc" not in result.stderr


def test_ppc64le_missing_rust_fails_with_rustup_hint(tmp_path: Path) -> None:
    """On a wheel-less ppc64le host with no Rust toolchain, the required tier fails with rustup.

    uv + pkg-config are stubbed present, so the only missing required item is the Rust
    toolchain; the check must exit 1 and route the fix through the manual rustup hint (not a
    distro package-manager line).
    """
    result = _run_with_uname("debian", "ppc64le", (), tmp_path)

    assert result.returncode == 1, result.stdout
    assert "Required dependencies missing" in result.stderr
    # rustup is a manual hint (not a distro package line): label + rustup command together.
    assert "Manual fixes your distribution's packages do not supply" in result.stderr
    assert "rustc/cargo: curl" in result.stderr
    assert "sh.rustup.rs" in result.stderr
    # It must not be routed to a distro package-manager install line.
    assert "install rustc" not in result.stderr
    assert "install cargo" not in result.stderr


def test_ppc64le_with_rust_present_does_not_flag_rust(tmp_path: Path) -> None:
    """With rustc + cargo on PATH, the ppc64le required tier no longer names a Rust toolchain."""
    result = _run_with_uname("debian", "ppc64le", ("rustc", "cargo"), tmp_path)

    assert result.returncode == 0, result.stderr
    assert "Required dependencies missing" not in result.stderr
    assert "sh.rustup.rs" not in result.stderr
    assert "rustc/cargo" not in result.stderr


def test_x86_64_never_requires_rust(tmp_path: Path) -> None:
    """x86_64 has prebuilt wheels, so a missing Rust toolchain raises no requirement (unchanged)."""
    result = _run_with_uname("debian", "x86_64", (), tmp_path)

    assert result.returncode == 0, result.stderr
    assert "sh.rustup.rs" not in result.stdout + result.stderr
    assert "rustc/cargo" not in result.stdout + result.stderr


def test_required_present_exits_zero(tmp_path: Path) -> None:
    """Stubbing uv + a permissive pkg-config satisfies the required tier."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("uv", "pkg-config"):
        stub = bindir / tool
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    result = _run("debian", str(bindir), tmp_path)

    assert result.returncode == 0, result.stderr
    assert "Required dependencies missing" not in result.stderr
    assert "Core dependencies are present" in result.stdout


def _stub_python(bindir: Path, name: str, *, imports_ok: bool) -> Path:
    """Write a python-interpreter stub that succeeds (or fails) on ``-c "import ..."``.

    Mirrors how the checker probes the worker venv: ``"$PY" -c "import guestfs"``.
    """
    body = "exit 0" if imports_ok else 'echo "ModuleNotFoundError" >&2\nexit 1'
    py = bindir / name
    py.write_text(f"#!/bin/sh\n{body}\n")
    py.chmod(py.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return py


def test_pyimport_probes_venv_interpreter_not_system_python3(tmp_path: Path) -> None:
    """The libguestfs probe uses the venv interpreter (KDIVE_PYTHON), not system python3 (#1328).

    System python3 can import guestfs, but the worker's venv cannot — the check must report
    the missing binding rather than trust system python3 for a false green.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _stub(bindir, "uv", "#!/bin/sh\nexit 0\n")
    _stub(bindir, "pkg-config", "#!/bin/sh\nexit 0\n")
    _stub_python(bindir, "python3", imports_ok=True)  # system python3 can import guestfs
    venv_py = _stub_python(bindir, "venv-python", imports_ok=False)  # the venv cannot
    sys_site = _sys_site(tmp_path, present=True)  # installed system-wide → unlinked (not absent)

    result = _run(
        "debian",
        str(bindir),
        tmp_path,
        extra_env={"KDIVE_PYTHON": str(venv_py), "KDIVE_GUESTFS_SYS_SITE": str(sys_site)},
    )

    assert "python3-guestfs" in result.stderr, result.stderr


def test_pyimport_trusts_venv_over_system_python3_when_venv_has_binding(tmp_path: Path) -> None:
    """A working venv binding suppresses the guestfs hint even when system python3 lacks it."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _stub(bindir, "uv", "#!/bin/sh\nexit 0\n")
    _stub(bindir, "pkg-config", "#!/bin/sh\nexit 0\n")
    _stub_python(bindir, "python3", imports_ok=False)  # system python3 cannot import guestfs
    venv_py = _stub_python(bindir, "venv-python", imports_ok=True)  # but the venv can
    sys_site = _sys_site(tmp_path, present=True)  # package installed system-wide

    result = _run(
        "debian",
        str(bindir),
        tmp_path,
        extra_env={"KDIVE_PYTHON": str(venv_py), "KDIVE_GUESTFS_SYS_SITE": str(sys_site)},
    )

    # package present + venv imports it → state 'ok' → no guestfs entry at all
    assert "python3-guestfs" not in result.stderr, result.stderr


def test_guestfs_hint_names_the_venv_symlink_remedy(tmp_path: Path) -> None:
    """A venv that cannot import guestfs is hinted to symlink the binding into the venv, not just
    to install the package — a uv venv has no system-site-packages, so an already-installed
    package is a dead-end fix (#1328). The hint must point at the runbook, mirroring the check.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _stub(bindir, "uv", "#!/bin/sh\nexit 0\n")
    _stub(bindir, "pkg-config", "#!/bin/sh\nexit 0\n")
    venv_py = _stub_python(bindir, "venv-python", imports_ok=False)
    sys_site = _sys_site(tmp_path, present=True)  # present system-wide, venv can't import

    result = _run(
        "debian",
        str(bindir),
        tmp_path,
        extra_env={"KDIVE_PYTHON": str(venv_py), "KDIVE_GUESTFS_SYS_SITE": str(sys_site)},
    )

    assert "symlink" in result.stderr, result.stderr
    assert "four-method-live-run.md" in result.stderr, result.stderr
    # The old "section 4b" pointer named a heading that no longer exists in that runbook.
    assert "Wire the worker venv" in result.stderr, result.stderr
    assert "section 4b" not in result.stderr, result.stderr


def test_autodetects_repo_venv_under_relative_invocation(tmp_path: Path) -> None:
    """With KDIVE_PYTHON unset, the guestfs probe autodetects the repo .venv even when the script
    is invoked by a relative path (`bash scripts/check-setup-deps.sh` from the repo root, #1328).

    The venv interpreter can import guestfs; system python3 cannot. A relative invocation must
    still resolve the venv (anchored to $PWD), so the guestfs hint stays suppressed.
    """
    assert BASH is not None
    repo = tmp_path / "repo"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(SCRIPT, scripts / "check-setup-deps.sh")
    venv_bin = repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    _stub_python(venv_bin, "python", imports_ok=True)  # the repo venv can import guestfs
    bindir = repo / "bin"
    bindir.mkdir()
    _stub(bindir, "uv", "#!/bin/sh\nexit 0\n")
    _stub(bindir, "pkg-config", "#!/bin/sh\nexit 0\n")
    _stub_python(bindir, "python3", imports_ok=False)  # system python3 cannot -> emits the hint
    sys_site = _sys_site(tmp_path, present=True)  # package present + venv imports → state 'ok'
    os_release = repo / "os-release"
    os_release.write_text("ID=debian\n")

    result = subprocess.run(
        [BASH, "scripts/check-setup-deps.sh"],  # relative path; KDIVE_PYTHON unset
        cwd=str(repo),
        env={
            "PATH": _with_bash(str(bindir), tmp_path),
            "KDIVE_OS_RELEASE": str(os_release),
            "HOME": str(tmp_path),
            "KDIVE_GUESTFS_SYS_SITE": str(sys_site),
            # Not via _run, so pin the host-kernel probe here too (see _run for why).
            "KDIVE_BOOT_DIR": str(tmp_path / "absent-boot"),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert "python3-guestfs" not in result.stderr, result.stderr


def test_redhat_names_qemu_kvm_for_the_hosts_own_emulator(tmp_path: Path) -> None:
    """EL ships no qemu-system-x86 at all; qemu-kvm is what pulls this host's own emulator."""
    result = _run_with_uname("fedora", "x86_64", (), tmp_path)
    assert "guest arch x86_64: not available; install qemu-kvm for native guests" in result.stdout


def test_redhat_keeps_the_arch_named_package_for_a_foreign_emulator(tmp_path: Path) -> None:
    """qemu-kvm pulls only the host's own emulator, so foreign advice stays arch-named."""
    result = _run_with_uname("fedora", "x86_64", (), tmp_path)
    assert "guest arch ppc64le: not available; install qemu-system-ppc for" in result.stdout


def test_redhat_nativeness_is_symmetric_on_a_ppc64le_host(tmp_path: Path) -> None:
    """On ppc64le the native row is the ppc one, so qemu-kvm moves with the host arch."""
    result = _run_with_uname("fedora", "ppc64le", (), tmp_path)
    assert "guest arch ppc64le: not available; install qemu-kvm for native guests" in result.stdout
    assert "guest arch x86_64: not available; install qemu-system-x86 for" in result.stdout


def test_el_ppc64le_does_not_offer_an_unavailable_native_emulator(tmp_path: Path) -> None:
    """Default EL ppc64le repos have no native-emulator package to offer."""
    result = _run_with_uname(
        "rocky",
        "ppc64le",
        (),
        tmp_path,
        os_release_like="rhel centos fedora",
    )

    assert (
        "guest arch ppc64le: not available; default EL ppc64le repositories provide no native "
        "emulator package"
    ) in result.stdout
    assert "qemu-kvm" not in result.stdout
    assert "qemu-kvm" not in result.stderr


@skip_if_root
def test_el_ppc64le_yes_does_not_install_an_unavailable_native_emulator(tmp_path: Path) -> None:
    """The explicit EL limitation stays outside the opt-in package-manager argv."""
    bindir = _bin(tmp_path)
    log = tmp_path / "dnf.log"
    _stub(bindir, "uname", "#!/bin/sh\necho ppc64le\n")
    _stub(bindir, "dnf", f'#!/bin/sh\necho "$@" >> "{log}"\nexit 0')
    _sudo_stub(bindir, tmp_path / "sudo.log")

    _run(
        "rocky",
        str(bindir),
        tmp_path,
        args=["-y"],
        os_release_like="rhel centos fedora",
    )

    assert "qemu-kvm" not in log.read_text()


def test_nativeness_rule_does_not_touch_debian(tmp_path: Path) -> None:
    """Debian packages the emulator per arch, so both its answers stay arch-named."""
    result = _run_with_uname("debian", "x86_64", (), tmp_path)
    assert (
        "guest arch x86_64: not available; install qemu-system-x86 for native guests"
        in result.stdout
    )


def test_native_emulator_is_found_at_the_libexec_path(tmp_path: Path) -> None:
    """EL keeps the emulator at /usr/libexec/qemu-kvm, off PATH; both probes must accept it."""
    libexec = tmp_path / "qemu-kvm-libexec"
    libexec.write_text("#!/bin/sh\nexit 0\n")
    libexec.chmod(0o755)
    # KDIVE_KVM_NODE is pinned to a readable+writable stand-in because the advisory only prints
    # the resolved path on the accessible-/dev/kvm branch; without it this assertion would pass
    # or fail on whether the real /dev/kvm happens to be world-writable on the running host.
    kvm = tmp_path / "kvm-node"
    kvm.write_text("")
    result = _run_with_uname(
        "fedora",
        "x86_64",
        (),
        tmp_path,
        extra_env={"KDIVE_QEMU_LIBEXEC": str(libexec), "KDIVE_KVM_NODE": str(kvm)},
    )
    # The advisory stops reporting it missing ...
    assert "install qemu-kvm for native guests" not in result.stdout
    # ... and reports the path it resolved, not the name it looked for.
    assert str(libexec) in result.stdout
    # The future tier is the second probe: it must not still demand the arch-named binary.
    assert "qemu-system-x86_64" not in result.stderr


def test_redhat_nativeness_rule_does_not_change_virsh_package(tmp_path: Path) -> None:
    """The emulator rule stays confined while EL gaps use manual hints."""
    result = _run_with_uname("fedora", "x86_64", (), tmp_path)
    assert "ShellCheck" not in result.stderr
    assert "shellcheck: https://github.com/koalaman/shellcheck#installing" in result.stderr
    assert "libvirt-client" in result.stderr


def test_future_tier_install_line_names_qemu_kvm_on_redhat(tmp_path: Path) -> None:
    """The second probe feeds the `-y` install list, so its package name must change too."""
    result = _run_with_uname("fedora", "x86_64", (), tmp_path)
    future = [ln for ln in result.stderr.splitlines() if ln.strip().startswith("dnf install")][-1]
    assert "qemu-kvm" in future
    assert "qemu-system-x86 " not in f"{future} "


# ── /boot kernel readability (ADR-0222, #2479) ───────────────────────────────


def _boot(tmp_path: Path, *, readable: bool) -> Path:
    """A fake /boot holding one kernel, readable or not by the invoking user."""
    d = tmp_path / "boot"
    d.mkdir()
    kernel = d / "vmlinuz-6.8.0-124-generic"
    kernel.write_text("")
    kernel.chmod(0o644 if readable else 0o000)
    return d


@skip_if_root
def test_unreadable_boot_kernel_reports_the_provisioning_remedy(tmp_path: Path) -> None:
    """Debian/Ubuntu 0600 kernels break every guest-image build (ADR-0222, #2479), so
    check-deps must say so and route the operator at the recipe that declares the mode.

    Non-root only: `[[ -r ]]` is true for uid 0 whatever the mode, which is why the remedy
    string says the probe reads as the invoking user.
    """
    result = _run(
        "debian",
        str(_bin(tmp_path)),
        tmp_path,
        extra_env={"KDIVE_BOOT_DIR": str(_boot(tmp_path, readable=False))},
    )

    assert "host kernel readability" in result.stderr, result.stderr
    assert "just prepare-local-libvirt-host" in result.stderr, result.stderr
    assert "reads as the invoking user" in result.stderr, result.stderr
    # A future-tier hint must not change the exit status (ADR-0393: warn only).
    assert result.returncode == 0, result.stdout


def test_readable_boot_kernel_reports_nothing(tmp_path: Path) -> None:
    """A readable kernel is the Fedora default and the post-provisioning Debian state."""
    result = _run(
        "debian",
        str(_bin(tmp_path)),
        tmp_path,
        extra_env={"KDIVE_BOOT_DIR": str(_boot(tmp_path, readable=True))},
    )

    assert "host kernel readability" not in result.stderr, result.stderr


def test_absent_boot_dir_reports_nothing(tmp_path: Path) -> None:
    """An unusual /boot layout must skip the probe, not fail on the literal glob."""
    result = _run(
        "debian",
        str(_bin(tmp_path)),
        tmp_path,
        extra_env={"KDIVE_BOOT_DIR": str(tmp_path / "no-such-boot")},
    )

    assert "host kernel readability" not in result.stderr, result.stderr


@skip_if_root
def test_unlistable_boot_dir_reports_the_provisioning_remedy(tmp_path: Path) -> None:
    """A /boot the invoking user cannot list hides every kernel from the glob, so a probe that
    only globbed would read it as "no kernels present" and stay silent — the state it exists
    to catch. The one-off glob cannot help here, so this branch must not offer one."""
    d = tmp_path / "boot"
    d.mkdir()
    (d / "vmlinuz-6.8.0-124-generic").write_text("")
    d.chmod(0o000)
    try:
        result = _run(
            "debian",
            str(_bin(tmp_path)),
            tmp_path,
            extra_env={"KDIVE_BOOT_DIR": str(d)},
        )
    finally:
        d.chmod(0o755)  # restore so pytest can clean the tmp tree up

    assert "host kernel readability" in result.stderr, result.stderr
    assert "is not listable by this user" in result.stderr, result.stderr
    assert "just prepare-local-libvirt-host" in result.stderr, result.stderr
    assert "sudo chgrp kvm" not in result.stderr, result.stderr
    assert result.returncode == 0, result.stdout


@pytest.mark.parametrize(
    "bash_body",
    ["#!/bin/sh\nprintf 3.2\n", "#!/bin/sh\nexit 3\n", "#!/bin/sh\nprintf garbage\n"],
    ids=["old", "failing", "unparsable"],
)
def test_path_bash_below_floor_stops_before_any_probe(tmp_path: Path, bash_body: str) -> None:
    """A PATH bash that is old, fails, or answers nonsense stops the run with the remedy."""
    b = _bin(tmp_path)
    _stub(b, "bash", bash_body)

    result = _run("debian", str(b), tmp_path)

    assert result.returncode == 1
    assert "Bash >= 4.4" in result.stderr
    assert "brew install bash" in result.stderr
    assert "dependencies missing" not in result.stderr


_SYSTEM_BASH = Path("/bin/bash")


def _system_bash_below_floor() -> bool:
    if not _SYSTEM_BASH.exists():
        return False
    proc = subprocess.run(
        [str(_SYSTEM_BASH), "-c", 'printf "%s %s" "${BASH_VERSINFO[0]}" "${BASH_VERSINFO[1]}"'],
        capture_output=True,
        text=True,
        check=False,
    )
    major, minor = (int(n) for n in proc.stdout.split())
    return (major, minor) < (4, 4)


@pytest.mark.skipif(not _system_bash_below_floor(), reason="/bin/bash already meets the floor")
def test_old_interpreter_stops_before_any_probe(tmp_path: Path) -> None:
    """Running the checker itself under an old bash (macOS /bin/bash 3.2) stops with the remedy."""
    result = subprocess.run(
        [str(_SYSTEM_BASH), str(SCRIPT)],
        env={"PATH": _with_bash(str(_bin(tmp_path)), tmp_path), "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert "brew install bash" in result.stderr
    assert "invalid option" not in result.stderr


_GNU_FEATURES = ("GNU coreutils", "GNU findutils", "GNU grep")


def test_missing_gnu_features_are_recommended_with_gnubin_hints(tmp_path: Path) -> None:
    """Without GNU tools on PATH each package is named in Recommended with its gnubin step."""
    result = _run("debian", str(_bin(tmp_path)), tmp_path)

    assert result.returncode == 0, result.stderr
    recommended = next(
        line for line in result.stderr.splitlines() if line.startswith("Recommended")
    )
    for feature in _GNU_FEATURES:
        assert feature in recommended
    for formula in ("coreutils", "findutils", "grep"):
        assert f"/opt/{formula}/libexec/gnubin" in result.stderr


def test_gnu_features_present_are_not_reported(tmp_path: Path) -> None:
    """Tools that accept the probed GNU flags clear every GNU entry."""
    b = _bin(tmp_path)
    for tool in ("realpath", "stat", "find", "grep"):
        _stub(b, tool, "#!/bin/sh\nexit 0\n")

    result = _run("debian", str(b), tmp_path)

    assert result.returncode == 0, result.stderr
    for feature in _GNU_FEATURES:
        assert feature not in result.stderr


@pytest.mark.parametrize("missing", ["git", "shellcheck", "just", "prek"])
def test_setup_requires_hook_tools_but_report_mode_keeps_them_optional(
    tmp_path: Path, missing: str
) -> None:
    bindir = _bin(tmp_path)
    for tool in {"git", "shellcheck", "just", "prek"} - {missing}:
        _stub(bindir, tool, "#!/bin/sh\nexit 0\n")
    report = _run("ubuntu", str(bindir), tmp_path)
    assert report.returncode == 0, report.stderr
    setup = _run("ubuntu", str(bindir), tmp_path, args=["--setup"])
    assert setup.returncode == 1
    assert f"Required dependencies missing: {missing}" in setup.stderr
    assert "using the hints above" in setup.stderr


def test_developer_preflight_requires_ci_tools(tmp_path: Path) -> None:
    bindir = _bin(tmp_path)
    for tool in ("git", "shellcheck", "just", "prek"):
        _stub(bindir, tool, "#!/bin/sh\nexit 0\n")
    result = _run("ubuntu", str(bindir), tmp_path, args=["--setup"])
    assert result.returncode == 1, result.stderr
    for dependency in ("docker", "shfmt", "helm", "gitleaks", "Docker daemon access"):
        assert dependency in result.stderr


def test_just_setup_installs_before_sync_and_hooks() -> None:
    just = shutil.which("just")
    if just is None:
        pytest.skip("just is required to expand the setup recipe")
    result = subprocess.run(
        [just, "--justfile", str(SCRIPT.parent.parent / "justfile"), "--dry-run", "setup"],
        capture_output=True,
        text=True,
        check=True,
    )
    commands = result.stderr
    assert commands.index("check-setup-deps.sh --install-developer") < commands.index("uv sync")
    assert commands.index("uv sync") < commands.index("prek install")
    assert commands.index("prek install") < commands.index("prek run -a")


def test_developer_preflight_succeeds_without_live_vm_tools(tmp_path: Path) -> None:
    bindir = _bin(tmp_path)
    tools = (
        "git shellcheck just prek make shfmt gitleaks realpath stat find grep docker "
        "cc curl tar xz unzip go helm actionlint promtool zsh gdb tcpdump ss"
    )
    for tool in tools.split():
        _stub(bindir, tool, "#!/bin/sh\nexit 0\n")
    _stub(bindir, "shfmt", "#!/bin/sh\necho v3.13.1\n")
    result = _run("ubuntu", str(bindir), tmp_path, args=["--setup"])
    assert result.returncode == 0, result.stderr
    assert "Developer dependencies are present" in result.stdout
    assert "Future dependencies" in result.stderr
    assert "virt-builder" in result.stderr


@pytest.mark.parametrize(
    "private,ambient,missing",
    [
        (None, "v3.13.1", False),
        (None, "v3.14.1", True),
        ("v3.13.1", "v3.14.1", False),
        ("v3.14.1", "v3.13.1", True),
    ],
)
def test_developer_preflight_uses_checkout_formatter(
    tmp_path: Path, private: str | None, ambient: str, missing: bool
) -> None:
    bindir = _bin(tmp_path)
    _stub(bindir, "shfmt", f"#!/bin/sh\necho {ambient}\n")
    if private:
        local = tmp_path / "build/dev-tools/bin"
        local.mkdir(parents=True)
        _stub(local, "shfmt", f"#!/bin/sh\necho {private}\n")
    result = _run("ubuntu", str(bindir), tmp_path, args=["--setup"])
    assert ("run just setup for the checkout-local pinned formatter" in result.stderr) == missing


@pytest.mark.parametrize("arch", ["aarch64", "ppc64le", "x86_64"])
@pytest.mark.parametrize("present", [False, True])
def test_live_drgn_source_build_autotools(tmp_path: Path, arch: str, present: bool) -> None:
    tools = (("rustc", "cargo") if arch == "ppc64le" else ()) + (
        ("autoconf", "automake", "libtoolize") if present else ()
    )
    result = _run_with_uname("debian", arch, tools, tmp_path)
    for command in ("autoconf", "automake", "libtoolize"):
        assert (command in result.stderr) == (arch != "x86_64" and not present)
    assert result.returncode == 0  # Live prerequisites are advisory in ordinary preflight.
