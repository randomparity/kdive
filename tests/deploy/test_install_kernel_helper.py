"""Behavioral tests for deploy/remote-libvirt-guest-helpers/kdive-install-kernel's exit codes.

These pin the exit-code contract of ADR-0489 at the artifact that actually emits it. The worker
side (``src/kdive/providers/remote_libvirt/lifecycle/install.py``) maps those codes onto failure
categories, and since ADR-0483 the category decides whether a failed install may be retried — so
the two separately-versioned artifacts have to agree on what ``75`` means. The worker's constant
is imported here rather than restated, so a change on either side breaks this test.

The helper is driven with ``file://`` URLs: ``curl`` fetches a local path with no network and no
object store, which is enough to exercise the fetch step (missing file) and the step right after
it (a file that is not a gzip tarball) — the two conditions the contract has to tell apart.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from kdive.providers.remote_libvirt.lifecycle.install import _HELPER_EX_TEMPFAIL

HELPER = (
    Path(__file__).resolve().parents[2]
    / "deploy"
    / "remote-libvirt-guest-helpers"
    / "kdive-install-kernel"
)
BASH = shutil.which("bash")

# The helper shells out to curl for the bundle fetch; without it the fetch step cannot be reached.
requires_curl = pytest.mark.skipif(
    shutil.which("curl") is None, reason="curl is required to exercise the helper's fetch step"
)


@pytest.fixture(autouse=True)
def guest_boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Isolate the helper's fixed guest filesystem boundary.
    helper = tmp_path / "guest-helper"
    boot_path = shlex.quote(str(tmp_path / "boot"))
    source = HELPER.read_text()
    assert "BOOT_DIR=/boot\n" in source
    helper.write_text(source.replace("BOOT_DIR=/boot\n", f"BOOT_DIR={boot_path}\n", 1))
    monkeypatch.setattr(__name__ + ".HELPER", helper)


def _run(
    *args: str, path: str = "/usr/bin:/bin", env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    assert BASH is not None, "bash is required to run the helper"
    return subprocess.run(
        [BASH, str(HELPER), *args],
        env={"PATH": path, **(env or {})},
        capture_output=True,
        text=True,
        check=False,
    )


def _install_args(url: str) -> list[str]:
    return ["install", "--url", url, "--cmdline", "console=ttyS0", "--method", "host_dump"]


@requires_curl
def test_unfetchable_bundle_exits_tempfail(tmp_path: Path) -> None:
    """The one transient condition: the bundle never arrived, so a retry can heal it."""
    proc = _run(*_install_args(f"file://{tmp_path / 'no-such-bundle.tar.gz'}"))
    assert proc.returncode == _HELPER_EX_TEMPFAIL
    assert "bundle download failed" in proc.stderr


@requires_curl
def test_fetched_but_unextractable_bundle_exits_deterministic(tmp_path: Path) -> None:
    """One step later, the opposite verdict: bytes that arrived whole and will not extract.

    Re-downloading yields the same bytes, so this must NOT be the retryable code — this is the
    discrimination the single-exit-code helper could not express.
    """
    bundle = tmp_path / "bundle.tar.gz"
    bundle.write_bytes(b"not a gzip tarball")
    proc = _run(*_install_args(f"file://{bundle}"))
    assert proc.returncode == 1
    assert "bundle extract failed" in proc.stderr


def test_absent_curl_exits_deterministic_not_tempfail(tmp_path: Path) -> None:
    """A guest image with no curl is an image defect, and no number of retries installs one.

    Without the preflight, `curl … || die_tempfail` swallows the shell's 127 for a program it
    could not find and reports a permanent image defect as the retryable code — which would make
    the most-documented setup mistake in this repo burn the whole retry budget.
    """
    empty_path = tmp_path / "bin"
    empty_path.mkdir()
    proc = _run(*_install_args("file:///dev/null"), path=str(empty_path))
    assert proc.returncode == 1
    assert "curl is not installed" in proc.stderr


@requires_curl
def test_refused_connection_exits_tempfail() -> None:
    """curl ran and could not reach the store: the transient this contract exists to name.

    Port 1 on loopback refuses instantly, and curl does not retry a refused connection without
    `--retry-connrefused`, so this costs no wall time.
    """
    proc = _run(*_install_args("http://127.0.0.1:1/bundle.tar.gz"))
    assert proc.returncode == _HELPER_EX_TEMPFAIL
    assert "bundle download failed" in proc.stderr


def test_missing_required_argument_exits_deterministic() -> None:
    """A worker/helper contract mismatch is permanent; no retry supplies the argument."""
    proc = _run("install", "--url", "file:///dev/null")
    assert proc.returncode == 1


def test_unknown_subcommand_exits_deterministic() -> None:
    proc = _run("wat")
    assert proc.returncode == 1
    assert "unknown subcommand" in proc.stderr


# The base image's default BLS options, as `grubby --copy-default` hands them to the kdive slot. The
# crashkernel= range is what a Rocky 10 image ships (#3094).
_DEFAULT_ARGS = "ro root=UUID=0000 crashkernel=1G-4G:192M,4G-64G:256M,64G-:512M rhgb"
_KVER = "6.18.54-kdive-test"

# A grubby that models the one slot the helper writes: --copy-default prepends the default's
# options, --update-kernel=TITLE=kdive --remove-args=<key> drops <key> and <key>=*. Any other
# --update-kernel target is not the slot. Every call is logged.
_GRUBBY_STUB = """#!/bin/bash
set -eu
state="$STUB_STATE"
entries="$STUB_BOOT/loader/entries"
for arg in "$@"; do
  case "$arg" in --bls-directory=*) entries="${arg#*=}" ;; esac
