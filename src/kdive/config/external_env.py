"""Curated catalog of non-registry ``KDIVE_*`` environment variables.

The runtime settings the processes read flow through the config registry
(:func:`kdive.config.all_settings`) and are auto-documented by
``scripts/generate/gen_config_reference.py``. A second class of ``KDIVE_*`` variables is read
**outside** the registry — by the gated test suites, operator setup/live-stack shell scripts,
in-guest capture/install helpers, and the image/wheel build. Those cannot go through
``kdive.config`` (a
bash helper has no Python import; a build arg is not a process setting), so they are catalogued
here by hand.

This module is the single source of truth for that second class. The config-reference generator
renders it into a second section of ``docs/guide/reference/config.md``, and
``scripts/guards/check_env_documented.py`` treats every name here as documented — so a new
non-registry variable fails CI until it is added.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

EnvScope = Literal["test", "script", "guest", "build"]


@dataclass(frozen=True, slots=True)
class ExternalEnvVar:
    """A ``KDIVE_*`` variable read outside the config registry.

    Attributes:
        name: The environment variable name (``KDIVE_...``).
        scope: Where it is read — ``test`` (gated suites), ``script`` (operator shell scripts),
            ``guest`` (in-guest capture/install helpers), or ``build`` (image/wheel provenance
            inputs consumed at build time).
        default: The fallback when unset, or ``None`` when unset means "skip / required".
        help: One line describing what reads it and what it controls.
    """

    name: str
    scope: EnvScope
    default: str | None
    help: str


EXTERNAL_ENV_VARS: tuple[ExternalEnvVar, ...] = (
    # --- test-only (gated suites) ---------------------------------------------------------
    ExternalEnvVar(
        "KDIVE_FIXTURE_ROOT",
        "test",
        None,
        "Parent directory containing verified longterm and stable kernel fixture outputs. "
        "Required when selecting the pinned-kernel live upload proof; unset fails the proof.",
    ),
    ExternalEnvVar(
        "KDIVE_FIXTURE_EVIDENCE",
        "test",
        None,
        "Private output directory; each upload case creates a new baseline subdirectory. "
        "Required when selecting the pinned-kernel live upload proof; unset fails the proof.",
    ),
    ExternalEnvVar(
        "KDIVE_FIXTURE_CANDIDATE",
        "test",
        None,
        "Full commit SHA required to match the clean test checkout and deployed server. "
        "Required when selecting the pinned-kernel live upload proof; unset fails the proof.",
    ),
    ExternalEnvVar(
        "KDIVE_FIXTURE_HEALTH_URL",
        "test",
        None,
        "Candidate server readiness URL used to verify its revision before and after upload. "
        "Required when selecting the pinned-kernel live upload proof; unset fails the proof.",
    ),
    ExternalEnvVar(
        "KDIVE_FIXTURE_DATABASE_URL",
        "test",
        None,
        "Database DSN with read access to verify persisted build state and artifact references. "
        "Required when selecting the pinned-kernel live upload proof; unset fails the proof.",
    ),
    ExternalEnvVar(
        "KDIVE_TEARDOWN_REPLAY_FIXTURE",
        "test",
        None,
        "Directory shared with the disposable Compose worker for the ordinary teardown "
        "replay proof. Setting it opts in to the live_stack test; leave it unset to skip.",
    ),
    ExternalEnvVar(
        "KDIVE_GUEST_IMAGE",
        "test",
        None,
        "Path to the operator-built local-libvirt guest rootfs qcow2 the live_stack spine boots; "
        "unset → the live_stack suite skips.",
    ),
    ExternalEnvVar(
        "KDIVE_PROOF_OBSERVER_IDENTITY",
        "test",
        None,
        "Owner-only private key file for the live-script proof fixture's fixed observation "
        "account. The restoration case requires this path on the worker host.",
    ),
    ExternalEnvVar(
        "KDIVE_PROOF_OBSERVER_HOST_PUBKEY",
        "test",
        None,
        "Trusted Ed25519 host public key file from the inspected live-script proof guest. "
        "The restoration case requires this pin before connecting to the owned System.",
    ),
    ExternalEnvVar(
        "KDIVE_KERNEL_SRC",
        "test",
        "~/src/linux when that directory exists",
        "Built kernel tree the live proofs, `scripts/live-vm/preflight-env.sh`, and "
        "`scripts/operations/live_debug_build.py` read; `scripts/live-stack/env.sh` supplies the "
        "default. Workers never read it (ADR-0316).",
    ),
    ExternalEnvVar(
        "KDIVE_GUEST_IMAGE_DEBIAN",
        "test",
        None,
        "Path to a debian-family *-kdive-ready qcow2 for the per-family SSH-reachability "
        "live_stack test (#956, ADR-0294); unset → the debian parameter of that test skips.",
    ),
    ExternalEnvVar(
        "KDIVE_GUEST_IMAGE_RHEL",
        "test",
        None,
        "Path to a rhel-family (rocky/centos/fedora) *-kdive-ready qcow2 for the per-family "
        "SSH-reachability live_stack test (#956, ADR-0294); unset → the rhel parameter skips.",
    ),
    ExternalEnvVar(
        "KDIVE_GUEST_IMAGE_SUSE_TUMBLEWEED",
        "test",
        None,
        "Path to the openSUSE Tumbleweed *-kdive-ready qcow2 for the SUSE baseline SSH and "
        "v7.0 incomplete-core live_stack proofs (#825); unset → the Tumbleweed parameters skip.",
    ),
    ExternalEnvVar(
        "KDIVE_GUEST_IMAGE_SUSE_LEAP_15_6",
        "test",
        None,
        "Path to the openSUSE Leap 15.6 *-kdive-ready qcow2 for the SUSE baseline SSH and v7.0 "
        "incomplete-core live_stack proofs (#825); unset → the Leap parameters skip.",
    ),
    ExternalEnvVar(
        "KDIVE_GUEST_IMAGE_PPC64LE",
        "test",
        None,
        "Path to a Fedora ppc64le kdive-ready qcow2 for the live TCG boot proof live_stack test "
        "(#1144, epic #1139); unset (or no qemu-system-ppc64) → that test skips.",
    ),
    ExternalEnvVar(
        "KDIVE_MEASUREMENT_OUT",
        "test",
        None,
        "Path the #2318 finalization-measurement driver appends its JSON rows to, one object "
        "per line; unset → rows are printed only.",
    ),
    ExternalEnvVar(
        "KDIVE_MEASUREMENT_STAGE_DIR",
        "test",
        "pytest tmp_path",
        "Directory the #2318 finalization-measurement driver stages `modules_install` and the "
        "combined tar into. A multi-gigabyte bundle stages a module tree of tens of GB, and the "
        "default temp root is commonly tmpfs (RAM-backed) with pytest retaining the last three "
        "runs, so point this at real disk for the large arm.",
    ),
    ExternalEnvVar(
        "KDIVE_MEASUREMENT_TIMEOUT_S",
        "test",
        "1800",
        "Client request timeout the #2318 finalization-measurement driver runs under, so a large "
        "bundle completes and a finalization that would breach the budget is recorded rather "
        "than truncated at it. Distinct from the 300-second supported client budget the "
        "resulting decision is tested against (ADR-0656) -- the read timeout the MCP SDK applies "
        "when the shipped clients pass none -- which is a module constant rather than a knob so "
        "the environment running the proof cannot move the threshold the accepted decision rests "
        "on.",
    ),
    ExternalEnvVar(
        "KDIVE_PPC64LE_BUNDLE",
        "test",
        None,
        "Directory holding kernel.tar.gz (the ADR-0343 combined tar: ELF boot/vmlinuz + "
        "lib/modules/<ver>/) and initrd.img for the #1146 uploaded-bundle boot proof live_stack "
        "test (epic #1139); unset → that test skips.",
    ),
    ExternalEnvVar(
        "KDIVE_PPC64LE_VMCORE",
        "test",
        None,
        "Path to the retained real #1148 ppc64le vmcore for the live_vm drgn-open proof (#1150, "
        "ADR-0348, epic #1139); unset → that test skips (a set-but-missing/mismatched path fails).",
    ),
    ExternalEnvVar(
        "KDIVE_TEST_BUILD_CONFIG",
        "test",
        None,
        "Path or file:// URL to a kernel .config (kdump + debuginfo) for the live_vm real-make "
        "build-id test; unset → that test skips.",
    ),
    ExternalEnvVar(
        "KDIVE_TEST_PG_URL",
        "test",
        None,
        "Postgres server URL (with credentials) the db-test fixtures reuse instead of starting a "
        "per-run container (ADR-0401); unset → one shared testcontainer is started per run. Each "
        "worker creates its own kdive_test_<worker>_<token> database on it.",
    ),
    ExternalEnvVar(
        "KDIVE_TEST_S3_URL",
        "test",
        None,
        "SeaweedFS/S3 endpoint the store-test fixtures reuse instead of starting a per-run "
        "container (ADR-0401); unset → one shared testcontainer is started per run. Each worker "
        "creates its own kdive-test-<worker>-<token> bucket on it.",
    ),
    ExternalEnvVar(
        "KDIVE_TEST_S3_ACCESS_KEY",
        "test",
        "kdive",
        "Access key for the KDIVE_TEST_S3_URL override SeaweedFS/S3 (ADR-0401); defaults to the "
        "just compose-up SeaweedFS account.",
    ),
    ExternalEnvVar(
        "KDIVE_TEST_S3_SECRET_KEY",
        "test",
        "kdive-demo-secret",  # pragma: allowlist secret - local dev default
        "Secret key for the KDIVE_TEST_S3_URL override SeaweedFS/S3 (ADR-0401); defaults to the "
        "just compose-up SeaweedFS account.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_SSH_TARGET",
        "test",
        None,
        "SSH target gating the criterion-5 live_stack tier; unset → the live_stack suite skips.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_LOCAL_AUTHORITY_CONFIG",
        "test",
        None,
        "Path to the owner-only JSON configuration for the installed local-authority native "
        "carrier (#2151). Names an exact installed revision and disposable System; unset skips, "
        "while unsafe configuration or mismatched running builds fails before fixture mutation.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_POWER_AUTHORITY_CONFIG",
        "test",
        None,
        "Path to the owner-only JSON configuration for the installed local-authority native "
        "carrier on a ppc64le (POWER) host (#2152). Names an exact installed revision and "
        "disposable System; unset skips the ppc64le carrier, while an unsafe configuration or "
        "a ppc64le host without /dev/kvm fails before fixture mutation.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_REMOTE_AUTHORITY_CONFIG",
        "test",
        None,
        "Path to the owner-only closed JSON configuration for the installed remote-authority "
        "proof support (#2151); unset leaves the support dormant, while an unsafe configuration "
        "fails before any remote control.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_SYSTEM_ID",
        "test",
        None,
        "System id of a pre-provisioned live VM for the gated local-libvirt install test.",
    ),
    ExternalEnvVar(
        "KDIVE_3097_EXCLUSIVE_QUEUE",
        "test",
        None,
        "Set to `approved` to let the run/system/job service-cell proof (#3097) pause and own an "
        "idle job queue for its queued-install cells; any other value records them as blocked.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_BZIMAGE",
        "test",
        None,
        "Path to the kernel image matching KDIVE_LIVE_VM_VMLINUX for the gated local-libvirt "
        "preserve-crash and debug-stepping proofs; unset → those tests skip.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_ROOTFS",
        "test",
        None,
        "Path to a bootable rootfs qcow2 for the gated live_vm throwaway-domain proofs, "
        "including snapshot/revert/resume and debug stepping; unset → those tests skip.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_REMOTE_ROOTFS",
        "test",
        None,
        "Absolute worker-local path to a bootable qcow2 with qemu-guest-agent for the supplied "
        "ROOTFS live_vm_remote carrier (#1516, ADR-0440); unset → this carrier skips. Requires "
        "KDIVE_LIVE_VM_REMOTE_URI, KDIVE_LIVE_VM_REMOTE_BASE_IMAGE, and "
        "KDIVE_LIVE_VM_REMOTE_GDB_ADDR, but no kernel, initrd, store, or reconciler.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_REMOTE_URI",
        "test",
        None,
        "qemu+tls:// control URI of an operator-provided remote-libvirt host for the "
        "live_vm_remote family (#1424, ADR-0425); the trigger for require_live_vm_remote. Unset → "
        "that family skips; a non-qemu+tls:// URI or one carrying no_verify fails loud (remote "
        "mandates mutual TLS).",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_REMOTE_BASE_IMAGE",
        "test",
        None,
        "Operator-staged base-image volume name the live_vm_remote provision profile feeds into "
        "base_image_volume (#1424, ADR-0425). Required once KDIVE_LIVE_VM_REMOTE_URI is set.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_REMOTE_KERNEL",
        "test",
        None,
        "Readable local kernel image supplied to the live_vm_remote external-boot carrier. "
        "Required once KDIVE_LIVE_VM_REMOTE_URI is set.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_REMOTE_INITRD",
        "test",
        None,
        "Readable local initrd supplied to the live_vm_remote external-boot carrier. Required "
        "once KDIVE_LIVE_VM_REMOTE_URI is set.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_REMOTE_ROOT_DEVICE",
        "test",
        None,
        "Absolute /dev/ root-device path for the live_vm_remote external-boot carrier. Required "
        "once KDIVE_LIVE_VM_REMOTE_URI is set.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_REMOTE_GDB_ADDR",
        "test",
        None,
        "IP-literal GDB listen address for the live_vm_remote external-boot carrier. Required "
        "once KDIVE_LIVE_VM_REMOTE_URI is set.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_REMOTE_RECONCILER",
        "test",
        None,
        "Presence marker for a running reconciler (its metrics endpoint, or 1) that the "
        "live_vm_remote family needs for its reconciler-resident console collector (#1424, "
        "ADR-0425). Presence-checked, not probed. Required once KDIVE_LIVE_VM_REMOTE_URI is set.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_REMOTE_SSH",
        "test",
        None,
        "Noninteractive SSH destination for the live_vm_remote AppArmor proof (#2236, ADR-0597). "
        "It must identify the same host as KDIVE_LIVE_VM_REMOTE_URI and permit passwordless sudo "
        "for the fixed test script. Unset means that carrier skips.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_VMCORE",
        "test",
        None,
        "Path to a real captured vmcore for the live_vm crash(8) postmortem test (#816); "
        "paired with KDIVE_LIVE_VM_VMLINUX. Unset → that test skips.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_VMLINUX",
        "test",
        None,
        "Path to the vmlinux debuginfo matching KDIVE_LIVE_VM_BZIMAGE for the gated gdb-MI "
        "debug proofs and, when KDIVE_LIVE_VM_VMCORE is set, matching that vmcore for the "
        "crash(8) postmortem proof. Unset → those tests skip.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_GDBMI_MODULE_KO",
        "test",
        None,
        "Path to a loaded module .ko for the optional gated gdb-MI module-symbol load smoke. "
        "Unset → that portion of the test skips.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_VM_GDBMI_MODULE_NAME",
        "test",
        None,
        "Loaded module name matching KDIVE_LIVE_VM_GDBMI_MODULE_KO for the optional gated "
        "gdb-MI module-symbol load smoke. Defaults to the .ko path stem.",
    ),
    ExternalEnvVar(
        "KDIVE_REQUIRE_DOCKER",
        "test",
        "0",
        "Set to 1 to fail (not skip) the disposable-Postgres/SeaweedFS fixtures when Docker is "
        "absent.",
    ),
    ExternalEnvVar(
        "KDIVE_RUN_COMPOSE_LIFECYCLE_PROOF",
        "test",
        None,
        "Presence gate for the isolated executable Compose worker-lifecycle proof; the dedicated "
        "just recipe sets it to 1 and treats unavailable Docker as a failure.",
    ),
    ExternalEnvVar(
        "KDIVE_RUN_COMPOSE_VOLUME_PROOF",
        "test",
        None,
        "Presence gate for the isolated executable proof that a plain Compose down preserves "
        "the named data volumes; the dedicated just recipe sets it to 1 and treats unavailable "
        "Docker as a failure.",
    ),
    ExternalEnvVar(
        "KDIVE_RUN_SYSTEMD_WORKER_PROOF",
        "test",
        None,
        "Presence gate for the real-host systemd worker proof (tests/live_vm/"
        "test_systemd_worker_lifecycle.py); the hosted live.yml proof step sets it to 1 after "
        "installing the fixed lifecycle contract. Must be exactly 1 when present.",
    ),
    ExternalEnvVar(
        "KDIVE_IMAGE",
        "test",
        None,
        "Container image ref under test for the image smoke test; unset → the smoke test skips.",
    ),
    ExternalEnvVar(
        "KDIVE_OIDC_IMAGE",
        "test",
        None,
        "docker-compose oidc override: set to the published GHCR mirror digest to PULL it "
        "(ADR-0358); unset → compose builds deploy/mock-oidc locally as kdive-mock-oidc:dev.",
    ),
    ExternalEnvVar(
        "KDIVE_STACK_BASE_URL",
        "test",
        None,
        "Base URL of a running kdive server for the live_stack HTTP tier; unset → that tier skips.",
    ),
    ExternalEnvVar(
        "KDIVE_STACK_SKEW_POLICY",
        "test",
        None,
        "How hard the live_stack version-skew preflight bites (ADR-0482): 'off' (do not probe), "
        "'warn' (never skip), 'strict' (skip on anything but a fresh stack); unset → the default "
        "table, where only stale_restart skips.",
    ),
    ExternalEnvVar(
        "KDIVE_ARTIFACT_DIR",
        "test",
        None,
        "Directory the live_stack spine writes run artifacts to (default: an out-of-tree "
        "temp dir).",
    ),
    ExternalEnvVar(
        "KDIVE_PROVISION_EVIDENCE_TARGET",
        "test",
        None,
        "Workflow-temporary mode-0600 path where the hosted ppc64le proof writes its exact "
        "provision job/System pair for bounded post-proof queue diagnostics; unset disables "
        "publication.",
    ),
    ExternalEnvVar(
        "KDIVE_OIDC_CLIENT_ID",
        "test",
        "kdive-test",
        "OIDC client id the live_stack harness presents to the mock issuer.",
    ),
    ExternalEnvVar(
        "KDIVE_SEAM_DOMAIN",
        "test",
        None,
        "libvirt domain name for the in-target guest-agent seam live test.",
    ),
    ExternalEnvVar(
        "KDIVE_SEAM_URI",
        "test",
        None,
        "libvirt connection URI for the in-target guest-agent seam live test.",
    ),
    ExternalEnvVar(
        "KDIVE_REMOTE_BASE_IMAGE_VOLUME",
        "test",
        None,
        "Name of the prebuilt remote-libvirt base-image storage volume for the remote live_stack "
        "test; unset → that test skips.",
    ),
    ExternalEnvVar(
        "KDIVE_SSH_PARITY_DOMAIN",
        "test",
        None,
        "Running, agent-ready remote-libvirt domain name for the SSH-parity bootstrap-key "
        "injection live test (#966); unset → that test skips.",
    ),
    ExternalEnvVar(
        "KDIVE_SSH_PARITY_URI",
        "test",
        None,
        "libvirt qemu+tls connection URI for the SSH-parity injection live test (#966).",
    ),
    ExternalEnvVar(
        "KDIVE_EL9_REACHABILITY_DOMAIN",
        "test",
        None,
        "Running, agent-ready EL9/RHEL-family remote-libvirt domain name for the host-model CPU "
        "reachability live test (#975, ADR-0297); unset → that test skips.",
    ),
    ExternalEnvVar(
        "KDIVE_EL9_REACHABILITY_URI",
        "test",
        None,
        "libvirt qemu+tls connection URI for the EL9 host-model CPU reachability live test "
        "(#975, ADR-0297).",
    ),
    # --- operator shell scripts -----------------------------------------------------------
    ExternalEnvVar(
        "KDIVE_WORKER_INCARNATION_NONCE",
        "script",
        None,
        "Ephemeral 128-bit nonce generated by the reference Compose lifecycle gate and passed "
        "only to the never-started managed worker create; operators do not set it manually.",
    ),
    ExternalEnvVar(
        "KDIVE_APT_TIMEOUT_S",
        "script",
        "60",
        "Positive whole-second wall-clock bound for each `apt-get install` in "
        "scripts/apt-install.sh; `apt-get update` is capped at 60s independently. Raised by "
        "live.yml for its larger host-dep set (ADR-0566, #1978).",
    ),
    # live-vm guest-image stores (#1292, ADR-0388): scripts/live-vm/{warm-store,stage-tcg-images}.sh
    ExternalEnvVar(
        "KDIVE_WARM_STORE_DIR",
        "script",
        "/var/lib/kdive/warm-store",
        "Persistent warm-store directory `warm-store.sh` refreshes (rootfs + kernel + matching "
        "debuginfo); the `live_vm_host` Ansible role owns it.",
    ),
    ExternalEnvVar(
        "KDIVE_WARM_STORE_TARGET_NVR",
        "script",
        None,
        "Supplied pinned guest-kernel NVR (operator/CI computes it from the base image; no live "
        "distro query). Unset → the script dies. Warm reuse also requires the selected catalog "
        "row, clean builder commit, provenance, and artifact digests to match; the NVR alone "
        "does not establish freshness.",
    ),
    ExternalEnvVar(
        "KDIVE_WARM_STORE_IMAGE",
        "script",
        None,
        "Catalog rootfs image `warm-store.sh` passes to `python -m kdive build-fs`. Unset → the "
        "script dies.",
    ),
    ExternalEnvVar(
        "KDIVE_WARM_STORE_FORCE",
        "script",
        "0",
        "When `1`, `warm-store.sh` skips manifest-verified warm reuse and rebuilds, for example "
        "when a distro changes package bytes without changing the pinned NVR.",
    ),
    ExternalEnvVar(
        "KDIVE_TCG_STAGE_DIR",
        "script",
        "/mnt/kdive-tcg",
        "Hosted-runner `/mnt` scratch directory `stage-tcg-images.sh` stages the ephemeral ppc64le "
        "TCG image set into.",
    ),
    ExternalEnvVar(
        "KDIVE_TCG_IMAGE",
        "script",
        None,
        "ppc64le catalog rootfs image `stage-tcg-images.sh` passes to `python -m kdive build-fs`. "
        "Unset → the script dies.",
    ),
    ExternalEnvVar(
        "KDIVE_TCG_BUDGET_BYTES",
        "script",
        "7000000000",
        "Enforced `/mnt` disk-budget ceiling for the hosted TCG set (~7 GB): a pre-stage "
        "free-space check for the whole budget and a post-stage staged-set footprint cap, each "
        "failing loud.",
    ),
    ExternalEnvVar(
        "KDIVE_KVM_NODE",
        "script",
        "/dev/kvm",
        "KVM device node probed for hardware virtualization by `check-local-libvirt.sh`, "
        "`check-setup-deps.sh` (for its native-arch advisory line), `preflight-env.sh`, and the "
        "guest-architecture diagnostic, and shared rootfs build-tool budgets, which use one "
        "read+write openability probe because the libguestfs appliance otherwise emulates "
        "(ADR-0648).",
    ),
    ExternalEnvVar(
        "KDIVE_QEMU_LIBEXEC",
        "script",
        "/usr/libexec/qemu-kvm",
        "Off-`PATH` location of the host's own QEMU emulator, resolved by "
        "`check-setup-deps.sh` and `check-local-libvirt.sh` in addition to `PATH`. The RHEL "
        "family ships no `qemu-system-*` package, so a `PATH`-only probe reports a working "
        "Enterprise Linux host as permanently broken (ADR-0641). Native arch only — this binary "
        "is never a foreign-arch emulator.",
    ),
    ExternalEnvVar(
        "KDIVE_HOST_RUNTIME_DIRS",
        "script",
        "/var/lib/kdive/console /var/lib/kdive/pcap /var/lib/kdive/rootfs",
        "Space-separated runtime directories `preflight-env.sh host` asserts are writable. These "
        "paths are hardcoded in the provider (no setting redirects them) and live under "
        "root-owned `/var/lib/kdive`, so a non-root worker needs them pre-created; the default "
        "tracks the constants in `runtime_paths.py` and `lifecycle/storage.py`.",
    ),
    ExternalEnvVar(
        "KDIVE_LANE_WORKSPACE",
        "script",
        None,
        "Existing workspace directory whose filesystem free bytes `preflight-env.sh capacity` "
        "checks. Required for that family; unset or missing → preflight fails. Set it to an "
        "existing workspace and retry. This is a point-in-time admission check, not a disk "
        "reservation.",
    ),
    ExternalEnvVar(
        "KDIVE_LANE_CPUS",
        "script",
        "8",
        "Positive CPU count required by `preflight-env.sh capacity`; available CPUs are checked "
        "at admission only, with no reservation. Invalid or insufficient → preflight fails; "
        "reduce the lane size or choose another host and retry.",
    ),
    ExternalEnvVar(
        "KDIVE_LANE_MEMORY_MIB",
        "script",
        "16384",
        "Positive available-memory requirement in MiB for `preflight-env.sh capacity`; checked "
        "at admission only, with no reservation. Invalid or insufficient → preflight fails; "
        "free memory, reduce the lane size, or choose another host and retry.",
    ),
    ExternalEnvVar(
        "KDIVE_LANE_DISK_BYTES",
        "script",
        "51539607552",
        "Positive free-space requirement in bytes on KDIVE_LANE_WORKSPACE for "
        "`preflight-env.sh capacity`; checked at admission only, with no reservation. Invalid "
        "or insufficient → preflight fails; free space or choose another workspace and retry.",
    ),
    ExternalEnvVar(
        "KDIVE_BOOT_DIR",
        "script",
        "/boot",
        "Boot directory `check-local-libvirt.sh` scans for readable `vmlinuz-*` host kernels "
        "(libguestfs build-fs appliance, ADR-0222).",
    ),
    ExternalEnvVar(
        "KDIVE_LIFECYCLE_PYTHON",
        "script",
        "/opt/kdive-live-worker-lifecycle/.venv/bin/python",
        "Installed lifecycle worker interpreter `check-local-libvirt.sh` probes for `import "
        "guestfs` when it exists: that venv provisions, and baseline-kernel extraction needs the "
        "binding (ADR-0272). Unlike the `KDIVE_PYTHON` probe, a failure here is never downgraded "
        "by `KDIVE_PREFLIGHT_KDUMP`.",
    ),
    ExternalEnvVar(
        "KDIVE_EFFECTIVE_UID",
        "script",
        "$EUID",
        "Effective uid `check-local-libvirt.sh` uses for its non-root-worker readability advisory "
        "(ADR-0223); overrides `$EUID` so the gate is testable independent of the runner's uid.",
    ),
    ExternalEnvVar(
        "KDIVE_REMOTE_SSH_PORT",
        "script",
        "22",
        "SSH port `check-remote-libvirt.sh` connects on.",
    ),
    ExternalEnvVar(
        "KDIVE_REMOTE_PKI_DIR",
        "script",
        "/etc/pki/libvirt",
        "TLS PKI directory `check-remote-libvirt.sh` validates.",
    ),
    ExternalEnvVar(
        "KDIVE_GUEST_HELPERS_DIR",
        "script",
        "deploy/remote-libvirt-guest-helpers",
        "Guest-helper source directory `check-remote-libvirt.sh` inspects.",
    ),
    ExternalEnvVar(
        "KDIVE_OS_RELEASE",
        "script",
        "/etc/os-release",
        "os-release file `check-setup-deps.sh` reads to detect the host distro.",
    ),
    ExternalEnvVar(
        "KDIVE_GITLEAKS",
        "script",
        "gitleaks",
        "gitleaks binary `check-pr-body.sh` runs for its credential-pattern pass (the "
        "pr-body-scan workflow points this at the release archive it unpacks, and the tests "
        "point it at a stub).",
    ),
    ExternalEnvVar(
        "KDIVE_GUESTFS_SYS_SITE",
        "script",
        "/usr/lib/python3/dist-packages",
        "System dir `check-setup-deps.sh` looks in for the libguestfs binding (guestfs.py) when "
        "deciding its three-state guestfs remedy and performing the venv symlink (ADR-0393).",
    ),
    ExternalEnvVar(
        "KDIVE_SYSTEM_PY_MINOR",
        "script",
        "$(python3 --version)",
        "System Python `X.Y` minor `check-setup-deps.sh` compares against the venv's for the "
        "libguestfs ABI check before symlinking the binding (ADR-0393).",
    ),
    ExternalEnvVar(
        "KDIVE_KERNEL_REPO",
        "script",
        "https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git",
        "Kernel git remote `fetch-kernel-tree.sh` clones.",
    ),
    ExternalEnvVar(
        "KDIVE_KERNEL_REF",
        "script",
        "v6.9",
        "Kernel ref (tag/branch/sha) `fetch-kernel-tree.sh` checks out.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_SSH_PORT",
        "script",
        "22",
        "SSH port `check-ssh-reachable.sh` probes.",
    ),
    ExternalEnvVar(
        "KDIVE_STACK_LOG_DIR",
        "script",
        "<repo>/.live-stack-logs",
        "Log directory for the server/reconciler daemons `scripts/live-stack/lib.sh` starts; "
        "`examples/local-libvirt/env.sh` overrides the default to an XDG state path.",
    ),
    ExternalEnvVar(
        "KDIVE_DEMO_WORKSPACE",
        "script",
        "same as KDIVE_KERNEL_SRC",
        "Directory `examples/local-libvirt/demo-up.sh` installs `.mcp.json` into; kept "
        "independent of `KDIVE_KERNEL_SRC` so a demo bring-up cannot add files to a tree a live "
        "proof is also using as its kernel fixture (#2760).",
    ),
    ExternalEnvVar(
        "KDIVE_ROOTFS_DIR",
        "script",
        "/var/lib/kdive/rootfs",
        "Per-System qcow2 overlay directory for the local-libvirt provider; `scripts/live-stack/"
        "lib.sh` reads this to locate and create guest disk overlays.",
    ),
    ExternalEnvVar(
        "KDIVE_SKIP_OBS",
        "script",
        "0",
        "When set to 1, `scripts/live-stack/stack-services.sh` skips the prometheus/grafana "
        "observability tier; the essential backend services (postgres, seaweedfs, oidc) still "
        "start.",
    ),
    ExternalEnvVar(
        "KDIVE_WORKER_COUNT",
        "script",
        "1",
        "How many fixed lifecycle-worker slots `scripts/live-stack/worker-lifecycle.sh` starts "
        "(live-stack bring-up forwards it to the witness). A worker runs one job at a time, so "
        "this is the local stack's job-concurrency knob. Values above 8 are refused before a "
        "lifecycle request is sent (`MAX_WORKER_COUNT` in `scripts/live-stack/lib.sh`).",
    ),
    ExternalEnvVar(
        "KDIVE_ACCEPTED_LANES",
        "script",
        "default,state-fenced",
        "Comma-separated worker lanes `env.sh` passes into each fixed worker lifecycle request. "
        "Must match the process default (`core_settings._DEFAULT_ACCEPTED_LANES`): provision jobs "
        "route to `state-fenced` (ADR-0550/0574), so a narrower host-side default starves them.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_WORKER_OPERATOR_UID",
        "script",
        None,
        "Provisioner-managed numeric uid authorizing the sole lifecycle socket operator; the "
        "root service refuses requests when it is absent or invalid.",
    ),
    ExternalEnvVar(
        "KDIVE_LIVE_WORKER_STATE_ROOT",
        "script",
        "/var/lib/kdive/live-workers",
        "Root-owned fixed-slot state directory used by the lifecycle service and worker gate.",
    ),
    ExternalEnvVar(
        "KDIVE_WORKER_PYTHON",
        "script",
        "/opt/kdive-live-worker-lifecycle/.venv/bin/python",
        "Lifecycle-generated handoff naming the installed Python executable that the worker gate "
        "executes; operators do not set it directly.",
    ),
    ExternalEnvVar(
        "KDIVE_LIFECYCLE_EXPECTED_SLOTS",
        "script",
        None,
        "Internal status-check count set by live-stack bring-up after start; unset omits the "
        "started-slot count assertion.",
    ),
    ExternalEnvVar(
        "KDIVE_LIFECYCLE_OPERATION",
        "script",
        None,
        "Internal request-construction handoff derived from the worker-lifecycle.sh command; "
        "operators use start, status, stop, diagnostics, or recover arguments instead.",
    ),
    ExternalEnvVar(
        "KDIVE_LIFECYCLE_COUNT",
        "script",
        None,
        "Internal request-construction handoff carrying start's validated slot count; it is empty "
        "for non-start operations.",
    ),
    ExternalEnvVar(
        "KDIVE_LIFECYCLE_LIBVIRT_URI",
        "script",
        None,
        "Internal request-construction handoff carrying the validated published session URI on "
        "start; it is empty for non-start operations.",
    ),
    ExternalEnvVar(
        "KDIVE_EXPECTED_SLOTS",
        "script",
        None,
        "Internal status-response assertion handoff copied from KDIVE_LIFECYCLE_EXPECTED_SLOTS; "
        "unset or empty disables the assertion.",
    ),
    ExternalEnvVar(
        "KDIVE_PREFLIGHT_KDUMP",
        "script",
        "required",
        "How `scripts/operations/check-local-libvirt.sh` treats the kdump-only libguestfs/drgn "
        "binding check: `required` fails the preflight, `optional` reports a warning. "
        "`examples/local-libvirt/demo-up.sh` defaults it to `optional`; CI and onboarding keep the "
        "hard gate.",
    ),
    ExternalEnvVar(
        "KDIVE_BUILD_IMAGE_WORKSPACE",
        "script",
        "~/.local/share/kdive/build/images",
        "Scratch workspace `examples/local-libvirt/build-image.sh` passes to `build-fs` "
        "(`--workspace`); holds the downloaded base image and the customization boot state.",
    ),
    ExternalEnvVar(
        "KDIVE_LOCAL_ROLE_BOOTSTRAP",
        "script",
        "1",
        "Whether the local Compose reference provisions its fixed development-only runtime login "
        "members after migration; set to 0 only with externally provisioned role DSNs.",
    ),
    ExternalEnvVar(
        "KDIVE_SERVER_DATABASE_URL",
        "script",
        "local Compose server-member DSN",
        "Database login DSN supplied only to the host server process (and the Compose reference "
        "server service); external deployments override the local development member.",
    ),
    ExternalEnvVar(
        "KDIVE_RECONCILER_DATABASE_URL",
        "script",
        "local Compose reconciler-member DSN",
        "Database login DSN supplied only to the host reconciler process (and the Compose "
        "reference reconciler service); external deployments override the local development "
        "member.",
    ),
    ExternalEnvVar(
        "KDIVE_HARNESS_DATABASE_URL",
        "script",
        "local Compose harness DSN",
        "Least-privilege login DSN for the live-tier harness (ADR-0769): live_stack cells and the "
        "installed authority carriers take it as KDIVE_DATABASE_URL. The local role bootstrap "
        "creates the login; no runtime process receives it.",
    ),
    # Host-published ports for the compose backends. Each is read by BOTH `docker-compose.yml`
    # (the publish side) and `scripts/live-stack/env.sh` (the client-facing DSN/endpoint), so an
    # override relocates the host mapping and the URL that reaches it together. Container-internal
    # ports never change; only the host mapping does.
    ExternalEnvVar(
        "KDIVE_POSTGRES_PORT",
        "script",
        "5432",
        "Host port the compose `postgres` service publishes; `scripts/live-stack/env.sh` folds it "
        "into the default role database DSNs (#1929). Accepts `PORT` or `ADDR:PORT`; a loopback "
        "or wildcard address keeps `localhost` in the derived URL.",
    ),
    ExternalEnvVar(
        "KDIVE_SEAWEEDFS_IMAGE",
        "script",
        "kdive-seaweedfs:dev",
        "Image tag for the Compose seaweedfs service built from the bundled source. The isolated "
        "volume-persistence proof ignores inherited overrides and uses its own invocation tag.",
    ),
    ExternalEnvVar(
        "KDIVE_SEAWEEDFS_PORT",
        "script",
        "8333",
        "Host port the compose `seaweedfs` S3 API publishes; `scripts/live-stack/env.sh` folds "
        "it into the default `KDIVE_S3_ENDPOINT_URL`. Accepts `PORT` or `ADDR:PORT`; a loopback "
        "or wildcard address keeps `localhost` in the derived URL.",
    ),
    ExternalEnvVar(
        "KDIVE_OIDC_PORT",
        "script",
        "8090",
        "Host port the compose `oidc` mock issuer publishes; `scripts/live-stack/env.sh` folds it "
        "into the default `KDIVE_OIDC_ISSUER` and `KDIVE_OIDC_JWKS_URI`. Accepts `PORT` or "
        "`ADDR:PORT`; a loopback or wildcard address keeps `localhost` in the derived URL.",
    ),
    ExternalEnvVar(
        "KDIVE_PROMETHEUS_PORT",
        "script",
        "9090",
        "Host port the compose `prometheus` service publishes (obs profile); an off-host grafana "
        "points at this port (#1261).",
    ),
    ExternalEnvVar(
        "KDIVE_GRAFANA_PORT",
        "script",
        "3000",
        "Host port the compose `grafana` service publishes (obs profile).",
    ),
    ExternalEnvVar(
        "KDIVE_DEMO_NAMESPACE",
        "script",
        "kdive-demo",
        "Release namespace `demo-token.sh` targets when minting a bundled-demo bearer token.",
    ),
    ExternalEnvVar(
        "KDIVE_DEMO_FULLNAME",
        "script",
        "kdive-kdive",
        "Chart fullname (`<release>-kdive`) `demo-token.sh` uses to address the server/oidc pods.",
    ),
    ExternalEnvVar(
        "KDIVE_DEMO_CONTEXT",
        "script",
        None,
        "kube context `demo-token.sh` uses (unset → the current context).",
    ),
    ExternalEnvVar(
        "KDIVE_PYTHON",
        "script",
        "python3",
        "Python interpreter the setup-*-libvirt.sh scripts invoke (set to the project venv, "
        "e.g. /opt/kdive/.venv/bin/python, when not running inside the venv).",
    ),
    ExternalEnvVar(
        "KDIVE_SETUP_AUDITED",
        "script",
        "0",
        "When 1, setup-local-libvirt.sh onboards via the audited MCP admin tools instead of "
        "seed-project (requires KDIVE_MCP_BASE and a project-admin KDIVE_TOKEN).",
    ),
    ExternalEnvVar(
        "KDIVE_MCP_BASE",
        "script",
        None,
        "Server MCP endpoint (must end in /mcp) the setup-*-libvirt.sh onboarding calls target.",
    ),
    ExternalEnvVar(
        "KDIVE_PROJECT",
        "script",
        "demo",
        "Project the setup-*-libvirt.sh scripts and `scripts/live-stack/onboard.sh` onboard.",
    ),
    ExternalEnvVar(
        "KDIVE_ROLE",
        "script",
        "admin",
        "Role `scripts/live-stack/onboard.sh` writes into the minted token's `roles` claim and "
        "the printed binding contract; a sub-CONTRIBUTOR value warns (allocations.request needs "
        "CONTRIBUTOR+).",
    ),
    ExternalEnvVar(
        "KDIVE_TOKEN_TTL",
        "script",
        "2592000",
        "Lifetime in seconds of the demo token `scripts/live-stack/onboard.sh` and "
        "`examples/local-libvirt/mint-token.sh` mint; default from `scripts/live-stack/env.sh` "
        "(default 30d). Positive integer; the mock issuer enforces no maximum.",
    ),
    ExternalEnvVar(
        "KDIVE_LIMIT_KCU",
        "script",
        "1000000",
        "Budget ceiling (KCU) the setup-*-libvirt.sh scripts set for the project.",
    ),
    ExternalEnvVar(
        "KDIVE_MAX_ALLOC",
        "script",
        "4",
        "max_concurrent_allocations quota the setup-*-libvirt.sh scripts set.",
    ),
    ExternalEnvVar(
        "KDIVE_MAX_SYS",
        "script",
        "4",
        "max_concurrent_systems quota the setup-*-libvirt.sh scripts set.",
    ),
    # --- in-guest capture/install helpers -------------------------------------------------
    ExternalEnvVar(
        "KDIVE_VMCORE_PATH",
        "guest",
        "/var/crash/*/vmcore",
        "Override the vmcore path `kdive-capture-vmcore` reads (default: the kdump-utils path).",
    ),
    ExternalEnvVar(
        "KDIVE_DMESG_CAP_BYTES",
        "guest",
        "1048576",
        "Byte cap on the inline dmesg `kdive-capture-vmcore` emits (default 1 MiB).",
    ),
    ExternalEnvVar(
        "KDIVE_TITLE",
        "guest",
        "kdive",
        "grub menu title the `kdive-install-kernel` helper assigns the kdive boot slot.",
    ),
    # --- build-time provenance inputs (ADR-0370) ------------------------------------------
    ExternalEnvVar(
        "KDIVE_BUILDINFO_COMMIT",
        "build",
        None,
        "Short commit SHA `scripts/stamp-buildinfo.sh` bakes into `_buildinfo.py` when set — the "
        "container build passes it in, having no `.git`; unset → derived from live git (ADR-0370).",
    ),
    ExternalEnvVar(
        "KDIVE_COMMIT",
        "build",
        None,
        "Docker build arg carrying the short commit SHA the image bakes as provenance; passed by "
        "ci.yml and release-image.yml. Empty → the stamp is skipped, image reports X.Y.Z-dev "
        "(ADR-0370).",
    ),
    ExternalEnvVar(
        "KDIVE_RELEASE",
        "build",
        "false",
        "Docker build arg: `true` on a `vX.Y.Z` tag build (image reports X.Y.Z+g<sha>), `false` "
        "otherwise (X.Y.Z-dev+g<sha>) (ADR-0370).",
    ),
)


def external_env_names() -> frozenset[str]:
    """Return the set of documented non-registry ``KDIVE_*`` variable names."""
    return frozenset(var.name for var in EXTERNAL_ENV_VARS)
