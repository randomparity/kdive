# Plan: foreign-architecture TCG upload-and-boot cells (#3845)

Goal: one live node writes the evidence of the `tcg-upload-boot` cell of this host's architecture.

Architecture: a new helper module wraps `deep_lifecycle.deep_body` in the catalog frame with a
TCG phase window and proves `effect` and `terminal`; a live node selects the cell by
`platform.machine()`; the obligations manifest maps the scenario to the node.
Spec: `docs/workflow/specs/2026-12-16-tcg-upload-boot-cells-design.md`.

Tech stack: Python 3.14, pytest, `uv`, `ruff`, `ty`.

Expected implementation size: 600–650 changed lines (M) — new module (~270, with the five host
prerequisite checks the design review added), its unit tests (~220), live node (~30),
deep-lifecycle parameter and test (~35), mapping and contract test (~5), runbook section (~65).
The first estimate (300–380) predates the review's prerequisite checks and undercounted the
formatted module and tests; the built branch measured 626 lines.

## Global Constraints

- Branch `feat/tcg-upload-boot-3845` from `origin/main`; no ADR or migration.
- Guardrails: `just lint`, `just type`, `just test-changed`, `just coverage-check`.
- Lines at most 100 characters; absolute imports; no new `KDIVE_*` variable.
- Evidence names only public platform identities; no host names or private paths.

## File map

| File | Change | Owns |
|---|---|---|
| `tests/integration/live_stack/deep_lifecycle.py` | modify | `drain_deadline_s` on `deep_body` and `_install_and_boot` |
| `tests/integration/live_stack/test_deep_lifecycle.py` | modify | pass-through test |
| `tests/integration/live_stack/tcg_upload_boot.py` | create | cells, image, fixture, scenario, proofs, bindings |
| `tests/integration/live_stack/test_tcg_upload_boot.py` | create | unit tests of the module |
| `tests/integration/test_tcg_upload_boot_live.py` | create | the live node |
| `scripts/coverage_campaign/obligations.toml` | modify | one `tcg-upload-boot` entry |
| `tests/scripts/test_coverage_contract.py` | modify | both cells carry the node |
| `docs/operating/runbooks/live-testing.md` | modify | the run procedure |

## Task 1: TCG drain window in the deep lifecycle

Verification:
- `drain_deadline_s` reaches `drain_job` — Mode: focused-test.
  `test_install_and_boot_pass_the_drain_deadline` in `test_deep_lifecycle.py`; red: `TypeError`
  (unexpected keyword); green:
  `uv run python -m pytest tests/integration/live_stack/test_deep_lifecycle.py -q`.

Interfaces: produces `deep_body(..., drain_deadline_s: float = DRAIN_DEADLINE_S) -> str` and
`_install_and_boot(op, run_id, step=None, *, drain_deadline_s=DRAIN_DEADLINE_S)`.

Steps:
1. Add the test: monkeypatch `deep_lifecycle.drain_job` with a fake that records
   `deadline_s`, call `_install_and_boot(op, "r", step, drain_deadline_s=1234.0)` with the
   `_Op`/`step` fakes of `test_install_and_boot_use_the_step`, assert both recorded values are
   `1234.0`. Run it; expect `TypeError`.
2. In `deep_lifecycle.py` import `DRAIN_DEADLINE_S` from `spine`; add the keyword-only
   parameter to both functions; `_install_and_boot` calls
   `drain_job(op, name, env.object_id, deadline_s=drain_deadline_s)`; `deep_body` passes it.
3. Run the file; expect all passed. Commit `test: let the deep lifecycle take a drain window`.

## Task 2: the TCG carrier module

Verification (all Mode: focused-test, file
`tests/integration/live_stack/test_tcg_upload_boot.py`, green command
`uv run python -m pytest tests/integration/live_stack/test_tcg_upload_boot.py -q`; red before the
module exists is `ModuleNotFoundError`):
- `cells`: `cells("ppc64le")` ids are `["tcg-upload-boot/ppc64le/x86_64"]`; `cells("x86_64")`
  ids are `["tcg-upload-boot/x86_64/ppc64le"]`; `cells("aarch64") == []`.
