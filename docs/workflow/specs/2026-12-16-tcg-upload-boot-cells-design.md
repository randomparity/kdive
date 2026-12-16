# Foreign-architecture TCG upload-and-boot cells (#3845)

## Problem

The coverage contract expands two directed cells, `tcg-upload-boot/x86_64/ppc64le` and
`tcg-upload-boot/ppc64le/x86_64` (`scripts/coverage_campaign/contract.py:476`). Each runs on a
host of the first architecture, boots a guest of the second under TCG and requires the
assertions `effect`, `terminal` and `cleanup`. No test writes their evidence, and
`scripts/coverage_campaign/obligations.toml` maps no node to the `tcg-upload-boot` scenario, so
both cells are always `not-run`. The uploaded ppc64le bundle test in
`tests/integration/test_live_stack.py` boots a foreign guest but writes no cell record.

## Design

Reuse the deep-lifecycle carrier, which already uploads a pinned fixture kernel, installs and
boots it, and checks the running release and GNU build ID (`deep_lifecycle.deep_body`). The
power/snapshot cells already run `deep_body` on a scratch `CellRun` and keep its assertions as
supporting artifacts (`live_stack/power_snapshots.py`); this carrier does the same.

1. **New module** `tests/integration/live_stack/tcg_upload_boot.py`:
   - `cells(host_arch)` returns the `tcg-upload-boot` contract cells whose `host_arch` is
     `host_arch`: one cell on x86_64 or ppc64le, none on another architecture.
   - `guest_image(cell)` is the Fedora representative of the guest architecture
     (`REPRESENTATIVES[("fedora", guest)]`). A TCG x86_64 domain has no `<cpu>` element
     (ADR-0354), and the Rocky 10 x86_64 userspace needs x86-64-v3, so Fedora is the family
     both directions can boot.
   - `foreign_fixture(root, name, arch)` verifies the tree `root/<name>-<arch>`. The fixture
     builder refuses a foreign build, so the guest kernel is built on a native host of the guest
     architecture and copied to the same absolute path on the test host. The `-<arch>` suffix
     keeps it apart from the native `root/<name>` tree the deep lifecycle uses on the same host.
   - `scenario(run, base_url, issuer, db_url, *, tmp)` stops the cell `blocked`
     (`missing-prerequisite`) when one of these host prerequisites is missing:
     `KDIVE_FIXTURE_ROOT` is unset; `verify` rejects the fixture; `KDIVE_PPC64LE_BUNDLE` is set
     for a ppc64le guest (that path uploads a different boot member and no module stage); the
     guest's qemu system emulator is not on `PATH` (`conftest.require_guest_arch`); or the host
     `strip --strip-debug` cannot read the fixture's `drivers/block/loop.ko`. The upload strips
     every module with the host `strip` (`spine.combined_kernel_tar`, `INSTALL_MOD_STRIP=1`), so
     a single-target binutils fails there. Otherwise it runs `on_catalog_system` with
     `provision_tcg` and `tcg_body`.
   - `provision_tcg` provisions and waits for `ready` within `TCG_PHASE_DEADLINE_S` (3600 s).
   - `tcg_body` runs `deep_body` on a scratch `CellRun` that shares the writer and the observed
     context. It passes `drain_deadline_s=TCG_PHASE_DEADLINE_S` and
     `installed_kernel=resource_limits.domain_kernel`, which reads the domain's `<os><kernel>`. It then proves:
     - `effect`: the digests of the deep `upload` and `install` artifacts and the installed
       kernel digest;
     - `terminal`: the domain type read again after the boot, the contract accelerator
       (`scenario.accelerator`), which must be `tcg`, the running release and GNU build ID, and
       the digests of the deep `reconnect`, `boot-identity` and `modules` artifacts.
     `on_catalog_system` proves `cleanup`, including the installed kernel file.
   - `bindings(...)` and `main()`: the `bindings --candidate SHA --out FILE` command writes the
     expected `Context` of this host's cell: host identity, guest catalog OS and architecture,
     accelerator `tcg`, the staged image digest and the kernel inputs of the foreign fixture
     (`deep_lifecycle.bound_kernel`). The fields are null when the item is not staged or built.