done
echo "$*" >>"$state/grubby.log"
case "$1" in
--info=ALL)
  [ "${STUB_FAIL:-}" != list ] || exit 1
  for entry in "$entries"/*.conf; do
    echo "title=\\"$(sed -n 's/^title //p' "$entry")\\""
  done
  ;;
--info=DEFAULT|--info=0)
  saved="${STUB_SAVED_ENTRY:-fedora}"
  if [ "${STUB_FAIL:-}" = default-fail ]; then exit 1; fi
  if [ "${STUB_FAIL:-}" = blank ] && [ "$1" = --info=DEFAULT ]; then echo; exit 0; fi
  if [ "${STUB_FAIL:-}" = fallback ]; then [ "$1" != --info=0 ] && exit 0; exit 1; fi
  if [ "$1" = --info=0 ]; then saved=0; fi
  if [[ "$saved" =~ ^[0-9]+$ ]]; then
    mapfile -t ids < <(basename -s .conf -a "$entries"/*.conf | sort -Vr)
    saved="${ids[$saved]}"
  fi
  if [ -f "$entries/$saved.conf" ]; then echo "id=\\"$saved\\""; fi
  ;;
--info=TITLE=kdive)
  [ "${STUB_FAIL:-}" != lookup ] || exit 1
  for entry in "$entries"/*.conf; do
    if grep -Fxq 'title kdive' "$entry"; then
      id="${entry##*/}"
      echo "id=\\"${id%.conf}\\""
    fi
  done
  [ "${STUB_FAIL:-}" != duplicate ] || echo 'id="second-slot"'
  [ "${STUB_FAIL:-}" != mixed ] || echo 'id="bad"suffix"'
  ;;
--add-kernel=*)
  args="" copy=0
  for arg in "$@"; do
    case "$arg" in --args=*) args="${arg#--args=}" ;; --copy-default) copy=1 ;; esac
  done
  if [ "$copy" = 1 ]; then
    args="$(sed -n 's/^options //p' "$entries/template.conf")${args:+ $args}"
  fi
  kernel="${1#--add-kernel=}"
  initrd="${2#--initrd=}"
  if [ "$STUB_BOOT_MOUNT" = 1 ]; then
    kernel="/${kernel#"$STUB_BOOT"/}"
    initrd="/${initrd#"$STUB_BOOT"/}"
  fi
  if [ "${STUB_CORRUPT:-}" = linux ]; then kernel=/missing; fi
  if [ "${STUB_CORRUPT:-}" = initrd ]; then initrd=/missing; fi
  printf 'title kdive\\nlinux %s\\ninitrd %s\\noptions $kernelopts\\n' \\
    "$kernel" "$initrd" >"$entries/new.conf"
  # Fedora's set_bls_value() uses a sed replacement, where an ampersand expands.
  sed -i "s|^options .*|options $args|" "$entries/new.conf"
  case "${STUB_CORRUPT:-}" in
    missing-options) sed -i '/^options /d' "$entries/new.conf" ;;
    duplicate-options) printf 'options ro\\n' >>"$entries/new.conf" ;;
  esac
  ;;