- `guest_image`: `fedora-kdive-ready-44` for an x86_64 guest and
  `fedora-kdive-ready-44-ppc64le` for a ppc64le guest.
- `foreign_fixture`: with `tcg_upload_boot.verify` monkeypatched to record its arguments,
  returns `root / "longterm-x86_64"` and calls `verify(tree, baseline="longterm",
  arch="x86_64")`.
- `bindings`: with a fake `staged` (one file) and fake `fixture`, the ppc64le-host binding has
  exactly one cell with `accelerator == "tcg"`, `guest_os == "fedora:44"`,
  `guest_arch == "x86_64"`, the staged file's digest and the fake kernel fields; with
  `root=None` the kernel fields are `None`.
- `scenario` blocked paths, each `ScenarioStop` with `Outcome.BLOCKED`: `KDIVE_FIXTURE_ROOT`
  unset; an empty root (message names `longterm-x86_64`); `KDIVE_PPC64LE_BUNDLE` set for a
  ppc64le guest; `require_guest_arch` skipping (monkeypatched); the strip probe failing
  (`tcg_upload_boot.subprocess.run` monkeypatched to return exit 1).
- `tcg_body`: with `deep_body` faked to prove the five deep assertions and set
  `kernel_sha256` and `kernel_build_id`, and `domain_xml` faked to return
  `<domain type='qemu'/>`, `run.assertions` keys are `{"effect", "terminal"}`, the five deep
  artifacts are in `run.artifacts`, `run.observed["accelerator"] == "tcg"`, and the fake saw
  `drain_deadline_s == TCG_PHASE_DEADLINE_S` and `installed_kernel is domain_kernel`; with
  `<domain type='kvm'/>` it raises `AssertionError` matching `not TCG`.

Interfaces: consumes `deep_body`, `bound_kernel`, `file_sha256`, `FIXTURE_ROOT_ENV`,
`REPRESENTATIVES` (`deep_lifecycle`); `domain_kernel` (`resource_limits`);
`require_guest_arch` (`live_stack.conftest`); `CellRun`, `ScenarioStop`, `accelerator`, `domain_xml`,
`on_catalog_system` (`scenario`); `await_system_state`, `ok`, `scalar` (`spine`);
`staged_image` (`image_smoke`); `verify` (`scripts.kernel_fixtures`); `data_str`
(`tests.mcp.json_data`). Produces `OPERATION`, `BASELINE`, `TCG_PHASE_DEADLINE_S`,
`cells(host_arch: str) -> list[Cell]`, `guest_image(cell: Cell) -> str`,
`foreign_fixture(root: Path, name: str, arch: str) -> tuple[Path, dict[str, Any]]`,
`provision_tcg(op, allocation_id, profile) -> str`,
`host_prerequisites(arch: str, tree: Path) -> None` (raises `ScenarioStop` blocked),
`tcg_body(run, op, system_id, owned, *, entry, tree, manifest, tmp) -> None`,
`scenario(run, base_url, issuer, db_url, *, tmp) -> None`,
`bindings(candidate, *, root, host_os, host_arch, matrix, staged=staged_image,
fixture=foreign_fixture) -> InputBindings`, `main(argv=None) -> int`.

