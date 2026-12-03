# Preparing artifacts for the build lane

**This is the build lane (ADR-0234): build locally, upload, `runs.complete_build`.**
No operator-staged source tree or build host is needed.

The build lane ingests a kernel you built yourself: `runs.create` with a `build_profile`
records the Run, you upload the artifacts, then `runs.complete_build` finalizes the Run. This
page is the recipe for shaping those artifacts so they pass validation on the first try.

The validator rejects a malformed upload with a precise message, but only **after** the
upload round-trip — so the cost of getting the shape wrong is a wasted upload, not just an
error. Each rule below names the rejection it prevents.

## Reusable pinned qualification fixtures

The external fixture builder selects the exact LTS and stable commits in
[`baselines.toml`](../../fixtures/kernel/baselines.toml) and layers
[the debug config fragment](../../fixtures/kernel/debug.config) on the native architecture's defconfig.
It requires a native Linux host, Git, GCC, make, binutils, bc, Perl, bison, flex, pahole,
and the ELF/OpenSSL development headers. The `libvirt_stack` Ansible role declares these
packages for Debian, Red Hat and SUSE families. Native POWER execution is tracked by
[#2818](https://github.com/randomparity/kdive/issues/2818); this change qualifies x86_64.

Check free disk/RAM and choose `--jobs` for the host. Run builds serially, outside the KDIVE
service. From the repository root, with `fixture_root` set to an absolute private directory:

```bash
for baseline in longterm stable; do
  uv run python scripts/kernel_fixtures.py build \
    --baseline "$baseline" --arch x86_64 --jobs 8 \
    --source "$fixture_root/$baseline-source" --output "$fixture_root/$baseline"
  uv run python scripts/kernel_fixtures.py verify \
    --baseline "$baseline" --arch x86_64 --output "$fixture_root/$baseline"
done
```

An existing source must match the pin and have no tracked changes or untracked source files.
The output must be new and separate from source. A failed build leaves diagnostic output but
no valid manifest; retry with a new output path. The manifest binds source, config, toolchain,
builder commit, GNU build ID and artifact hashes. Keep the source tree too: the existing upload
packager invokes `modules_install` through the output directory's generated Makefile. Verification
checks that Makefile's linkage and the retained source commit/cleanliness before packaging. Retained
vmlinux and modules are unstripped; only the packager's staged module copies are stripped.

For a cold repeat, run the same commands with a different `fixture_root`, which creates fresh
source and output directories. Compare both manifests' source/config/toolchain and artifact
hashes and retain both records. Debug paths are normalized, but mutable package repositories
are not a promise of identical bytes. A changed toolchain/output produces a new fixture identity
requiring upload qualification. Raw logs, package inventories and binaries may contain private
machine paths; keep them private and redact shared reports.

The upload proof uses real HTTP and storage, with unbound Runs and no VM. Prepare an isolated
copy of the [live-stack backends](runbooks/live-stack.md), a candidate host server, and a mock
OIDC issuer. Workers and reconciler are not involved in this upload-only scenario. Configure the
ordinary `KDIVE_STACK_BASE_URL`, `KDIVE_OIDC_*`, `KDIVE_S3_*` and AWS credentials for those services,
then set the test's inputs:

```bash
export KDIVE_FIXTURE_ROOT="$fixture_root"
export KDIVE_FIXTURE_EVIDENCE="$fixture_root/upload-evidence"
export KDIVE_FIXTURE_CANDIDATE="$(git rev-parse HEAD)"
export KDIVE_FIXTURE_HEALTH_URL=http://localhost:9464/readyz
# Read-only evidence access to the isolated test database, not the server's runtime authority:
export KDIVE_FIXTURE_DATABASE_URL="$KDIVE_MIGRATION_DATABASE_URL"
uv run python -m pytest tests/integration/test_kernel_fixtures_live.py -m live_stack -q
```

The evidence directory must be new for each run. Missing inputs, failed prerequisites and unknown
or mismatched server revisions fail the selected tests. Each result records fixture/candidate
identity, terminal build state, stored byte digests and investigation closure. The upload
subdirectory retains the exact submitted bundle, effective config and declarations/completion
result. Both parametrized cases must pass; a skipped test is not proof. Afterward stop the
candidate server and remove only that isolated deployment's backing containers and volumes;
retain fixture/evidence files. Record and verify this teardown before publishing qualification
results. Upload success does not claim boot, module loading or debugger behavior.

## Choosing your kernel config

**The kernel config is yours to choose.** Because you build the kernel locally, you decide
which Kconfig symbols are enabled before you upload — a debug kernel is one you built with the
debug options turned on. The validator constrains only the artifacts' **structure** (bzImage
magic, gzip layout, a `lib/modules` member); it never rejects a build over your `.config`.
For the native POWER live-stack spine, use the
[spine kernel configuration](runbooks/live-testing.md#native-power-spine-kernel-configuration)
before building the tree used as `KDIVE_KERNEL_SRC`.
There is no allowed-config allowlist and no required-symbol gate: enable what the
investigation needs. Two non-blocking exceptions read an uploaded `effective_config`; the RHEL-family
kdump one is described with its symbol set below. The first: if the config does not
carry the symbols needed to mount the root filesystem and boot (`VIRTIO_BLK` for the `/dev/vda`
root device, plus `EXT4_FS`, `XFS_FS` **or** `BTRFS_FS` for the filesystem on it), `runs.complete_build` still
succeeds but returns a `data.missing_boot_config` advisory naming the missing symbols, so a kernel
that cannot boot is not silently accepted. Whether they must be **built in** (`=y`) or may be
modules depends on how your target boots — see the next paragraph. The filesystem half is an
either/or because kdive does not know your guest's root filesystem: local-libvirt provisions a
whole-disk ext4 qcow2, while a remote base image or an agent-uploaded rootfs is commonly XFS
(RHEL-family) or btrfs (Fedora cloud bases).
Build in the one your rootfs actually uses — the advisory only fires when the kernel carries
neither.

`=m` does not satisfy these three on a direct-kernel target. A local-libvirt boot mounts root
before any module can be loaded, so a modular `VIRTIO_BLK` or `EXT4_FS` panics the guest on an
unmountable root — the advisory fires and lists the symbol under
`data.missing_boot_config.built_in_required` as well as in `missing`, which is how you tell "you
do not have this" from "you have this in a form that cannot load in time". That key is omitted
entirely when no missing symbol is modular. Uploading an `initrd` artifact with the build
silences it: there is then an initramfs to load the modules from.

A `disk-image` target is the other way out, and needs nothing from you: it boots through the
guest's own bootloader and builds its initramfs in the guest with dracut, so a modular config
loads its root driver in time and the advisory does not fire. Building the three in is still
correct on both targets — a `remote-libvirt` Run just is not told off for the config a distro
`.config` ships.

Elsewhere in the registry `=m` is accepted — a modular KASAN, ftrace, kcov or BPF symbol is the
feature you asked for. The machine-readable form of this is the `built_in` key on a clause in
`resource://kdive/contracts/external-build`.

**Use the catalog image's config when available.** Check `images.describe.has_kernel_config`,
then call `images.kernel_config(image_id)` to obtain `refs.download_uri` and
`data.default_kernel_version`. The config is optional: an absent key or object returns
`kernel_config_unavailable`. In that case obtain an operator-approved base configuration for
the target image. Adjust it for your kernel version, root filesystem, and debug requirements;
a baseline that boots its original kernel is not proof that your new kernel will boot.

A stock `defconfig` can leave root-device or filesystem drivers as modules. Direct-kernel boot
needs those built in unless an uploaded or embedded initramfs supplies them. The advisory
recognizes an uploaded `initrd` and a `disk-image` target, but cannot establish whether an
embedded initramfs supplies the drivers.

A useful debug set to start from. Pick **one** memory-safety detector: `CONFIG_KCSAN` is built
only when `CONFIG_KASAN` is off, so a config carrying both gives you KASAN and silently drops
KCSAN.

```
CONFIG_DEBUG_KERNEL=y     # gates fault injection, lockdep and the debug-info choice
CONFIG_KASAN=y            # slab/stack out-of-bounds and use-after-free detector
CONFIG_KASAN_GENERIC=y    # mode: one of GENERIC / SW_TAGS / HW_TAGS, not several
CONFIG_KASAN_INLINE=y     # generic and SW_TAGS only; HW_TAGS has no instrumentation choice
CONFIG_STACKTRACE=y       # turns a KASAN report into allocation and free backtraces
# CONFIG_KCSAN=y          # data-race detector - alternative to KASAN above, never alongside it
CONFIG_FAULT_INJECTION=y          # framework only; it injects nothing on its own
CONFIG_FAILSLAB=y                 # pick at least one injection site
CONFIG_FAIL_PAGE_ALLOC=y
CONFIG_FAULT_INJECTION_DEBUG_FS=y # the interface every site above registers through
CONFIG_DEBUG_FS=y                 # ... which in turn needs debugfs and sysfs
CONFIG_SYSFS=y
CONFIG_DEBUG_INFO_DWARF5=y  # host-side DWARF symbols; also needed when generating BTF
CONFIG_DEBUG_INFO_BTF=y     # BTF; no released drgn reads it - drgn-live needs DWARF
CONFIG_PROVE_LOCKING=y      # lockdep
CONFIG_DEBUG_ATOMIC_SLEEP=y # separate from lockdep: catches sleeping in atomic context
```

This is a starting point, not the whole menu. `resource://kdive/contracts/external-build` carries
the per-feature `CONFIG_*` manifest — sanitizers, lock debugging, ftrace, BPF tracing, fault
injection and coverage — each with what it finds and what it costs.

**Live and host-side debug information share one file.** The matching unstripped DWARF `vmlinux`
you upload serves offline `introspect.from_vmcore` and host GDB, and it is also what drgn-live
reads even when the kernel carries BTF. The local-libvirt installer, the local-libvirt external-boot
authority and the standard remote-libvirt installer stage it at
`/usr/lib/debug/lib/modules/<release>/vmlinux` in the guest. For an older standard remote
image, rebuild and restage the base with the updated guest helpers and provision a fresh System.
The remote-libvirt external-boot authority stages the file at `/lib/modules/<release>/vmlinux`.
drgn searches both locations. For a Run whose build completed before remote authority staging
was available, complete the build again in a new Run.
Upload the matching `vmlinux` as described below.

**DWARF has a cost — omit it when you do not need post-boot introspection.**
`CONFIG_DEBUG_INFO_DWARF5=y` embeds DWARF tables in every `.ko`, which can grow the module tree
10-50x (tens of MiB to a couple of GiB) and slows both upload and install proportionally — the
worker decompresses and repacks the whole module tree. Choose it for BTF generation, GDB symbol
resolution, or offline vmcore analysis as needed. For a boot-time crash reproducer or any investigation whose
evidence is the serial-console log (an oops/panic before userspace), omit it. The
`resource://kdive/contracts/external-build` `debuginfo` entry states the same when/cost tradeoff.
When you do build a DWARF-heavy kernel, an operator can point `KDIVE_INSTALL_SCRATCH` at a tmpfs
mount to keep the large, short-lived install intermediates off the staging disk (mind the RAM
tradeoff — see the config reference).

`CONFIG_DEBUG_INFO_BTF=y` alone does not make drgn-live work; the uploaded DWARF `vmlinux` does,
where the install path stages it. If live introspection reports `debuginfo_unloadable`, the guest
has no matching debug information at the path above. A missing warning is not proof of usable
guest symbols; check the actual introspection result.

**kdump on a RHEL-family guest needs more than the crash-capture symbols.** `CONFIG_KEXEC` (or
`CONFIG_KEXEC_FILE`), `CONFIG_CRASH_DUMP`, `CONFIG_PROC_VMCORE`, `CONFIG_FW_CFG_SYSFS` and
`CONFIG_RELOCATABLE` get the capture kernel *loaded* — `/sys/kernel/kexec_crash_size` is non-zero
and the boot looks healthy — but they do not get a vmcore *written*. On RHEL, Rocky, AlmaLinux,
CentOS Stream or Fedora, also build in the `crash_capture_rhel_guest` set:

```
CONFIG_XFS_FS=y          # the RHEL root filesystem the capture kernel must mount to write the core
CONFIG_KEXEC_FILE=y      # RHEL's kdump loads via kexec_file_load, not the legacy kexec_load
CONFIG_SQUASHFS=y        # dracut builds the kdump initramfs as a compressed squashfs or erofs
CONFIG_SQUASHFS_ZSTD=y   # image over a loop device with an overlay; which one it picks varies
CONFIG_EROFS_FS=y        # by release, so build all of them in
CONFIG_OVERLAY_FS=y
CONFIG_BLK_DEV_LOOP=y
```

All `=y`, not `=m`: a crash initramfs must not depend on the primary kernel loading modules first.
A stock `x86_64_defconfig` supplies none of them. This set is filesystem- and initramfs-dependent,
not universal — a guest with a different root filesystem or initramfs scheme needs a different set,
so kdive never refuses on it. Missing any one of these fails only at capture time, after the
crash, when the guest and the evidence are gone; each omission masks the next, so build the whole
set in at once.

kdive checks the set for you when you upload an `effective_config`: `runs.complete_build` still
succeeds but returns a `data.rhel_guest_crash_config` advisory naming the missing symbols. Its
`guest_family` is `rhel` when the Run's System boots a registered catalog image whose recorded
os-release is Fedora, RHEL, Rocky, AlmaLinux or CentOS Stream. It is `unknown` when kdive cannot
tell the guest's OS — the Run is not bound to a System yet, or the System boots a `local`,
`artifact` or `upload` rootfs — and then the advisory applies only if your guest is RHEL-family.
A known non-RHEL image, or a config carrying the whole set, draws nothing. The advisory checks
only that each symbol is enabled: `=m` silences it, so it does not replace the `=y` advice above. If a kdump capture
still finds no core, the failed `capture_vmcore` job carries a `failure_detail_kernel_config_hint`
pointing back at this set.

**Whatever the guest family**, a crash-config refusal names only symbols you can set. `KEXEC_CORE`
and `VMCORE_INFO` are missing from the lists above, from the manifest, and from the refusal:
both are prompt-less bools that `olddefconfig` drops back out of a fragment, so asking for one
would be asking for something no rebuild delivers. On Linux 6.9 and newer, `CONFIG_KEXEC` and
`CONFIG_KEXEC_FILE` select the first and `CONFIG_CRASH_DUMP` selects the second, so setting the
crash-capture symbols above gets you both and there is nothing separate to add. `VMCORE_INFO`
does not exist before 6.9 at all (it was split out of `CRASH_CORE`); a pre-6.9 kernel captures a
vmcore perfectly well and is no longer refused over a symbol its Kconfig does not have.

See `resource://kdive/contracts/external-build` for the per-feature `CONFIG_*` manifest. Every
entry there carries an `enforcement` value saying where omitting its symbols surfaces — refused at
upload, warned at upload, refused later on a booted kernel, warned later on a booted kernel, or
never checked — and `enforcement_legend` in the same payload defines each value. An entry whose
clauses are not all enforced at the same point would also carry `also_checked`, naming the ones
kdive does read and where, with `also_checked_legend` beside it; no entry currently does. Read
the manifest before deciding what to skip: several features kdive never checks are still unrecoverable without a rebuild.

## The `kernel` artifact: one combined gzip tar

There is **one required artifact, named `kernel`**: a single gzip-compressed tar holding the
boot image and the matching module tree. There is no separate `modules` artifact — the module
tree rides inside the `kernel` tar.

The `boot/vmlinuz` payload format is keyed by the **target architecture** you declare in the
build profile (`arch`, default `x86_64`) at `runs.create`:

| `arch` | `boot/vmlinuz` is | Rule |
|---|---|---|
| `x86_64` | the **bzImage** (`arch/x86/boot/bzImage`), renamed | must carry the bzImage `HdrS` magic at offset `0x202` — the `vmlinux` ELF is **not** accepted here |
| `ppc64le` | the **stripped ELF kernel** (powerpc has no bzImage — this is what Fedora/RHEL install as `/boot/vmlinuz-<ver>`) | must be a 64-bit little-endian ELF whose `e_machine` is `EM_PPC64`; the unstripped DWARF `vmlinux` belongs in the optional `vmlinux` artifact, not here |

The tar must also contain:

| Member | What it is | Rule |
|---|---|---|
| `lib/modules/<release>/…` | the `make modules_install` tree for that kernel | at least one real kernel-module file (`*.ko`, `.ko.xz`, `.ko.gz`, or `.ko.zst`) under `lib/modules/<release>/` must be present — a bare directory or a `modules.dep` with no module is rejected |

The declared `arch` and the payload must agree: an x86 bzImage under `arch: ppc64le`, or an ELF
(or non-ppc64 ELF) under `arch: x86_64`, is rejected. Learn the exact per-arch magic bytes from
`resource://kdive/contracts/external-build`
(`upload_contracts.run.contracts.kernel.layout[boot/vmlinuz].formats_by_arch`).

Finalization validates the entire exact object version before publishing a reusable build. It
requires canonical member names, exactly one regular `boot/vmlinuz`, and exactly one
`lib/modules/<release>/` tree. Absolute paths, `./` aliases, traversal, duplicate names, hard
links, devices, FIFOs, sockets, unrelated members, and escaping symlinks are rejected. The
release-root `build` and `source` absolute symlinks are omitted from the source manifest.

The full scan is bounded to 2,147,483,648 compressed bytes, 200,000 tar headers, 8,589,934,592
total decoded bytes (including tar framing, padding and trailing data), and 536,870,912 bytes
for `boot/vmlinuz`. It verifies gzip completion even beyond the prefix scan window. These units are bytes,
scoped to one exact uploaded kernel object version; there is no reference clock. Finalizations are
admitted one at a time per server process. Crossing a bound fails the build before a generation is
published. Remove unneeded content or rebuild a smaller bundle, then upload and finalize again. An
optional `initrd` is paired with this exact generation and is limited to 536,870,912 bytes under the
same failure and recovery contract.

Two further rules come from how the artifact is validated and consumed:

- **gzip specifically** — a plain `.tar`, `.tar.xz`, or `.tar.zst` is rejected
  (`kernel artifact is not a gzip-compressed combined tar`).
- **put `boot/vmlinuz` first** — the format preflight scans at most the first 128 MiB of
  decompressed output, so the first `lib/modules` header must appear within that window. The full
  evidence pass still validates and bounds the entire archive before publishing the generation.
- **drop the back-reference symlinks** — `make modules_install` plants `build` and `source`
  symlinks under `lib/modules/<release>/` that point at absolute paths in your build tree.
  Exclude them; left in, they become dangling links inside the guest.

### Packaging speed: parallel gzip and command timeouts

A debug kernel plus its full module tree is large — typically hundreds of MiB to a few
GiB uncompressed — and single-threaded `gzip` (what `tar -czf` uses) can take several
minutes to compress an archive that size. Size the packaging step's command timeout for a
multi-minute, single-core compress; a short default timeout will expire mid-compress.

When `pigz` (parallel gzip) is installed, prefer it: it spreads the compression work across
cores and cuts wall-clock time roughly in proportion to core count. `pigz` emits a standard
gzip stream, so its output passes validation identically to `tar -czf` (same `\x1f\x8b`
magic at offset 0), and `tar` — not `pigz` — still controls member order, so the
"`boot/vmlinuz` first" rule above is preserved. If `pigz` is not installed, use the plain
`tar -czf` form unchanged. When compression time dominates, `pigz -1` (or `gzip -1`) trades
ratio for speed.

### The recipe (x86_64)

Run this external packaging recipe from a built kernel tree, with `MODROOT` pointing at the
staging root you passed to
`make modules_install INSTALL_MOD_PATH=…`:

For a local-libvirt install that injects modules (kdump or debuginfo), the limit is **2 GiB
(2,147,483,648 bytes)** of cumulative uncompressed regular-file content under
`lib/modules/<release>/` in one uploaded kernel bundle. KDIVE measures the exact uploaded
version during `runs.complete_build` and checks that measurement before the install provider
extracts modules. An over-limit install fails with a configuration error. Strip modules during
staging as shown below; if the tree still exceeds the limit, reduce the module set, rebuild the
archive, and upload it again. External boot has a separate module bound.

```bash
KBUILD=.                 # the built kernel tree (contains arch/x86/boot/bzImage)
MODROOT=/tmp/modstage    # INSTALL_MOD_PATH from `make modules_install` (holds lib/modules/<release>)

make -C "$KBUILD" modules_install INSTALL_MOD_PATH="$MODROOT" INSTALL_MOD_STRIP=1

tar -czf kernel.tar.gz \
  --exclude='*/build' --exclude='*/source' \
  --transform='s|^arch/x86/boot/bzImage$|boot/vmlinuz|' \
  -C "$KBUILD"  arch/x86/boot/bzImage \
  -C "$MODROOT" lib/modules
```

`--transform` renames the bzImage to `boot/vmlinuz` in the archive; the two `--exclude`s drop
the back-reference symlinks; listing `arch/x86/boot/bzImage` before `lib/modules` keeps the
boot image first.

When `pigz` is available, swap the compressor to parallelize the compress — same members,
same order, valid gzip:

```bash
tar -I "pigz -p $(nproc)" -cf kernel.tar.gz \
  --exclude='*/build' --exclude='*/source' \
  --transform='s|^arch/x86/boot/bzImage$|boot/vmlinuz|' \
  -C "$KBUILD"  arch/x86/boot/bzImage \
  -C "$MODROOT" lib/modules
```

### The recipe (ppc64le)

powerpc has no bzImage — the boot member is the **stripped** ELF kernel. Strip the build-tree
`vmlinux` first (the unstripped one carries full DWARF and is hundreds of MB, which pushes
`lib/modules` past the validator's decompress scan bound), then tar the stripped copy:

```bash
KBUILD=.                 # the built kernel tree (contains the top-level vmlinux)
MODROOT=/tmp/modstage    # INSTALL_MOD_PATH from `make modules_install`

make -C "$KBUILD" modules_install INSTALL_MOD_PATH="$MODROOT" INSTALL_MOD_STRIP=1

"${CROSS_COMPILE}strip" -s "$KBUILD/vmlinux" -o /tmp/vmlinuz   # stripped, bootable, tens of MB

tar -czf kernel.tar.gz \
  --exclude='*/build' --exclude='*/source' \
  --transform='s|^vmlinuz$|boot/vmlinuz|' \
  -C /tmp        vmlinuz \
  -C "$MODROOT"  lib/modules
```

Declare `arch: ppc64le` in the build profile at `runs.create`. The unstripped DWARF `vmlinux`
goes in the optional `vmlinux` artifact (below), not the boot member.

When `pigz` is available, swap the compressor to parallelize the compress — same members,
same order, valid gzip:

```bash
tar -I "pigz -p $(nproc)" -cf kernel.tar.gz \
  --exclude='*/build' --exclude='*/source' \
  --transform='s|^vmlinuz$|boot/vmlinuz|' \
  -C /tmp        vmlinuz \
  -C "$MODROOT"  lib/modules
```

### Verify the layout before uploading

Compression and upload are the slow steps, so catch a layout mistake here rather than after a
full compress-and-upload round-trip that `runs.complete_build` would then reject. List the
archive and confirm `boot/vmlinuz` is the **first** member with the module tree following:

```bash
tar -tzf kernel.tar.gz | head    # boot/vmlinuz must be first; lib/modules/<release>/… follows
```

## Optional artifacts

| Name | When to upload | Notes |
|---|---|---|
| `vmlinux` | to enable kernel-debugging / DWARF introspection | the uncompressed kernel ELF with debug info. If you upload it you **must** declare a `build_id` in `runs.complete_build`, and it must match the ELF's GNU build-id note, or the upload is rejected. |
| `effective_config` | to record the `.config` you built with | the kernel `.config` used for the build, ≤ 1 MiB. Stored for provenance; never rejected, but if it does not build in the boot-required symbols (`EXT4_FS`, `XFS_FS` or `BTRFS_FS`, and `VIRTIO_BLK`) `runs.complete_build` returns a non-blocking `missing_boot_config` advisory. On a direct-kernel target `=m` counts as missing unless you also upload an `initrd`; on a `disk-image` target it does not, because the guest builds its own initramfs. A config missing the RHEL-family kdump set (`crash_capture_rhel_guest`) draws a non-blocking `rhel_guest_crash_config` advisory when the target is, or may be, RHEL-family. |
| `initrd` | when booting needs a specific initramfs | the initial ramdisk image. On a direct-kernel target, uploading one also silences the built-in requirement above, since the modules then have somewhere to load from. A `disk-image` target never reads it — that lane boots through the guest's own bootloader and builds its initramfs in-guest — so upload one there only to record it. |

## The upload flow

1. Read `resource://kdive/contracts/external-build` — confirm the accepted names for the `run`
   owner-kind and the per-feature `CONFIG_*` manifest.
2. Build `kernel.tar.gz` with the recipe above (plus any optional artifacts).
3. `artifacts.create_run_upload` — declare each artifact `{name, sha256 (base64), size_bytes}`
   and receive one upload item per artifact. Each item contains `refs.upload_url` and
   `data.required_headers`; objects over the single-PUT limit can be declared with `chunks`.
4. PUT each object to its presigned URL, sending **exactly** the headers in
   `data.required_headers` and nothing else.
5. `runs.complete_build` — finalize. The server validates every uploaded object (shape, magic,
   manifest `sha256`/`size_bytes`, and the `vmlinux` build-id) before the Run becomes
   installable.

Each `artifacts.create_run_upload` call replaces the previous manifest for the Run. If you
correct one artifact, redeclare every artifact that should remain part of the build.

### Pitfall: extra headers break the signature

The presigned URL is signed over a fixed header set. If your HTTP client injects a header
that isn't in `data.required_headers` — most commonly a default `Content-Type` — the PUT
fails with `403 SignatureDoesNotMatch`. `curl -d`/`--data-binary` is a common trap: it adds
`Content-Type: application/x-www-form-urlencoded` and can mangle binary bodies. Use `curl -T`
to upload the file, and explicitly clear `Content-Type` since it is never one of the
`required_headers`:

```bash
curl -T kernel.tar.gz -H 'Content-Type:' \
  -H 'x-amz-checksum-sha256: <b64>' -H 'x-amz-meta-sensitivity: sensitive' \
  -H 'x-amz-meta-retention-class: build' "$UPLOAD_URL"
```

Replace the `x-amz-*` headers above with the exact set from `data.required_headers` for that
upload item — the names and values are per-artifact.

A mismatch between a declared `sha256`/`size_bytes` and the stored object is rejected
(`uploaded artifact disagrees with its manifest`), so checksum the bytes you actually PUT. If
you bypassed the presigned PUT with a direct `put_object` (no `x-amz-checksum-sha256`), the
object has no stored checksum and finalize rejects it distinctly (`uploaded artifact has no
stored SHA-256 checksum …`) — upload through the signed URL so the checksum is bound.

## Related

- [`artifacts` tool reference](../guide/reference/artifacts.md) — `create_run_upload`,
  upload declarations, and chunked-upload parameters.
- [`runs` tool reference](../guide/reference/runs.md) — `runs.create` build profiles and
  `runs.complete_build`.
