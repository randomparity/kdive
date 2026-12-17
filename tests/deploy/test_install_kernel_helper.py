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
    modules_path = shlex.quote(str(tmp_path / "modules"))
    source = HELPER.read_text()
    assert "BOOT_DIR=/boot\n" in source
    assert "MODULES_DIR=/lib/modules\n" in source
    helper.write_text(
        source.replace("BOOT_DIR=/boot\n", f"BOOT_DIR={boot_path}\n", 1).replace(
            "MODULES_DIR=/lib/modules\n", f"MODULES_DIR={modules_path}\n", 1
        )
    )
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
    (tmp_path / "modules").mkdir()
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
            'if [ "$relative" != . ]; then printf "/%s\\n" "$relative"; fi\n'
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
            "#!/bin/bash\n"
            'case "${@: -1}" in '
            '"$TMPDIR"/*|"$STUB_BOOT"/loader/entries/.kdive-*|"$STUB_MODULES"/*) '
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
    bodies["depmod"] = "#!/bin/bash\nexit 0\n"
    bodies["rpm"] = (
        '#!/bin/bash\n[ "$1" = -qf ] || exit 2\n'
        'if [ -e "${@: -1}/.packaged" ]; then echo kernel-modules; exit 0; fi\n'
        'echo "file ${@: -1} is not owned by any package"; exit 1\n'
    )
    for name, body in bodies.items():
        stub = stubs / name
        stub.write_text(body)
        stub.chmod(0o755)
    env = {
        "STUB_BOOT": str(boot),
        "STUB_BOOT_MOUNT": "1",
        "STUB_STATE": str(state),
        "STUB_MODULES": str(tmp_path / "modules"),
        "TMPDIR": str(scratch),
    }
    return f"{stubs}:/usr/bin:/bin", env


def _bundle(tmp_path: Path, *, include_boot_info: bool = False) -> str:
    src = tmp_path / "bundle-src"
    (src / "boot").mkdir(parents=True)
    (src / "boot" / "vmlinuz").write_bytes(b"kernel")
    modules = src / "lib" / "modules" / _KVER
    modules.mkdir(parents=True)
    (modules / "uploaded.ko").write_bytes(b"uploaded module")
    bundle = tmp_path / "bundle.tar.gz"
    with tarfile.open(bundle, "w:gz") as tar:
        tar.add(src / "boot", arcname="boot")
        tar.add(src / "lib", arcname="lib")
        if include_boot_info:
            member = tarfile.TarInfo("boot-info")
            member.type = tarfile.DIRTYPE
            tar.addfile(member)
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


@requires_curl
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("linux", f"/vmlinuz-{_KVER}"),
        ("linux", f"/boot/vmlinuz-{_KVER}"),
        ("linux", f"/fedora-token/{_KVER}/linux"),
        ("initrd", f"/microcode.img /boot/initramfs-{_KVER}.img"),
        ("version", _KVER),
    ],
)
def test_fallback_release_collision_preserves_guest_assets(
    tmp_path: Path, field: str, value: str
) -> None:
    path, env = _stub_guest(tmp_path)
    boot = tmp_path / "boot"
    entries = boot / "loader/entries"
    (entries / "slot.conf").write_text(f"title kdive\nlinux /vmlinuz-{_KVER}\noptions ro\n")
    fallback = {
        "title": "Fedora fallback",
        "linux": "/vmlinuz-fallback",
        "initrd": "/initramfs-fallback.img",
        "options": "root=rescue",
    }
    fallback[field] = value
    entry_directory = boot / "fedora-token" / _KVER
    entry_directory.mkdir(parents=True)
    (entry_directory / "linux").write_bytes(b"entry-directory kernel")
    (entry_directory / "initrd").write_bytes(b"entry-directory initramfs")
    if value.endswith("/linux"):
        fallback["initrd"] = f"/fedora-token/{_KVER}/initrd"
    (entries / "emergency.conf").write_text(
        "".join(f"{key} {val}\n" for key, val in fallback.items())
    )
    kernel = boot / f"vmlinuz-{_KVER}"
    kernel.write_bytes(b"stock kernel")
    initramfs = boot / f"initramfs-{_KVER}.img"
    initramfs.write_bytes(b"stock initramfs")
    modules = tmp_path / "modules" / _KVER
    modules.mkdir()
    (modules / "stock.ko").write_bytes(b"stock module")
    protected = [
        *entries.glob("*.conf"),
        *entry_directory.iterdir(),
        kernel,
        initramfs,
        modules / "stock.ko",
    ]
    before = {asset: asset.read_bytes() for asset in protected}

    proc = _run(*_install_args(_bundle(tmp_path)), path=path, env=env)

    assert proc.returncode == 1, proc.stderr
    assert _KVER in proc.stderr
    assert "set LOCALVERSION" in proc.stderr
    assert {asset: asset.read_bytes() for asset in protected} == before
    assert sorted(entry.name for entry in entries.iterdir()) == [
        "emergency.conf",
        "fedora.conf",
        "slot.conf",
    ]
    assert [module.name for module in modules.iterdir()] == ["stock.ko"]


