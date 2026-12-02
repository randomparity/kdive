# DWARF symbols for standard remote guest installs

[Issue #3124](https://github.com/randomparity/kdive/issues/3124) covers the standard
remote-libvirt disk-image install. A Run that supplies a matching DWARF vmlinux can use
`introspect.script` to resolve the release of its booted kernel.
[ADR-0723](../../adr/0723-drgn-live-reads-a-staged-dwarf-vmlinux.md) names the guest path.

## Installation

The standard installer keeps the kernel-only argv when `debuginfo_ref` is absent.
For a supplied ref it reads object metadata for the recorded `vmlinux` version. Legacy
unversioned refs use the version returned by that lookup. A missing object fails the job
with an actionable error. The worker signs a GET for that exact version and passes paired
`--debuginfo-url` and `--debuginfo-bytes` arguments to the existing install subcommand.
The artifact channel registers the kernel and DWARF capabilities in its per-exec scope
before calling the guest, masks the command and output, and releases them after persistence.
The channel masks guest-agent exception messages and details before releasing the scope,
retaining the category and terminal flag. A capture upload registers its single capability.

The Fedora/EL, Debian/Ubuntu and SUSE installers use the release from the uploaded
bundle. They share the same private guest-side staging code, installed by the image role
with the kernel helper. On the filesystem containing
`/usr/lib/debug/lib/modules/<release>/vmlinux`, check available bytes against the object
size plus the 512 MiB headroom measured for #3125. Report the file size, available bytes,
headroom and remedy if capacity is insufficient. Download to a unique sibling temporary
file, check its expected length, set mode 0644 and replace the final name atomically.
A handled failure removes the partial file and preserves a previous complete vmlinux.
Only a successful staging and kernel install may report success.

A failed download exits 75, allowing the worker to issue fresh URLs. Local disk, file
permission and invalid input failures are permanent install failures. Curl success with
a different size from the pinned object is an incomplete transfer and exits 75. An older baked
installer rejects the new option while parsing argv. The worker recognizes its diagnostic
and directs the operator to rebuild and restage the image, then provision a fresh System. A kernel-only Run continues
to use that image.

## Failure model

- **Actors and deployments.** An authenticated operator runs the standard remote worker
  against a managed Linux guest with the image family's allowlisted kernel installer.
- **Invariants and assets.** The installed file matches the selected object version and
  release. Bearer URLs stay out of persisted transcripts and returned error messages.
  A failed transfer leaves no partial file at the final path.
- **Accepted failures.** A concurrent guest write can consume space after preflight.
  An ensuing local write error is permanent and keeps a previous complete file.
- **Covered elsewhere.** #3123/#3130 and #3131/#3512 own external-boot authorities.
  #3122 owns image catalog evidence. #3125 owns local capacity checks.

## Validation

Provider and helper tests exercise version selection, redaction, capacity boundaries,
retry, stale images and repeat installation. The existing remote capture and debug
cells must surface regressions in symbol resolution. Live proof uses a rebuilt guest
on the standard remote provider. Check the target file was absent on the base, compare
the installed SHA-256 with the uploaded bytes, and read the fixture release from init_uts_ns.

## Global constraints

Python 3.14. Use the existing Bash, curl, GNU tools and Python 3 in managed Linux images.
Keep the guest-agent program allowlist and the public MCP request unchanged.