--update-kernel=TITLE=kdive)
  [ -z "${STUB_FAIL_UPDATE:-}" ] || exit 1
  key="${2#--remove-args=}" kept=()
  args="$(sed -n 's/^options //p' "$entries/new.conf")"
  if [ -n "${STUB_KERNEL_OPTS:-}" ]; then
    args="${args//'$kernelopts'/"$STUB_KERNEL_OPTS"}"
  fi
  for tok in $args; do
    case "$tok" in "$key" | "$key"=*) ;; *) kept+=("$tok") ;; esac
  done
  sed -i "s/^options .*/options ${kept[*]}/" "$entries/new.conf"
  ;;
*) exit 1 ;;
esac
"""


def _stub_guest(
    tmp_path: Path,
    subvolume: str = "",
    *,
    previous: bool = True,
    default_options: str = _DEFAULT_ARGS,
) -> tuple[str, dict[str, str]]:
    """Keep every guest write within the temporary boot filesystem or scratch directory."""
    real_rm = shutil.which("rm")
    assert real_rm is not None
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    boot = tmp_path / "boot"
    filesystem = state / "disk" / subvolume
    (filesystem / "loader/entries").mkdir(parents=True)
    boot.symlink_to(filesystem, target_is_directory=True)
    entries = filesystem / "loader/entries"
    if previous:
        (entries / "slot.conf").write_text("title kdive\nlinux /stale\noptions old=kdive\n")
    (entries / "fedora.conf").write_text(f"title Fedora\noptions {default_options}\n")
    (entries / "emergency.conf").write_text("title rescue\noptions root=rescue\n")
    bodies = {
        "grubby": _GRUBBY_STUB,
        "mountpoint": '#!/bin/bash\n[ "$STUB_BOOT_MOUNT" = 1 ]\n',
        "grub2-mkrelpath": (
            "#!/bin/bash\nset -eu\n"
            '[ "${STUB_FAIL:-}" != resolve ] || exit 1\n'
            'if [ "${STUB_FAIL:-}" = relative ]; then echo relative; exit; fi\n'
            'relative=$(realpath -e --relative-to="$STUB_STATE/disk" "$1")\n'
            'printf "/%s\\n" "$relative"\n'
        ),
        "grub2-editenv": (
            "#!/bin/bash\nset -eu\n"
            '[ "${STUB_FAIL:-}" != grubenv ] || exit 1\n'
            'if [ "${STUB_FAIL:-}" = kernelopts-unset ]; then\n'
            '  printf "saved_entry=fedora\\n"\n'
            "else\n"
            '  printf "kernelopts=%s\\n" "${STUB_KERNEL_OPTS:-}"\n'
            "fi\n"
        ),
        "install": (
            '#!/bin/bash\n[[ "${@: -1}" == "$STUB_BOOT/"* ]] || exit 1\n'
            'exec /usr/bin/install "$@"\n'
        ),
        "dracut": (
            '#!/bin/bash\n[[ "$2" == "$STUB_BOOT/"* ]] || exit 1\n'
            '[ "${STUB_FAIL:-}" = missing ] || printf initramfs >"$2"\n'
        ),
        "systemctl": '#!/bin/bash\necho "$*" >>"$STUB_STATE/systemctl.log"\n',
        "rm": (
            '#!/bin/bash\ncase "${@: -1}" in "$TMPDIR"/*|"$STUB_BOOT"/loader/entries/.kdive-*) '
            f'exec {real_rm} "$@" ;; esac\n'
        ),
    }
    for name in ("ln", "mv"):
        bodies[name] = (
            "#!/bin/bash\nset -eu\n"
            'case "${STUB_OCCUPY:-}" in\n'
            '  symlink) /bin/ln -s missing "${@: -1}" ;;\n'
            '  competing) printf "another entry" >"${@: -1}" ;;\n'
            "esac\n"
            f'exec /bin/{name} "$@"\n'
        )
    for name in ("depmod", "cp"):
        bodies[name] = "#!/bin/bash\nexit 0\n"
    for name, body in bodies.items():
        stub = stubs / name
        stub.write_text(body)
        stub.chmod(0o755)
    env = {
        "STUB_BOOT": str(boot),
        "STUB_BOOT_MOUNT": "1",
        "STUB_STATE": str(state),
        "TMPDIR": str(scratch),
    }
    return f"{stubs}:/usr/bin:/bin", env


def _bundle(tmp_path: Path) -> str:
    src = tmp_path / "bundle-src"
    (src / "boot").mkdir(parents=True)
    (src / "boot" / "vmlinuz").write_bytes(b"kernel")
    (src / "lib" / "modules" / _KVER).mkdir(parents=True)
    bundle = tmp_path / "bundle.tar.gz"
    with tarfile.open(bundle, "w:gz") as tar:
        tar.add(src / "boot", arcname="boot")
        tar.add(src / "lib", arcname="lib")
    return f"file://{bundle}"


def _install(
    tmp_path: Path,
    cmdline: str,
    method: str,
    *,
    subvolume: str = "",
    previous: bool = True,
    default_options: str = _DEFAULT_ARGS,
    **extra_env: str,
) -> tuple[int, str]:
    path, env = _stub_guest(tmp_path, subvolume, previous=previous, default_options=default_options)
    url = _bundle(tmp_path)
    args = ["install", "--url", url, "--cmdline", cmdline, "--method", method]
    proc = _run(*args, path=path, env={**env, **extra_env})
    return proc.returncode, proc.stderr


def _state(tmp_path: Path, name: str) -> str:
    log = tmp_path / "state" / name
    return log.read_text() if log.exists() else ""


def _options(tmp_path: Path) -> list[str]:
    entry = (tmp_path / "boot/loader/entries/slot.conf").read_text()
    return next(line.split()[1:] for line in entry.splitlines() if line.startswith("options "))


@pytest.mark.parametrize(
    ("saved", "inherited"),
    [("slot", "old=kdive"), ("1", "root=UUID=0000"), ("removed", "old=kdive")],
)
def test_reinstall_preserves_selected_entry_and_its_options(
    tmp_path: Path, saved: str, inherited: str
) -> None:
    rc, err = _install(tmp_path, "console=hvc0", "gdbstub", STUB_SAVED_ENTRY=saved)
    assert rc == 0, err
    entries = tmp_path / "boot/loader/entries"
    assert sorted(path.name for path in entries.iterdir()) == [
        "emergency.conf",
        "fedora.conf",
        "slot.conf",
    ]
    assert inherited in _options(tmp_path)
    assert "--remove-kernel" not in _state(tmp_path, "grubby.log")


def test_first_install_adds_one_slot_without_changing_the_fedora_entry(tmp_path: Path) -> None:
    rc, err = _install(tmp_path, "console=hvc0", "gdbstub", previous=False)
    assert rc == 0, err
    entries = tmp_path / "boot/loader/entries"
    assert (entries / "fedora.conf").read_text() == f"title Fedora\noptions {_DEFAULT_ARGS}\n"
    assert sorted(p.name for p in entries.iterdir()) == [
        "emergency.conf",
        "fedora.conf",
        "new.conf",
    ]
    assert "title kdive" in (entries / "new.conf").read_text().splitlines()


@pytest.mark.parametrize("occupant", ["symlink", "competing"])
def test_first_install_preserves_an_occupied_destination(tmp_path: Path, occupant: str) -> None:
    rc, err = _install(tmp_path, "console=hvc0", "gdbstub", previous=False, STUB_OCCUPY=occupant)
    assert rc == 1, err
    target = tmp_path / "boot/loader/entries/new.conf"
    if occupant == "symlink":
        assert target.readlink() == Path("missing")
    else:
        assert target.read_text() == "another entry"


@pytest.mark.parametrize(("subvolume", "mounted"), [("", "1"), ("boot", "1"), ("boot", "0")])
def test_grub_loads_both_installed_files_from_the_boot_filesystem(
    tmp_path: Path, subvolume: str, mounted: str
) -> None:
    rc, err = _install(
        tmp_path, "console=hvc0", "gdbstub", subvolume=subvolume, STUB_BOOT_MOUNT=mounted
    )
    assert rc == 0, err
    entry = (tmp_path / "boot/loader/entries/slot.conf").read_text()
    fields = dict(line.split(maxsplit=1) for line in entry.splitlines())
    disk = tmp_path / "state/disk"
    assert (disk / fields["linux"].lstrip("/")).read_bytes() == b"kernel"
    assert (disk / fields["initrd"].lstrip("/")).read_bytes() == b"initramfs"


@pytest.mark.parametrize("field", ["linux", "initrd"])
def test_wrong_generated_path_fails_the_install(tmp_path: Path, field: str) -> None:
    rc, err = _install(tmp_path, "console=hvc0", "gdbstub", STUB_CORRUPT=field)
    assert rc == 1
    assert "boot entry" in err
    entries = tmp_path / "boot/loader/entries"
    assert "linux /stale" in (entries / "slot.conf").read_text().splitlines()
    assert not list(entries.glob(".kdive-*"))


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("missing", "missing installed boot file"),
        ("resolve", "could not resolve boot file"),
        ("relative", "invalid GRUB path"),
        ("list", "could not list"),
        ("lookup", "could not locate"),
        ("fallback", "could not locate the fallback boot entry"),
        ("duplicate", "expected one boot entry"),
        ("mixed", "expected one boot entry"),
        ("blank", "expected one boot entry"),
        ("default-fail", "could not locate boot entry"),
    ],
)
def test_install_rejects_unresolved_or_ambiguous_slot(
    tmp_path: Path, failure: str, message: str
) -> None:
    rc, err = _install(tmp_path, "console=hvc0", "gdbstub", STUB_FAIL=failure)
    assert rc == 1
    assert message in err


@requires_curl
def test_non_kdump_install_drops_the_inherited_crashkernel(tmp_path: Path) -> None:
    """A gdbstub slot must not keep the image default's reservation (#3094).

    With it, the guest reserves crash memory, and boot()'s #1610 gate waits for a kdump that a
    non-kdump Run never arms. The rest of the default (root=) and the requested args survive.
    """
    rc, err = _install(tmp_path, "console=ttyS0 nokaslr", "gdbstub")
    assert rc == 0, err
    slot = _options(tmp_path)
    assert not [tok for tok in slot if "crashkernel=" in tok]
    assert {"root=UUID=0000", "console=ttyS0", "nokaslr"} <= set(slot)


@requires_curl
def test_kdump_install_keeps_its_requested_crashkernel(tmp_path: Path) -> None:
    """A kdump install runs as before: no removal, its reservation stays, kdump is enabled."""
    rc, err = _install(tmp_path, "console=ttyS0 crashkernel=256M", "kdump")
    assert rc == 0, err
    assert "crashkernel=256M" in _options(tmp_path)
    assert "--remove-args" not in _state(tmp_path, "grubby.log")
    assert "enable kdump.service" in _state(tmp_path, "systemctl.log")


@pytest.mark.parametrize(
    ("cmdline", "method", "expected"),
    [
        (
            "console=hvc0 systemd.setenv=LABEL=A&B",
            "gdbstub",
            "ro root=UUID=0000 rhgb console=hvc0 systemd.setenv=LABEL=A&B",
        ),
        (
            "console=hvc0 crashkernel=256M systemd.setenv=LABEL=A&B&&C",
            "kdump",
            f"{_DEFAULT_ARGS} console=hvc0 crashkernel=256M systemd.setenv=LABEL=A&B&&C",
        ),
    ],
)
def test_install_preserves_literal_ampersands_in_bls_options(
    tmp_path: Path, cmdline: str, method: str, expected: str
) -> None:
    rc, err = _install(tmp_path, cmdline, method)
    assert rc == 0, err
    entry = (tmp_path / "boot/loader/entries/slot.conf").read_text().splitlines()
    assert [line for line in entry if line.startswith("options ")] == [f"options {expected}"]


@pytest.mark.parametrize("corruption", ["missing-options", "duplicate-options"])
def test_literal_options_require_one_staged_options_field(tmp_path: Path, corruption: str) -> None:
    rc, err = _install(tmp_path, "crashkernel=256M label=A&B", "kdump", STUB_CORRUPT=corruption)
    assert rc == 1
    assert "expected one options field" in err
    entries = tmp_path / "boot/loader/entries"
    assert (entries / "slot.conf").read_text() == "title kdive\nlinux /stale\noptions old=kdive\n"
    assert not list(entries.glob(".kdive-*"))
    assert not _state(tmp_path, "systemctl.log")


@pytest.mark.parametrize("line_break", ["\n", "\r"])
def test_literal_options_require_a_single_line(tmp_path: Path, line_break: str) -> None:
    rc, err = _install(tmp_path, f"label=A&B{line_break}options root=other", "gdbstub")
    assert rc == 1
    assert "kernel command line must be a single line" in err
    assert _options(tmp_path) == ["old=kdive"]


@pytest.mark.parametrize(
    ("default_options", "kernelopts", "method", "cmdline"),
    [
        ("ro root=LABEL=A&B", "", "gdbstub", "label=C&D"),
        ("ro root=LABEL=A&B", "", "kdump", "crashkernel=256M label=C&D"),
        ("$kernelopts", "ro root=LABEL=A&B", "gdbstub", "label=C&D"),
    ],
)
def test_install_rejects_unverifiable_inherited_ampersands(
    tmp_path: Path, default_options: str, kernelopts: str, method: str, cmdline: str
) -> None:
    rc, err = _install(
        tmp_path, cmdline, method, default_options=default_options, STUB_KERNEL_OPTS=kernelopts
    )
    assert rc == 1
    assert "inherited boot options contain an ampersand" in err
    assert _options(tmp_path) == ["old=kdive"]
    assert not _state(tmp_path, "systemctl.log")


def test_literal_options_require_readable_kernelopts_when_grubby_expands_them(
    tmp_path: Path,
) -> None:
    rc, err = _install(
        tmp_path, "label=A&B", "gdbstub", default_options="$kernelopts", STUB_FAIL="grubenv"
    )
    assert rc == 1
    assert "could not inspect inherited kernelopts" in err
    assert _options(tmp_path) == ["old=kdive"]


@pytest.mark.parametrize(
    ("condition", "kernelopts"), [("kernelopts-unset", ""), ("", ""), ("", " \t ")]
)
def test_literal_options_require_resolved_kernelopts_to_remove_crashkernel(
    tmp_path: Path, condition: str, kernelopts: str
) -> None:
    rc, err = _install(
        tmp_path,
        "label=A&B",
        "gdbstub",
        default_options="$kernelopts",
        STUB_FAIL=condition,
        STUB_KERNEL_OPTS=kernelopts,
    )
    assert rc == 1
    assert "cannot remove inherited crashkernel without kernelopts" in err
    entries = tmp_path / "boot/loader/entries"
    assert (entries / "slot.conf").read_text() == "title kdive\nlinux /stale\noptions old=kdive\n"
    assert not list(entries.glob(".kdive-*"))


@pytest.mark.parametrize(
    ("default_options", "kernelopts", "method", "cmdline"),
    [
        (r"ro root=LABEL=Fedora\x20Root", "", "gdbstub", "label=C&D"),
        (r"ro root=LABEL=Fedora\x20Root", "", "kdump", "crashkernel=256M label=C&D"),
        ("$kernelopts", r"ro root=LABEL=Fedora\x20Root", "gdbstub", "label=C&D"),
        (r"ro label=x\x20\x22--\x22 root=UUID=0000", "", "gdbstub", "label=C&D"),
    ],
)
def test_literal_options_reject_corrupted_inherited_root(
    tmp_path: Path, default_options: str, kernelopts: str, method: str, cmdline: str
) -> None:
    rc, err = _install(
        tmp_path, cmdline, method, default_options=default_options, STUB_KERNEL_OPTS=kernelopts
    )
    assert rc == 1
    assert "inherited root options changed" in err
    assert _options(tmp_path) == ["old=kdive"]
    assert not _state(tmp_path, "systemctl.log")


@pytest.mark.parametrize(
    ("method", "cmdline", "expected"),
    [
        (
            "gdbstub",
            "label=C&D",
            ["ro", "root=UUID=0000", "rhgb", "label=C&D"],
        ),
        (
            "kdump",
            "crashkernel=256M label=C&D",
            ["$kernelopts", "crashkernel=256M", "label=C&D"],
        ),
    ],
)
def test_literal_options_keep_the_root_referenced_by_kernelopts(
    tmp_path: Path, method: str, cmdline: str, expected: list[str]
) -> None:
    rc, err = _install(
        tmp_path, cmdline, method, default_options="$kernelopts", STUB_KERNEL_OPTS=_DEFAULT_ARGS
    )
    assert rc == 0, err
    assert _options(tmp_path) == expected


@requires_curl
def test_failed_crashkernel_removal_exits_deterministic(tmp_path: Path) -> None:
    """A grubby that cannot edit the slot is an image defect like every other grubby step."""
    rc, err = _install(tmp_path, "console=ttyS0 nokaslr", "gdbstub", STUB_FAIL_UPDATE="1")
    assert rc == 1
    assert "crashkernel" in err


@requires_curl
def test_installs_uploaded_vmlinux(tmp_path: Path, monkeypatch, debug_args) -> None:
    helper = tmp_path / "kdive-install-kernel"
    shutil.copyfile(HELPER, helper)
    args = debug_args(helper)
    monkeypatch.setattr(__name__ + ".HELPER", helper)
    path, env = _stub_guest(tmp_path)
    proc = _run(*_install_args(_bundle(tmp_path)), *args, path=path, env=env)
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "debug" / _KVER / "vmlinux").read_bytes() == b"DWARF"