@requires_curl
@pytest.mark.parametrize(
    ("subvolume", "absolute", "unresolved"),
    [("", False, False), ("boot", False, False), ("", True, False), ("", True, True)],
)
@pytest.mark.parametrize("asset", ["linux", "initrd"])
def test_fallback_alias_protects_existing_guest_assets(
    tmp_path: Path, subvolume: str, absolute: bool, unresolved: bool, asset: str
) -> None:
    path, env = _stub_guest(tmp_path, subvolume)
    boot = tmp_path / "boot"
    kernel = boot / f"vmlinuz-{_KVER}"
    image = boot / f"initramfs-{_KVER}.img"
    kernel.write_bytes(b"stock kernel")
    image.write_bytes(b"stock initramfs")
    target = kernel if asset == "linux" else image
    alias = boot / "fallback-asset"
    link_name = alias.name if unresolved else target.name
    link_target = f"/{link_name}" if absolute else link_name
    alias.symlink_to(link_target)
    prefix = f"/{subvolume}" if subvolume else ""
    fallback = boot / "loader/entries/emergency.conf"
    fallback.write_text(f"title Fedora fallback\n{asset} {prefix}/{alias.name}\n")
    modules = tmp_path / "modules" / _KVER
    modules.mkdir()
    stock_module = modules / "stock.ko"
    stock_module.write_bytes(b"stock module")
    before = {p: p.read_bytes() for p in (kernel, image, fallback, stock_module)}

    proc = _run(*_install_args(_bundle(tmp_path)), path=path, env=env)

    assert proc.returncode == 1, proc.stderr
    assert _KVER in proc.stderr
    if unresolved:
        assert "could not resolve fallback boot path" in proc.stderr
        assert "repair or remove that boot entry" in proc.stderr
    else:
        assert "set LOCALVERSION" in proc.stderr
    assert {p: p.read_bytes() for p in before} == before
    assert alias.readlink() == Path(link_target)
    assert list(modules.iterdir()) == [stock_module]


@requires_curl
@pytest.mark.parametrize("asset", ["linux", "initrd"])
def test_absolute_alias_chain_restarts_at_the_boot_filesystem_root(
    tmp_path: Path, asset: str
) -> None:
    path, env = _stub_guest(tmp_path)
    boot = tmp_path / "boot"
    target = boot / (f"vmlinuz-{_KVER}" if asset == "linux" else f"initramfs-{_KVER}.img")
    target.write_bytes(b"stock asset")
    (boot / "stock").symlink_to(target.name)
    (boot / "sub").mkdir()
    alias = boot / "sub/alias"
    alias.symlink_to("/stock")
    fallback = boot / "loader/entries/emergency.conf"
    fallback.write_text(f"title rescue\nversion 0-rescue\n{asset} /sub/alias\n")

    proc = _run(*_install_args(_bundle(tmp_path)), path=path, env=env)

    assert proc.returncode == 1, proc.stderr
    assert _KVER in proc.stderr
    assert "set LOCALVERSION" in proc.stderr
    assert target.read_bytes() == b"stock asset"
    assert alias.readlink() == Path("/stock")


@requires_curl
@pytest.mark.parametrize("mounted", ["0", "1"])
def test_fallback_alias_outside_boot_directory_preserves_existing_kernel(
    tmp_path: Path, mounted: str
) -> None:
    path, env = _stub_guest(tmp_path, "boot")
    env["STUB_BOOT_MOUNT"] = mounted
    boot = tmp_path / "boot"
    kernel = boot / f"vmlinuz-{_KVER}"
    kernel.write_bytes(b"stock kernel")
    alias = boot.resolve().parent / "outside-alias"
    target = Path("boot") / kernel.name
    alias.symlink_to(target)
    fallback = boot / "loader/entries/emergency.conf"
    fallback.write_text("title Fedora fallback\nlinux /outside-alias\n")
    before = fallback.read_bytes()

    proc = _run(*_install_args(_bundle(tmp_path)), path=path, env=env)

    assert proc.returncode == 1, proc.stderr
    assert _KVER in proc.stderr
    if mounted == "1":
        assert "could not resolve fallback boot path" in proc.stderr
        assert "repair or remove that boot entry" in proc.stderr
    else:
        assert "set LOCALVERSION" in proc.stderr
    assert alias.readlink() == target
    assert alias.read_bytes() == kernel.read_bytes() == b"stock kernel"
    assert fallback.read_bytes() == before
    assert not (boot / f"initramfs-{_KVER}.img").exists()