Steps:
1. Write the unit tests above; run; expect `ModuleNotFoundError`.
2. Write the module as the spec's Design item 1 states. Key bodies:

   ```python
   def cells(host_arch: str) -> list[Cell]:
       return [
           c for c in build_contract().cells if c.operation == OPERATION and c.host_arch == host_arch
       ]


   def foreign_fixture(root: Path, name: str, arch: str) -> tuple[Path, dict[str, Any]]:
       tree = root / f"{name}-{arch}"
       return tree, verify(tree, baseline=name, arch=arch)


   async def tcg_body(run, op, system_id, owned, *, entry, tree, manifest, tmp) -> None:
       deep = CellRun(run.cell, run.writer, observed=run.observed)
       await deep_body(
           deep,
           op,
           system_id,
           owned,
           project=PROJECT,
           entry=entry,
           tree=tree,
           manifest=manifest,
           tmp=tmp,
           installed_kernel=domain_kernel,
           drain_deadline_s=TCG_PHASE_DEADLINE_S,
       )
       run.artifacts.extend(deep.assertions.values())
       run.prove(
           "effect",
           {
               "upload": deep.assertions["upload"],
               "install": deep.assertions["install"],
               "kernel_sha256": run.observed["kernel_sha256"],
           },
       )
       domain_type = ET.fromstring(await asyncio.to_thread(domain_xml, system_id)).get("type", "")
       accel = accelerator(domain_type, entry.arch)
       assert accel == "tcg", f"the booted domain type {domain_type!r} is not TCG"
       run.observed["accelerator"] = accel
       run.prove(
           "terminal",
           {
               "accelerator": accel,
               "domain_type": domain_type,
               "release": manifest["release"],
               "build_id": run.observed["kernel_build_id"],
               **{k: deep.assertions[k] for k in ("reconnect", "boot-identity", "modules")},
           },
       )
   ```

   `host_prerequisites` checks the bundle variable, `require_guest_arch(arch)` (a
   `pytest.skip.Exception` becomes `blocked`) and
   `subprocess.run(["strip", "--strip-debug", "-o", os.devnull, str(tree / "drivers/block/loop.ko")])`.
   `main` mirrors `deep_lifecycle.main` (`bindings --candidate --out`, host identity from
   `/etc/os-release` and `platform.machine()`, prints the cell count and how many have a
   verified fixture).
3. Run the file; expect all passed. Run `just lint` and `just type`; expect clean. Commit
   `test: add the TCG upload-and-boot carrier`.

## Task 3: live node, mapping and runbook

Verification:
- Mapping — Mode: focused-test. Add to
  `test_pending_cells_have_owned_assertions_but_no_invented_nodes`:
  `{c.node_id for c in contract.cells if c.operation == "tcg-upload-boot"} == {_TCG_NODE}`;
  red: the set is `{None}`; green:
  `uv run python -m pytest tests/scripts/test_coverage_contract.py -q` and `just coverage-check`.
- Live node collection — Mode: focused-test.
  `uv run python -m pytest tests/integration/test_tcg_upload_boot_live.py --collect-only -q -m live_stack`
  lists one parameter on an x86_64 or ppc64le Linux host.
- Runbook — Mode: task-test-not-applicable: prose; `just docs-check` checks links only.

Steps:
1. Add the contract assertion with
   `_TCG_NODE = "tests/integration/test_tcg_upload_boot_live.py::test_tcg_upload_boot"`; run;
   expect the red set.
2. Create the node:

   ```python
   pytestmark = pytest.mark.live_stack


   @pytest.mark.parametrize(
       "cell", cells(platform.machine()), ids=lambda c: f"{c.host_arch}-{c.guest_arch}"
   )
   def test_tcg_upload_boot(cell: Cell, tmp_path: Path) -> None:
       """Upload → install → boot under TCG → kernel identity → owned cleanup."""
       run_cell(cell, partial(scenario, tmp=tmp_path))
   ```

3. Add `"tcg-upload-boot" = "tests/integration/test_tcg_upload_boot_live.py::test_tcg_upload_boot"`
   after the `deep-lifecycle/local-libvirt/stable` entry in `obligations.toml`. Run the contract
   test and `just coverage-check`; expect pass.
4. Add the runbook section after the deep-lifecycle section: the fixture built on a native host
   of the guest architecture into `$KDIVE_FIXTURE_ROOT/longterm-<guest>` and copied with its
   source tree to the same absolute paths, the guest image build, bindings, run, assemble and
   qualify commands, the host prerequisites (foreign emulator, libvirt advertising the guest
   under TCG, a multi-target `strip` such as Debian/Ubuntu `binutils-multiarch`, with the
   pre-run check `strip --strip-debug -o /dev/null "$tree/drivers/block/loop.ko"`), the server
   TCG boot multiplier as the lever for a slow boot job, and the outcomes.
5. Run `just lint`, `just type`, `just test-changed`, `just coverage-check`; expect green.
   Commit `test: map the TCG upload-and-boot cells`.

Rollback: revert the three commits; no persisted state changes.
