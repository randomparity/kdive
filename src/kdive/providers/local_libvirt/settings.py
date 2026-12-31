"""Co-located ``KDIVE_LIBVIRT_*`` settings for the local-libvirt provider (ADR-0087).

A dedicated, dependency-light module (the standard library plus :class:`Setting`, and no
provider import) so aggregating it through the manifest never pulls the ``libvirt``
C-extension into a process that does not use the provider. The provider's readers import
these settings and resolve them via ``kdive.config.get``.

That constraint is why :func:`_private_owned_directory` restates the recovery-root guard
from ``lifecycle/boot/external_boot.py`` instead of importing it; the two are held in step
by ``tests/providers/local_libvirt/test_recovery_root_guard.py``, which opens a directory
this module accepts through the real guard.
"""

from __future__ import annotations

import math
import os
import stat
from pathlib import Path

from kdive.config.registry import Setting

_RT = frozenset({"worker", "reconciler"})

# The ADR-0679 local-libvirt clean-stop polling bound shared with agent-facing tool text.
CLEAN_SHUTDOWN_BASE_S = 60.0

# A round, generous ceiling: no real deployment needs a multiplier this large. Unlike the
# multiplier itself, this constant has no env var binding; raising it if one ever needs to
# is a follow-up code change to this line, not an operator setting (no ADR required) (#2415).
_TCG_MULTIPLIER_CEILING = 1000.0


def _parse_tcg_multiplier(raw: str) -> float:
    """Parse the TCG deadline multiplier, rejecting anything outside [1.0, ceiling] (ADR-0341).

    A multiplier < 1 would make a TCG (emulated) deadline *tighter* than the KVM baseline,
    which is never intended; ``1.0`` is the operator opt-out ("do not scale even under TCG").
    ``nan``/``inf`` are not < 1.0, so they must be rejected explicitly, and an unbounded
    multiplier is rejected too (#2415) — both would otherwise pass this check and fail later,
    deep inside a build-tool timeout or boot-poll calculation, as an uncaught
    ``ValueError``/``OverflowError`` instead of a startup ``CONFIGURATION_ERROR``.
    Raises ``ValueError`` so the registry surfaces a ``CONFIGURATION_ERROR``.
    """
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"must be a finite number (got {value})")
    if value < 1.0:
        raise ValueError(f"must be >= 1.0 (got {value})")
    if value > _TCG_MULTIPLIER_CEILING:
        raise ValueError(f"must be <= {_TCG_MULTIPLIER_CEILING} (got {value})")
    return value


LIBVIRT_URI = Setting(
    name="KDIVE_LIBVIRT_URI",
    parse=str,
    default="qemu:///system",
    group="local-libvirt",
    processes=_RT,
    help="libvirt connection URI for the local host.",
)
LIBVIRT_ALLOCATION_CAP = Setting(
    name="KDIVE_LIBVIRT_ALLOCATION_CAP",
    parse=str,
    default="1",
    group="local-libvirt",
    processes=_RT,
    help="Per-host concurrent-Allocation cap.",
)


def _parse_positive_int(raw: str) -> int:
    """Parse a positive integer, rejecting values <= 0.

    Raises ``ValueError`` so the registry surfaces a ``CONFIGURATION_ERROR``.
    """
    value = int(raw)
    if value <= 0:
        raise ValueError(f"must be > 0 (got {value})")
    return value


def _absolute_runtime_root(raw: str) -> str:
    if "\0" in raw or not Path(raw).is_absolute():
        raise ValueError("must be an absolute path without NUL bytes")
    return raw


LIBVIRT_ROOTFS_ROOT = Setting(
    name="KDIVE_LIBVIRT_ROOTFS_ROOT",
    parse=_absolute_runtime_root,
    default="/var/lib/kdive/rootfs",
    group="local-libvirt",
    processes=_RT | {"server"},
    help=(
        "Fixed local root containing per-System overlays. The server and the reconciler compare a "
        "local guest's root disk with it before they use the guest, so all need the same value."
    ),
)
LIBVIRT_CONSOLE_ROOT = Setting(
    name="KDIVE_LIBVIRT_CONSOLE_ROOT",
    parse=_absolute_runtime_root,
    default="/var/lib/kdive/console",
    group="local-libvirt",
    processes=_RT | {"server"},
    help=(
        "Local root of the console logs, one for each System. The server and the reconciler read "
        "the logs of the worker, to see whether a guest crashed, so all need the same value."
    ),
)