@requires_curl
@pytest.mark.parametrize("versioned_directory", [True, False])
def test_fallback_module_release_checked_without_flat_boot_files(
    tmp_path: Path, versioned_directory: bool
) -> None:
    path, env = _stub_guest(tmp_path)
    boot = tmp_path / "boot"
    fallback = boot / "loader/entries/emergency.conf"
    target = Path("fedora") / _KVER if versioned_directory else Path("unversioned")
    kernel = boot / target / "linux"
    kernel.parent.mkdir(parents=True)
    kernel.write_bytes(b"stock kernel")
    image = kernel.with_name("initrd")
    image.write_bytes(b"stock initramfs")
    alias = boot / "fallback"
    alias.symlink_to(target)
    fallback.write_text("title Fedora fallback\nlinux /fallback/linux\ninitrd /fallback/initrd\n")
    modules = tmp_path / "modules" / _KVER
    modules.mkdir()
    module = modules / "stock.ko"
    module.write_bytes(b"stock module")
    before = {p: p.read_bytes() for p in (kernel, image, fallback, module)}

    proc = _run(*_install_args(_bundle(tmp_path)), path=path, env=env)

    assert proc.returncode == 1, proc.stderr
    assert _KVER in proc.stderr
    if versioned_directory:
        assert "set LOCALVERSION" in proc.stderr
    else:
        assert "could not determine the fallback module release" in proc.stderr
        assert "repair or remove that boot entry" in proc.stderr
    assert {p: p.read_bytes() for p in before} == before
    assert alias.readlink() == target
    assert list(modules.iterdir()) == [module]
    assert not (boot / f"vmlinuz-{_KVER}").exists()
    assert not (boot / f"initramfs-{_KVER}.img").exists()


@requires_curl
def test_fallback_hard_link_to_destination_preserves_existing_initramfs(tmp_path: Path) -> None:
    path, env = _stub_guest(tmp_path)
    boot = tmp_path / "boot"
    image = boot / f"initramfs-{_KVER}.img"
    image.write_bytes(b"stock initramfs")
    linked = boot / "initramfs-fallback.img"
    linked.hardlink_to(image)
    fallback = boot / "loader/entries/emergency.conf"
    fallback.write_text("title rescue\nversion 0-rescue\ninitrd /initramfs-fallback.img\n")

    proc = _run(*_install_args(_bundle(tmp_path)), path=path, env=env)

    assert proc.returncode == 1, proc.stderr
    assert "set LOCALVERSION" in proc.stderr
    assert linked.read_bytes() == image.read_bytes() == b"stock initramfs"
    assert not (boot / f"vmlinuz-{_KVER}").exists()


@requires_curl
@pytest.mark.parametrize("aliased", ["fallback", "upload"])
def test_fallback_module_tree_alias_is_never_replaced(tmp_path: Path, aliased: str) -> None:
    path, env = _stub_guest(tmp_path)
    boot = tmp_path / "boot"
    (boot / "vmlinuz-6.0-stock").write_bytes(b"stock kernel")
    (boot / "loader/entries/emergency.conf").write_text(
        "title rescue\nversion 6.0-stock\nlinux /vmlinuz-6.0-stock\n"
    )
    modules = tmp_path / "modules"
    real, alias = (modules / _KVER, modules / "6.0-stock")
    if aliased == "upload":
        real, alias = alias, real
    real.mkdir()
    stock_module = real / "stock.ko"
    stock_module.write_bytes(b"stock module")
    alias.symlink_to(real.name)

    proc = _run(*_install_args(_bundle(tmp_path)), path=path, env=env)

    assert stock_module.read_bytes() == b"stock module"
    if aliased == "fallback":
        assert proc.returncode == 1, proc.stderr
        assert "uses its module tree" in proc.stderr
        assert "set LOCALVERSION" in proc.stderr
        assert alias.readlink() == Path(real.name)
        assert not (boot / f"vmlinuz-{_KVER}").exists()
    else:
        assert proc.returncode == 0, proc.stderr
        assert [module.name for module in alias.iterdir()] == ["uploaded.ko"]


