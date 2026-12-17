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
- `clean_console(console, release, buckets)` requires `entries: <buckets> `. `corpus_body` calls
  it on every ready boot of a case with `dhash_buckets`. The x86_64 crash path does not change.
- The runbook section "Broken/fixed kernel corpus" covers both architectures: image, case-1
  verdicts and cause, the `vmlinux` boot image on ppc64le, and the build commands.
- No contract change and no ADR: the decision is local to the test.

### Failure model

1. **Actors and deployments:** the campaign lead, who runs the live test and writes bindings on
   an x86_64 KVM host and a native ppc64le KVM-HV host.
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
   boot with the parameter applied, its own bucket count (1 or 2), no crash signature, and its
   fixture's release and GNU build ID.
3. On x86_64, the reproducer and verdict of each of the four cells do not change.
4. The runbook describes both architectures and the reason for the case-1 difference.

## Validation

- Success 1: `focused-test`, bindings test over both architectures checks each `guest_arch`
  and staged image name. Red: keep `IMAGE`.
- Success 2: `focused-test`, `reproducer("case-1", "ppc64le")` and `clean_console` with 1 and
  2 buckets on ppc64le-prefixed console text with the unprefixed early lines. Red: no buckets.
  The `corpus_body` wiring is proved by the native ppc64le run of the campaign lead.
- Success 3: `focused-test`, `reproducer(name, "x86_64") is CASES[name]`; existing crash tests.
- Success 4: `task-test-not-applicable`: runbook prose has no executable consumer.
