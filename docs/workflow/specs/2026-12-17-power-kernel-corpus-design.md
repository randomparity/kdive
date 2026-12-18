# The kernel corpus cells on native ppc64le (#3875)

## Problem

`tests/integration/live_stack/kernel_corpus.py` always provisions the x86_64 image
`fedora-kdive-ready-44`, and case-1 always declares the x86_64 crash `RIP: 0010:__d_lookup`.
The four ppc64le `kernel-corpus` cells cannot pass.

With `dhash_entries=1`, native ppc64le boots do not crash: the broken revision shows 1 dentry
hash bucket, the fixed revision 2. `d_hash()` uses the generic `runtime_const_shift_right_32`,
and the powerpc 32-bit shift by 32 gives 0, so the lookup stays in the one valid bucket. The
operator decision judges case-1 on ppc64le by bucket count.

## Scope

- `image_for(arch)` returns `REPRESENTATIVES[("fedora", arch)]` from `deep_lifecycle.py` and
  replaces the `IMAGE` constant in `bindings()` and in the live test.
- `Case` gets `dhash_buckets: Mapping[str, int] | None`; case-1 is `{"broken": 1, "fixed": 2}`.
- `reproducer(name, arch)` returns `CASES[name]` on x86_64 and, on ppc64le, the case with
  `expected_boot_failure=None`; a comment gives the shift cause. The live test's
  `same-reproducer-config` proof and `corpus_body` use it.
- `clean_console(console, release, buckets)` needs `Dentry cache hash table entries: <n> `.
  `console_evidence(case, rev, console, release)` calls it for a case with `dhash_buckets`;
  `corpus_body` merges it on every ready boot. The x86_64 crash path does not change.
- The runbook corpus section covers both architectures: image, case-1 verdicts and cause,
  the ppc64le `vmlinux` boot image, and build commands. No contract change, no ADR.

### Failure model

1. **Actors and deployments:** the campaign lead, on an x86_64 KVM host and a native ppc64le
   KVM-HV host.
2. **Invariants and assets at stake:** a cell must not pass on the wrong kernel or outcome;
   x86_64 evidence must not change.
3. **Accepted failure classes:**
   - The ppc64le early line `Preparing to boot Linux version <release> ...` also matches the
     substring banner check; it names the same kernel.
   - A crash signature in a normal ppc64le boot fails the cell; the native run shows it.
4. **Covered elsewhere:** `/proc/bus/pci` content on ppc64le (the native run); release
   enforcement (#2819); the POWER matrix (#2818).

## Success

1. `bindings()` and the live test use `fedora-kdive-ready-44-ppc64le` for ppc64le cells and
   `fedora-kdive-ready-44` for x86_64 cells.
2. On ppc64le, case-1 declares no expected boot failure. Each revision passes only on a ready
   boot with the parameter applied, its own bucket count, no crash signature, and its
   fixture's release, GNU build ID and installed kernel digest.
3. On x86_64, the reproducer and verdict of each of the four cells do not change.
4. The runbook describes both architectures and the reason for the case-1 difference.

## Validation

- Success 1: `focused-test`, bindings test over both architectures checks each `guest_arch`
  and staged image name. Red: keep `IMAGE`.
- Success 2: `focused-test`, `reproducer("case-1", "ppc64le")` and `clean_console` with 1 and
  2 buckets on ppc64le-prefixed console text with the unprefixed early lines, and
  `console_evidence` with that reproducer rejects the other count. Red: gate on
  `expected_boot_failure`. The native ppc64le run proves the rest of `corpus_body`.
- Success 3: `focused-test`, `reproducer(name, "x86_64") is CASES[name]`; existing crash tests.
- Success 4: `task-test-not-applicable`: no executable consumer reads runbook prose.