@requires_curl
def test_independent_fallback_with_grub_variable_allows_install(tmp_path: Path) -> None:
    path, env = _stub_guest(tmp_path)
    boot = tmp_path / "boot"
    (boot / "vmlinuz-0-rescue").write_bytes(b"rescue kernel")
    rescue = boot / "loader/entries/emergency.conf"
    rescue.write_text(
        "title rescue\nversion 0-rescue\nlinux /vmlinuz-0-rescue\n"
        "initrd /initramfs-0-rescue.img $tuned_initrd\n"
    )
    before = rescue.read_bytes()

    proc = _run(*_install_args(_bundle(tmp_path)), path=path, env=env)

    assert proc.returncode == 0, proc.stderr
    assert (boot / f"vmlinuz-{_KVER}").read_bytes() == b"kernel"
    assert (boot / "vmlinuz-0-rescue").read_bytes() == b"rescue kernel"
    assert rescue.read_bytes() == before


@requires_curl
@pytest.mark.parametrize("line", ["linux $kernel", "linux /boot/${kernel}", "initrd $other_initrd"])
def test_fallback_grub_variable_is_refused_as_unresolvable(tmp_path: Path, line: str) -> None:
    path, env = _stub_guest(tmp_path)
    boot = tmp_path / "boot"
    kernel = boot / f"vmlinuz-{_KVER}"
    kernel.write_bytes(b"stock kernel")
    (boot / "loader/entries/emergency.conf").write_text(
        f"title rescue\n{line}\ninitrd /initramfs-0-rescue.img $tuned_initrd\n"
    )

    proc = _run(*_install_args(_bundle(tmp_path)), path=path, env=env)

    assert proc.returncode == 1, proc.stderr
    assert "could not resolve fallback boot path" in proc.stderr
    assert "repair or remove that boot entry" in proc.stderr
    assert kernel.read_bytes() == b"stock kernel"


_RESCUE_ENTRY = (
    "title rescue\nversion 0-rescue-0123\nlinux /vmlinuz-0-rescue-0123\n"
    "initrd /initramfs-0-rescue-0123.img\n"
)


@requires_curl
def test_rescue_entry_protects_a_packaged_module_tree(tmp_path: Path) -> None:
    path, env = _stub_guest(tmp_path)
    boot = tmp_path / "boot"
    (boot / "loader/entries/emergency.conf").write_text(_RESCUE_ENTRY)
    modules = tmp_path / "modules" / _KVER
    modules.mkdir()
    (modules / ".packaged").touch()
    stock_module = modules / "stock.ko"
    stock_module.write_bytes(b"stock module")

    proc = _run(*_install_args(_bundle(tmp_path)), path=path, env=env)

    assert proc.returncode == 1, proc.stderr
    assert "rescue entry" in proc.stderr
    assert _KVER in proc.stderr
    assert "set LOCALVERSION" in proc.stderr
    assert sorted(module.name for module in modules.iterdir()) == [".packaged", "stock.ko"]
    assert stock_module.read_bytes() == b"stock module"
    assert not (boot / f"vmlinuz-{_KVER}").exists()


@requires_curl
def test_rescue_entry_allows_a_retry_after_a_partial_install(tmp_path: Path) -> None:
    path, env = _stub_guest(tmp_path, previous=False)
    (tmp_path / "boot/loader/entries/emergency.conf").write_text(_RESCUE_ENTRY)
    args = _install_args(_bundle(tmp_path))

    partial = _run(*args, path=path, env={**env, "STUB_FAIL": "missing"})
    retry = _run(*args, path=path, env=env)

    assert partial.returncode == 1
    assert (tmp_path / "modules" / _KVER / "uploaded.ko").exists()
    assert retry.returncode == 0, retry.stderr


@requires_curl
def test_rescue_entry_allows_first_install_and_kdive_reinstall(tmp_path: Path) -> None:
    path, env = _stub_guest(tmp_path, previous=False)
    (tmp_path / "boot/loader/entries/emergency.conf").write_text(_RESCUE_ENTRY)
    args = _install_args(_bundle(tmp_path))

    first = _run(*args, path=path, env=env)
    repeat = _run(*args, path=path, env=env)

    assert first.returncode == 0, first.stderr
    assert repeat.returncode == 0, repeat.stderr
    modules = tmp_path / "modules" / _KVER
    assert [module.name for module in modules.iterdir()] == ["uploaded.ko"]