2. **`deep_lifecycle.deep_body`** and `_install_and_boot` take
   `drain_deadline_s: float = DRAIN_DEADLINE_S` and pass it to `drain_job`. Existing callers
   keep the default.
3. **Live node** `tests/integration/test_tcg_upload_boot_live.py::test_tcg_upload_boot`,
   `live_stack`-marked, parametrized by `cells(platform.machine())` with ID `<host>-<guest>`.
4. **Mapping**: `"tcg-upload-boot" = ` that node in `implementations`. The contract test
   asserts that both cells carry the node.
5. **Runbook**: a live-testing section that gives the fixture copy, bindings, run and
   qualification steps, and the host prerequisites.

No ownership transition is needed: the deep-lifecycle helpers stay in their module.

## Failure model

1. Actors and deployments: an operator who runs the `live_stack` tier on a native ppc64le host
   (x86_64 guest) or a native x86_64 host (ppc64le guest) with a deployed candidate stack; the
   ordinary suite, which collects the node and runs the unit tests.
2. Invariants and assets: evidence identity — a record names the cell of the host that ran, the
   observed accelerator is the one the domain uses, and the kernel identity is the one the
   running guest reports. A failed or blocked run is never recorded as success.
3. Accepted failure classes:
   - On a host that is neither x86_64 nor ppc64le the node collects no parameter. No cell names
     such a host.
   - The run uses the host `make` and `strip` on the foreign tree: module stripping in both
     directions, and the boot-member strip for a ppc64le guest (upload and `bindings`). The
     `scenario` check covers module stripping only; another tool failure fails the cell, and
     `bindings` exits with the tool's error.
   - `TCG_PHASE_DEADLINE_S` bounds provision and the install and boot drains only. The SSH
     authorization (900 s), reboot SSH readiness (300 s) and the server's own TCG boot window
     keep their values. A slow host that exceeds one of them fails the cell with the phase name;
     it is not converted to a skip.
4. Covered elsewhere: release enforcement (#2819); product defects the runs find (one issue
   each); remote faultinject and stranded-activation cells (#3846).

## Success

- `just coverage-check` passes, and both `tcg-upload-boot` cells carry the new node ID.
- On a ppc64le host the node collects only `tcg-upload-boot/ppc64le/x86_64`; on an x86_64 host
  only `tcg-upload-boot/x86_64/ppc64le`.
- A completed run records `accelerator: tcg`, the fixture's build ID and the three assertions.
- The POWER-host run and its outcome are reported as recorded; the x86_64-host direction is
  reported as not run until an x86_64 host runs it.

## Validation

| Contract | Mode | Evidence |
|---|---|---|
| `cells(host_arch)` | focused-test | `tests/integration/live_stack/test_tcg_upload_boot.py` |
| `guest_image`, `foreign_fixture` path | focused-test | same file |
| `bindings` context | focused-test | same file |
| `scenario` blocked paths (five prerequisites) | focused-test | same file |
| `tcg_body` proofs, keywords and the non-TCG refusal | focused-test | same file, with `deep_body` and `domain_xml` faked |
| `_install_and_boot` drain pass-through | focused-test | `tests/integration/live_stack/test_deep_lifecycle.py` |
| `deep_body` forwards `drain_deadline_s` | task-test-not-applicable | one keyword forwarded in a body that needs a live stack; `ty` checks the call signature |
| mapping | focused-test | `tests/scripts/test_coverage_contract.py`; `just coverage-check` |
| live behavior | task-test-not-applicable | needs a deployed stack on each native host; run by hand and reported |
| runbook text | task-test-not-applicable | prose; `just docs-check` covers links only |
