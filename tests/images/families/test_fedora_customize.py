"""Fedora/rhel-family rootfs customization contracts (ADR-0251)."""

from __future__ import annotations

import shlex
import socket
import subprocess  # noqa: S404 - runs the rendered unit's fixed shell command
from pathlib import Path

import pytest
import yaml

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.images.families import _fedora_customize
from kdive.images.families._fedora_customize import (
    KDIVE_CLOUD_CFG_PATH,
    NOCLOUD_SEED_DIR,
    SEED_MACHINE_ID,
    cloud_init_first_boot_steps,
    drgn_helper_steps,
    drgn_version_marker_steps,
    faultinject_helper_steps,
    makedumpfile_version_marker_steps,
    readiness_unit,
)
from kdive.images.families.base import CustomizeContext
from kdive.images.families.steps import Mkdir, RunCommand, StageFile, Step, WriteFile
from kdive.images.planes._build_common import (
    DRGN_MARKER_GUEST_PATH,
    MAKEDUMPFILE_MARKER_GUEST_PATH,
)
from tests.support.customize_steps import baked_contents, commands, installed, rendered


def test_makedumpfile_marker_step_writes_version_file() -> None:
    (step,) = makedumpfile_version_marker_steps()
    assert isinstance(step, RunCommand)  # runs in the guest, where makedumpfile is
    assert MAKEDUMPFILE_MARKER_GUEST_PATH in step.sh
    assert "makedumpfile -v" in step.sh


def test_drgn_marker_step_writes_version_file() -> None:
    (step,) = drgn_version_marker_steps()
    assert isinstance(step, RunCommand)
    assert DRGN_MARKER_GUEST_PATH in step.sh
    assert "drgn --version" in step.sh


def test_drgn_helper_steps_fail_loud_when_source_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The reviewed kdive-drgn helper is resolved from the source tree; an absent helper file must
    # fail loud with CONFIGURATION_ERROR *before* returning the UploadFile (not deferred to
    # guestfish runtime) rather than ship a guest that cannot introspect (ADR-0220 D2, #724).
    monkeypatch.setattr(_fedora_customize, "drgn_helper_source", lambda: tmp_path / "missing")
    with pytest.raises(CategorizedError) as exc:
        drgn_helper_steps()
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR


def test_faultinject_helper_steps_fail_loud_when_source_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_fedora_customize, "faultinject_helper_source", lambda: tmp_path / "gone")
    with pytest.raises(CategorizedError) as exc:
        faultinject_helper_steps()
    assert exc.value.category is ErrorCategory.CONFIGURATION_ERROR


def _after_targets(unit: str) -> list[str]:
    return [
        target
        for line in unit.splitlines()
        if line.startswith("After=")
        for target in line.removeprefix("After=").split()
    ]


@pytest.mark.parametrize("kdump_unit", ["kdump.service", "kdump-tools.service"])
def test_readiness_unit_ordered_after_the_family_kdump_unit(kdump_unit: str) -> None:
    """The serial ``kdive-ready`` signal must not fire before kdump finishes arming (#817, #824).

    On a crash-capture image the family's kdump unit (``WantedBy=multi-user.target``) builds the
    capture initramfs and ``kexec -p``-loads it; the readiness unit is also
    ``WantedBy=multi-user.target``, so without an ordering edge the serial ``kdive-ready`` signal
    can race ahead of kdump arming. A ``force_crash`` on a System that reported ``ready`` before
    kdump armed then captures nothing (an empty ``/var/crash`` — not even a ``vmcore-incomplete``).
    Ordering the readiness unit ``After=<kdump-unit>`` makes ``ready`` mean "kdump finished its
    arming attempt". The unit name is family-parameterized (``rhel`` → ``kdump.service``, ``debian``
    → ``kdump-tools.service``) so the edge always names the real unit; ``After=`` against an absent
    unit is a no-op, so a non-kdump (build) image is unaffected (#824).
    """
    after_targets = _after_targets(readiness_unit(kdump_unit, "ttyS0"))
    assert kdump_unit in after_targets, (
        f"kdive-ready must be ordered After={kdump_unit} so the serial readiness signal cannot "
        "precede kdump arming (#817 race); a wrong/absent unit name silently reopens it"
    )
    assert "dev-ttyS0.device" in after_targets, "the serial device ordering is preserved"
    assert "network-online.target" in after_targets, (
        "kdive-ready must be ordered After=network-online.target so `ready` implies the cloud-init "
        "DHCP lease (ADR-0288); else authorize_ssh_key at ready races the lease (live-found)"
    )