@requires_curl
@pytest.mark.parametrize("link", ["dangling", "entry", "directory"])
def test_linked_boot_entries_are_refused_as_unresolvable(tmp_path: Path, link: str) -> None:
    path, env = _stub_guest(tmp_path)
    boot = tmp_path / "boot"
    entries = boot / "loader/entries"
    if link == "dangling":
        (entries / "linked.conf").symlink_to("/loader/real/linked.conf")
    elif link == "entry":
        (entries / "linked.conf").symlink_to("emergency.conf")
    else:
        entries.rename(boot / "loader/real")
        entries.symlink_to("real")

    proc = _run(*_install_args(_bundle(tmp_path)), path=path, env=env)

    assert proc.returncode == 1, proc.stderr
    assert _KVER in proc.stderr
    assert "repair or remove that boot entry" in proc.stderr
    assert not (boot / f"vmlinuz-{_KVER}").exists()


@requires_curl
def test_grubby_scratch_does_not_share_archive_member_paths(tmp_path: Path) -> None:
    path, env = _stub_guest(tmp_path)
    url = _bundle(tmp_path, include_boot_info=True)

    proc = _run(*_install_args(url), path=path, env=env)

    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "boot" / f"vmlinuz-{_KVER}").read_bytes() == b"kernel"
    assert (tmp_path / "boot/loader/entries/slot.conf").is_file()


@requires_curl
@pytest.mark.parametrize("missing_entries", [True, False])
def test_install_does_not_write_assets_if_fallback_entries_cannot_be_checked(
    tmp_path: Path, missing_entries: bool
) -> None:
    path, env = _stub_guest(tmp_path)
    boot = tmp_path / "boot"
    entries = boot / "loader/entries"
    if missing_entries:
        entries.rename(entries.with_name("offline"))
        message = "could not read fallback boot entries"
    else:
        (entries / "invalid.conf").mkdir()
        message = "could not inspect fallback boot entry"

    proc = _run(*_install_args(_bundle(tmp_path)), path=path, env=env)

    assert proc.returncode == 1, proc.stderr
    assert message in proc.stderr
    assert _KVER in proc.stderr
    assert "repair or remove that boot entry" in proc.stderr
    assert not (boot / f"vmlinuz-{_KVER}").exists()
    assert not (boot / f"initramfs-{_KVER}.img").exists()
    assert not (tmp_path / "modules" / _KVER).exists()


@requires_curl
def test_reinstall_replaces_assets_owned_by_the_kdive_slot(tmp_path: Path) -> None:
    path, env = _stub_guest(tmp_path, previous=False)
    boot = tmp_path / "boot"
    entries = boot / "loader/entries"
    stock = entries / "fedora.conf"
    stock.write_text(
        f"title Fedora\nversion {_KVER}-stock\n"
        f"linux /vmlinuz-{_KVER}-stock\noptions {_DEFAULT_ARGS}\n"
    )
    before = stock.read_bytes()
    args = _install_args(_bundle(tmp_path))
    first = _run(*args, path=path, env=env)
    assert first.returncode == 0, first.stderr
    slot = (entries / "new.conf").read_bytes()
    kernel = boot / f"vmlinuz-{_KVER}"
    initramfs = boot / f"initramfs-{_KVER}.img"
    modules = tmp_path / "modules" / _KVER
    kernel.write_bytes(b"old KDIVE kernel")
    initramfs.write_bytes(b"old KDIVE initramfs")
    (modules / "old.ko").write_bytes(b"old KDIVE module")

    repeat = _run(*args, path=path, env=env)

    assert repeat.returncode == 0, repeat.stderr
    assert kernel.read_bytes() == b"kernel"
    assert initramfs.read_bytes() == b"initramfs"
    assert [module.name for module in modules.iterdir()] == ["uploaded.ko"]
    assert (modules / "uploaded.ko").read_bytes() == b"uploaded module"
    assert (entries / "new.conf").read_bytes() == slot
    assert stock.read_bytes() == before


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


@pytest.mark.parametrize("condition", ["kernelopts-unset", "grubenv"])
def test_literal_kdump_options_keep_an_unset_kernelopts_reference(
    tmp_path: Path, condition: str
) -> None:
    """A requested crashkernel= needs no removal, so grubenv's kernelopts is never read."""
    rc, err = _install(
        tmp_path,
        "crashkernel=256M label=C&D",
        "kdump",
        default_options="$kernelopts",
        STUB_FAIL=condition,
    )
    assert rc == 0, err
    assert _options(tmp_path) == ["$kernelopts", "crashkernel=256M", "label=C&D"]
    assert "--remove-args" not in _state(tmp_path, "grubby.log")
    assert "enable kdump.service" in _state(tmp_path, "systemctl.log")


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