LIBVIRT_TCG_DEADLINE_MULTIPLIER = Setting(
    name="KDIVE_LIBVIRT_TCG_DEADLINE_MULTIPLIER",
    parse=_parse_tcg_multiplier,
    default="10.0",
    group="local-libvirt",
    processes=_RT | {"server"},
    help=(
        "Multiplier applied to every budget that shares one cause — no hardware acceleration "
        "— from two different keys (ADR-0341, ADR-0636, ADR-0637). Boot-readiness deadlines "
        "key off the System's persisted accelerator, because the guest executes under it. "
        "The server snapshots local external-boot readiness and containing recovery deadlines "
        "from this multiplier at request admission (ADR-0684). "
        "Host-side libguestfs appliance budgets — virt-customize and the rootfs build tools — "
        "key off the worker host's KVM, because the appliance is a host-arch VM the worker "
        "boots to edit a disk. KVM is unscaled (1.0); TCG and unknown accelerators scale by "
        "this factor. Must be finite and >= 1.0, capped at "
        f"{_TCG_MULTIPLIER_CEILING}; 1.0 disables scaling. They move together and cannot be "
        "tuned apart. Declared under the local-libvirt group (ADR-0087), but it also governs "
        "remote-libvirt: the rootfs build tools budget it scales runs there too "
        "(providers/shared/build_timeouts.py), so this setting is not local-libvirt-only."
    ),
    suggest=(
        f"set a finite float in [1.0, {_TCG_MULTIPLIER_CEILING}] (default 10.0); "
        "1.0 disables TCG deadline scaling"
    ),
)

LIBVIRT_CUSTOMIZATION_BOOT_WINDOW_S = Setting(
    name="KDIVE_LIBVIRT_CUSTOMIZATION_BOOT_WINDOW_S",
    parse=_parse_positive_int,
    default="1800",
    group="local-libvirt",
    processes=_RT,
    help=(
        "Native-KVM base window (seconds) for the customization boot's completion poll. "
        "30 minutes. Foreign (TCG-emulated) guests scale this by "
        "tcg_deadline_multiplier(accel) (ADR-0341). This is a provisional default absorbing "
        "mirror/network fetch variance; a live-proof measurement will re-pin it."
    ),
    suggest="set an integer number of seconds > 0 (default 1800 = 30 min native-KVM base window)",
)

LIBVIRT_BOOT_WINDOW_S = Setting(
    name="KDIVE_LIBVIRT_BOOT_WINDOW_S",
    parse=_parse_positive_int,
    default="900",
    group="local-libvirt",
    processes=_RT | {"server"},
    help=(
        "Native-KVM base window (seconds) for the regular boot readiness poll — the window "
        "within which the guest must emit the kdive-ready marker after domain start. "
        "Defaults to 900 s (15 min), which accommodates kdump.service arming (the "
        "kdive-ready marker orders After=kdump.service) on slow hosts such as POWER9 and "
        "large first-dracut builds. Foreign (TCG-emulated) guests scale this by "
        "tcg_deadline_multiplier(accel) (ADR-0341). The window is a ceiling, not a fixed "
        "wait — boot returns the instant the marker appears. It also bounds the local-libvirt "
        "provision/reprovision first-boot wait (ADR-0680)."
        " The server also snapshots local external-boot readiness and recovery deadlines "
        "from this base window at request admission (ADR-0684)."
    ),
    suggest="set an integer number of seconds > 0 (default 900 = 15 min native-KVM base window)",
)


def _private_owned_directory(raw: str) -> Path:
    """Resolve an absolute path the local recovery stores will accept as their root.

    Restates the conditions ``_require_private_owned_directory`` enforces on every open
    (``lifecycle/boot/external_boot.py``, ADR-0586): a real directory, mode exactly 0700,
    owned by the running euid. It is restated rather than imported because this module stays
    free of provider imports (see the module docstring), so aggregating it through the
    manifest never pulls the ``libvirt`` C-extension into a process that does not use the
    provider. ``tests/providers/local_libvirt/test_recovery_root_guard.py`` holds the two in
    step by opening a directory this accepts through the real guard.

    Uses ``os.lstat`` so a symlink is judged as itself, matching the stores' ``O_NOFOLLOW``.
    Raises ``ValueError`` so the registry surfaces a ``CONFIGURATION_ERROR``.
    """
    value = Path(raw)
    if not value.is_absolute():
        raise ValueError(f"must be an absolute path (got {raw!r})")
    try:
        entry = os.lstat(value)
    except OSError as exc:
        raise ValueError(f"must be an existing directory ({exc.strerror})") from exc
    if stat.S_ISLNK(entry.st_mode):
        raise ValueError("must be a real directory, not a symlink")
    if not stat.S_ISDIR(entry.st_mode):
        raise ValueError("must be a directory")
    mode = stat.S_IMODE(entry.st_mode)
    if mode != 0o700:
        raise ValueError(f"must be mode 0o700 (owner-only); got {mode:#o}")
    euid = os.geteuid()
    if entry.st_uid != euid:
        raise ValueError(
            f"must be owned by the running user; owned by uid {entry.st_uid}, running as uid {euid}"
        )
    return value