def test_readiness_unit_targets_the_arch_console_device() -> None:
    # On pseries there is no ttyS0; the serial console is hvc0. The unit must order after
    # dev-hvc0.device and write the marker to /dev/hvc0 or the marker never reaches the host log.
    unit = readiness_unit("kdump.service", "hvc0")
    assert "dev-hvc0.device" in _after_targets(unit)
    assert "> /dev/hvc0" in unit
    assert "ttyS0" not in unit


@pytest.mark.parametrize("console_device", ["ttyS0", "hvc0"])
def test_readiness_unit_writes_the_marker_line_in_one_write(console_device: str) -> None:
    # #2907: the serial getty writes escape sequences to the same device, so the marker must go out
    # as one write that starts a fresh line; a split write leaves a gap for the getty's bytes.
    # A SOCK_SEQPACKET socket keeps each write(2) as its own packet, so a split is observable.
    unit = readiness_unit("kdump.service", console_device)
    exec_start = next(line for line in unit.splitlines() if line.startswith("ExecStart="))
    shell, flag, script = shlex.split(exec_start.removeprefix("ExecStart="))
    assert (shell, flag) == ("/bin/sh", "-c")
    redirect = f" > /dev/{console_device}"
    assert script.endswith(redirect)
    reader, writer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with reader, writer:
        subprocess.run(  # noqa: S603 - fixed argv from the rendered unit
            [shell, flag, script.removesuffix(redirect)],
            stdout=writer.fileno(),
            check=True,
            timeout=10,
        )
        writer.close()
        writes = list(iter(lambda: reader.recv(4096), b""))
    assert writes == [b"\nkdive-ready\n"]


def _ci_ctx(tmp_path: Path, *, is_cloud_image: bool) -> CustomizeContext:
    return CustomizeContext(
        kind="debug",
        packages=("openssh-server",),
        readiness_unit_path=tmp_path / "u.service",
        is_cloud_image=is_cloud_image,
        distro="fedora",
        version="44",
        fadump_capture=False,
        rtas_hotplug=False,
    )


def _ci_steps(tmp_path: Path, *, is_cloud_image: bool) -> list[Step]:
    return cloud_init_first_boot_steps(_ci_ctx(tmp_path, is_cloud_image=is_cloud_image))


@pytest.mark.parametrize("is_cloud_image", [False, True])
@pytest.mark.parametrize("existing_config_dir", [False, True])
def test_cloud_init_files_stage_before_package_install(
    tmp_path: Path, is_cloud_image: bool, existing_config_dir: bool
) -> None:
    guest = tmp_path / "guest"
    (guest / "etc").mkdir(parents=True)
    if existing_config_dir:
        (guest / "etc/cloud/cloud.cfg.d").mkdir(parents=True)
    for step in _ci_steps(tmp_path, is_cloud_image=is_cloud_image):
        match step:
            case Mkdir(path):
                (guest / path.lstrip("/")).mkdir(parents=True, exist_ok=True)
            case StageFile(path, content) | WriteFile(path, content):
                (guest / path.lstrip("/")).write_text(content)
    assert (guest / KDIVE_CLOUD_CFG_PATH.lstrip("/")).read_text() == (
        _fedora_customize.KDIVE_CLOUD_CFG_CONTENT
    )


def test_cloud_init_helper_writes_authoritative_cfg(tmp_path: Path) -> None:
    cfg = baked_contents(_ci_steps(tmp_path, is_cloud_image=True))[KDIVE_CLOUD_CFG_PATH]
    assert "datasource_list: [ NoCloud ]" in cfg
    assert "disable_root: false" in cfg
    assert "dhcp4: true" in cfg and 'match: { name: "e*" }' in cfg
    assert 'mode: "off"' in cfg  # quoted so YAML does not read it as boolean false
    # growpart stays off (no partition table, ADR-0030); resize_rootfs is on so cloud-init
    # grows the whole-disk ext4 to fill an overlay sized at provision (ADR-0312, #985).
    assert "resize_rootfs: true" in cfg


def test_cloud_init_helper_writes_nocloud_seed(tmp_path: Path) -> None:
    steps = _ci_steps(tmp_path, is_cloud_image=True)
    contents = baked_contents(steps)
    assert contents[f"{NOCLOUD_SEED_DIR}/meta-data"].startswith("instance-id:")
    assert contents[f"{NOCLOUD_SEED_DIR}/user-data"].startswith("#cloud-config")
    assert Mkdir(NOCLOUD_SEED_DIR) in steps


def test_nocloud_user_data_parses_to_a_mapping_not_none(tmp_path: Path) -> None:
    """The baked NoCloud user-data must yaml-parse to a mapping, never None (#1152, ADR-0288).

    cloud-init 24.4's ``_should_wait_via_user_data`` does ``"write_files" in yaml.safe_load(ud)``
    with no None guard. A bare ``#cloud-config\\n`` parses to None and crashes init-local on EL9
    (``argument of type 'NoneType' is not iterable``) → no network → the customization boot's
    dnf never reaches a mirror. This reproduces that guard so a regression to an empty body fails.
    """
    user_data = baked_contents(_ci_steps(tmp_path, is_cloud_image=True))[
        f"{NOCLOUD_SEED_DIR}/user-data"
    ]
    parsed = yaml.safe_load(user_data)
    assert isinstance(parsed, dict), parsed
    assert "write_files" not in parsed  # the exact check cloud-init 24.4 performs unguarded


def test_cloud_init_helper_undisables_and_seeds_machine_id(tmp_path: Path) -> None:
    # ADR-0288: the helper undoes any cloud-init disable and seeds machine-id, but does NOT
    # `systemctl enable` named units — the vendor base ships them enabled and unit names vary
    # across cloud-init versions (24.x renamed cloud-init.service). Enumerating names is fragile.
    steps = _ci_steps(tmp_path, is_cloud_image=True)
    assert "rm -f /etc/cloud/cloud-init.disabled" in commands(steps)  # harmless if absent
    assert WriteFile("/etc/machine-id", SEED_MACHINE_ID) in steps  # seeded on every image now
    text = rendered(steps)
    assert "systemctl enable cloud-init" not in text  # no fragile unit-name enumeration
    assert "systemctl unmask cloud-init" not in text


def test_cloud_init_helper_installs_cloud_init_only_on_non_cloud_base(tmp_path: Path) -> None:
    cloud = installed(_ci_steps(tmp_path, is_cloud_image=True))
    scratch = installed(_ci_steps(tmp_path, is_cloud_image=False))
    assert "cloud-init" not in cloud  # ships cloud-init already
    assert "cloud-init" in scratch  # virt-builder base needs it installed


@pytest.mark.parametrize("hint", ["selected", "vmlinuz-selected", "selected; touch injected"])
@pytest.mark.parametrize(
    "failure", ["", "running", "core", "wrong-core", "inventory", "test", "erase", "no-old"]
)
def test_retained_kernel_transaction(
    tmp_path: Path, hint: str, failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    keep = hint.removeprefix("vmlinuz-")
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("KEEP", keep)
    monkeypatch.setenv("FAILURE", failure)
    monkeypatch.setenv("RPM_LOG", str(tmp_path / "rpm.log"))
    uname = tmp_path / "uname"
    uname.write_text(
        '#!/bin/sh\nif [ "$FAILURE" = running ]; then echo other; else echo "$KEEP"; fi\n'
    )
    uname.chmod(0o755)
    rpm = tmp_path / "rpm"
    rpm.write_text("""#!/bin/sh
case "$1" in
-q)
    [ "$FAILURE" != core ] || exit 13
    if [ "$FAILURE" = wrong-core ]; then echo other; else printf '%s' "$KEEP"; fi ;;
-qa)
    [ "$FAILURE" != inventory ] || exit 14
    printf 'kernel-core\\t%s\\tselected-core\\n' "$KEEP"
    printf 'unrelated\\told\\tunrelated-package\\n'
    if [ "$FAILURE" != no-old ]; then
        for name in kernel kernel-core kernel-modules-core kernel-modules kernel-modules-extra; do
            printf '%s\\told\\t%s-old\\n' "$name" "$name"
        done
    fi ;;
--erase)
    printf '%s\\n' "$@" >> "$RPM_LOG"
    if [ "$2" = --test ]; then
        [ "$FAILURE" != test ] || exit 15
    else
        [ "$FAILURE" != erase ] || exit 16
    fi ;;
*) exit 99 ;;
esac
""")
    rpm.chmod(0o755)
    result = subprocess.run(
        ["/bin/sh", "-ec", _fedora_customize.retained_kernel_step(hint).sh],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) == (failure in ("", "no-old")), result.stderr
    assert not (tmp_path / "injected").exists()
    log = tmp_path / "rpm.log"
    if failure in ("running", "core", "wrong-core", "inventory", "no-old"):
        assert not log.exists()
    else:
        transaction = [
            "kernel-old",
            "kernel-core-old",
            "kernel-modules-core-old",
            "kernel-modules-old",
            "kernel-modules-extra-old",
        ]
        expected = ["--erase", "--test", *transaction]
        if failure != "test":
            expected += ["--erase", *transaction]
        assert log.read_text().splitlines() == expected