# No default and no required_when. Absence must stay rejectable by name through
# ``Registry.require``, which returns a value only when the setting has no default; and
# leaving the setting never-required keeps the dormant external-boot path off, since
# ``Registry.validate`` would otherwise fail every worker host that has not provisioned a
# root yet. A present value is still validated at startup, because ``validate`` parses every
# declared setting whose name is in the environment.
LIBVIRT_RECOVERY_ROOT = Setting(
    name="KDIVE_LIBVIRT_RECOVERY_ROOT",
    parse=_private_owned_directory,
    group="local-libvirt",
    # Worker only, deliberately not _RT. The five sibling settings are host-uniform values —
    # a libvirt URI, a cap, two second-counts, a multiplier — so the same string is correct
    # in every process. This one is uid-bound: parse requires st_uid == geteuid(), and the
    # roots are 0700 owned by kdive-worker-N. The reconciler runs as User=kdive, so
    # declaring "reconciler" would fail its startup on exactly the hosts that configure this.
    #
    # This set cannot express the whole rule, and that is a property of the registry rather
    # than an oversight: it keys on the COMMAND name, and both the shared
    # kdive-worker.service (User=kdive) and the fixed live-worker gate exec `-m kdive
    # worker`. So "worker" necessarily covers a process that can never own a per-slot root.
    # That is the correct outcome, not a defect: the value genuinely is invalid there, and a
    # loud CONFIGURATION_ERROR at startup beats failing deep inside a first recovery. What
    # keeps it from happening is placement, which `suggest` below states explicitly —
    # per-slot only, never the shared /etc/kdive/kdive.env.
    processes=frozenset({"worker"}),
    help=(
        "Provider-owned root holding one local external-boot recovery point per activation "
        "(ADR-0586), and staging one activation's boot payloads beneath "
        "<system_id>/<run_id>/ — a kernel, an initrd and a module tarball per concurrent "
        "activation — so size it for those, not for JSON evidence alone. Those payload "
        "directories are created on demand and are not reclaimed yet (#2212). Must be an "
        "existing owner-only directory — mode 0700, owned by the "
        "running worker account — which the recovery stores re-check on every open. Two "
        "conditions the stores cannot check for themselves and provisioning must supply: "
        "every ancestor directory of this path must be owned by root or by the worker "
        "account and must not be group- or world-writable, because the per-open checks "
        "constrain only the final component; and the worker process umask must not clear an "
        "owner bit (0700 and 0077 are fine, 0177 is not), because a masked mkdir yields a "
        "directory that fails the mode-0700 check it was just created to satisfy. This is "
        "a PER-SLOT value, not a host-wide one: each fixed live-worker slot has its own "
        "root, so it belongs in that slot's environment and never in the shared "
        "/etc/kdive/kdive.env, where it would fail the startup preflight of every process "
        "that cannot own it. It has no default: an unset root is rejected by name rather "
        "than silently assumed, and leaving it unset keeps the dormant external-boot path "
        "off."
    ),
    suggest=(
        "set an absolute path to an existing mode-0700 directory owned by the worker "
        "account running this process, with every ancestor owned by root or that account "
        "and not group- or world-writable, and with the worker unit's UMask leaving the "
        "owner bits alone (UMask=0077); provisioning creates one per slot under "
        "/var/lib/kdive/live-workers/external-boot-recovery. Set it in the per-slot "
        "worker environment only — placing it in the shared /etc/kdive/kdive.env makes "
        "every worker and reconciler process that cannot own the directory fail at startup"
    ),
)

LIBVIRT_EXTERNAL_BOOT_CAPACITY_BYTES = Setting(
    name="KDIVE_LIBVIRT_EXTERNAL_BOOT_CAPACITY_BYTES",
    parse=_parse_positive_int,
    group="local-libvirt",
    processes=frozenset({"worker"}),
    help="Per-activation external-boot materialization ceiling in bytes (ADR-0602).",
    suggest="set a positive integer byte ceiling provisioned for this worker slot",
)

SETTINGS = [
    LIBVIRT_URI,
    LIBVIRT_ROOTFS_ROOT,
    LIBVIRT_CONSOLE_ROOT,
    LIBVIRT_ALLOCATION_CAP,
    LIBVIRT_TCG_DEADLINE_MULTIPLIER,
    LIBVIRT_CUSTOMIZATION_BOOT_WINDOW_S,
    LIBVIRT_BOOT_WINDOW_S,
    LIBVIRT_RECOVERY_ROOT,
    LIBVIRT_EXTERNAL_BOOT_CAPACITY_BYTES,
]
