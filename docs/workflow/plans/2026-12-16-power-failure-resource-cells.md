# Native POWER failure, resource and quiescence cells — plan (#3844)

Goal: map the 13 native ppc64le `failure-resource` and `remote-quiescence` cells to the live nodes
and make those nodes select the cell of the host architecture
([spec](../specs/2026-12-16-power-failure-resource-cells-design.md)).

Architecture: the cell carries its architecture; the shared live helpers read it from the cell
instead of a fixed `x86_64`. Local nodes select `platform.machine()`; remote nodes collect both
native architectures and skip the cell that the provider host cannot run.

Tech stack: Python 3.14, pytest, `uv`, `just`.

Expected implementation size: 220–320 changed lines (M) — five tasks over six helper modules,
three live nodes, five unit-test files, the mapping and two runbook sections.

## Global Constraints

- Lines at most 100 characters; ruff and ty clean (`just lint`, `just type`).
- No new dependency, environment variable or configuration key.
- x86_64 local parameter IDs stay `minimum-cpu-ram`, `insufficient-disk`, `slow-boot`,
  `worker-interruption`, `lost-response`, `backing-service`.
- Edit only the 13 new lines in `scripts/coverage_campaign/obligations.toml`; #3845 and #3846
  also edit that file.
- Never put a host name, address, user name or host path in a committed file.

## File map

| File | Change |
|---|---|
| `tests/integration/live_stack/scenario.py` | `accelerator(kind, arch)`; `ACCELERATORS` becomes private |
| `tests/integration/live_stack/authority_lane.py` | caller migration to `accelerator` |
| `tests/integration/live_stack/remote_lifecycle.py` | `remote_representative`, `skip_foreign_provider`; `on_remote_system` uses the former; caller migration |
| `tests/integration/live_stack/resource_limits.py` | `RESOURCE_FAILURES`, `cells(provider, failures, arch)`, `IMAGES`, `fixture(arch)`, `provider_accelerator(dest, arch)`, bindings and `--failures` |
| `tests/integration/live_stack/orchestration_faults.py` | `FAILURES` replaces `OWNER`; `fixture(arch)`; caller migration |
| `tests/integration/live_stack/remote_quiescence.py` | `cells()` both archs; image by arch |
| `tests/integration/test_resource_limits_live.py`, `test_orchestration_faults_live.py`, `test_remote_capture_operation_quiescence_live.py` | selection and skip |
| unit tests: `test_scenario.py`, `test_remote_lifecycle.py`, `test_resource_limits.py`, `test_orchestration_faults.py`, `test_remote_quiescence.py`, `tests/scripts/test_coverage_contract.py` | contracts below |
| `scripts/coverage_campaign/obligations.toml` | 13 entries |
| `docs/operating/runbooks/live-testing.md`, `remote-live-stack.md` | `--failures`, both archs |

## Task 1 — accelerator name

Verification:
- `accelerator` — Mode: focused-test. `test_scenario.py::test_accelerator_names_the_contract_value`
  asserts `("kvm","x86_64")→"kvm"`, `("kvm","ppc64le")→"kvm-hv"`, `("qemu",any)→"tcg"`,
  `("tcg",any)→"tcg"`, `("",any)→"none"`. Red: `ImportError`. Green:
  `uv run python -m pytest tests/integration/live_stack/test_scenario.py -q`.
- caller migration — Mode: focused-test. Existing `test_orchestration_faults.py` and
  `test_authority_lane.py` accelerator assertions stay green for x86_64.

Steps:
1. Write the test. Run it; expect the import failure.
2. In `scenario.py` add:

   ```python
   _DOMAIN_TYPES = {"kvm": "kvm", "qemu": "tcg", "tcg": "tcg"}

   def accelerator(kind: str, arch: object) -> str:
       """The contract accelerator of libvirt domain type or admission accel ``kind`` on ``arch``.

       Native ppc64le KVM is KVM-HV, a separate contract value from x86_64 KVM.
       """
       name = _DOMAIN_TYPES.get(kind, "none")
       return "kvm-hv" if name == "kvm" and arch == "ppc64le" else name
   ```

   Delete `ACCELERATORS`. Replace each `ACCELERATORS.get(x, "none")` with
   `accelerator(x, run.cell.guest_arch)` (`held.run.cell` / `self.run.cell` where the run is a
   field) in `scenario.py`, `authority_lane.py` (2), `remote_lifecycle.py`,
   `orchestration_faults.py` and `resource_limits.py`. In `local_insufficient_disk` replace the
   `accel in {"kvm","tcg"}` expression with `accelerator(str(accel), run.cell.guest_arch)`.
3. Run `rg -n ACCELERATORS tests`; expect no output. Run the green command and the two existing
   files. Commit `test: name native ppc64le KVM as kvm-hv in live cell evidence`.

## Task 2 — provider architecture helpers

Verification:
- `remote_representative` — Mode: focused-test. `test_remote_lifecycle.py`: `("enterprise",
  "x86_64")` returns the Rocky image; `("enterprise","ppc64le")` raises `ScenarioStop` with
  `Outcome.BLOCKED`. Red: import error.
- `skip_foreign_provider` — Mode: focused-test. Monkeypatch `destination` and `host_probe`:
  matching arch returns `None`; foreign arch raises `pytest.skip.Exception`; `destination()` →
  `None`, `ValueError`, or a probe `OSError` returns `None` (no skip).
  Green: `uv run python -m pytest tests/integration/live_stack/test_remote_lifecycle.py -q`.

Steps:
1. Write both tests; expect import errors.
2. In `remote_lifecycle.py` add:

   ```python
   def remote_representative(family: str, arch: str) -> RemoteImage:
       """``family``'s remote base image for ``arch``; blocked when none is built for it."""
       image = REMOTE_REPRESENTATIVES[family]
       if image.arch != arch:
           raise ScenarioStop(Outcome.BLOCKED, f"no {arch} remote {family} representative image")
       return image

   def skip_foreign_provider(cell: Cell) -> None:
       """Skip remote ``cell`` when the provider host is another architecture (no record).

       An unset, malformed or unreachable provider does not skip: the scenario records it blocked.
       """
       try:
           dest = destination()
           arch = host_probe(dest)["host_arch"] if dest is not None else None
       except (AssertionError, OSError, subprocess.SubprocessError, ValueError):
           return
       if arch is not None and arch != cell.guest_arch:
           pytest.skip(f"the provider host is {arch}; {cell.id} needs {cell.guest_arch}")
   ```

   In `on_remote_system`, call `observe_host` first, then
   `image = remote_representative(family, str(run.cell.guest_arch))`.
3. Green command; commit `test: select remote live cells by provider architecture`.

## Task 3 — failure-resource selection and architecture

Verification:
- `cells` — Mode: focused-test. `test_resource_limits.py`: `cells("local-libvirt",
  arch="ppc64le")` is the three `local-libvirt/ppc64le` resource cells; `cells()` without arch
  uses `platform.machine()` (monkeypatched); `cells(arch=None)` with `provider="remote-libvirt"`
  and `every_arch=True` covers both archs; `cells(failures=of.FAILURES)` is the orchestration set.
- `fixture(arch)`, `IMAGES` — Mode: focused-test: monkeypatch `load_fixture` and assert the arch
  argument; `IMAGES[a]` catalog entry has `arch == a` for both archs.
- `provider_accelerator` — Mode: focused-test: monkeypatch `subprocess.run`, assert `--arch
  ppc64le` in argv and `kvm-hv` returned on success.
- bindings — Mode: focused-test: `bindings(..., host_arch="ppc64le")` binds only ppc64le cells
  with the ppc64le image; `remote_bindings` binds only `host.host_arch` cells; `main` accepts
  `--failures orchestration`.

Steps:
1. Update `test_cells_are_the_six_x86_limit_cells`, `test_cells_select_by_owner`,
   `test_bindings_select_by_owner` to the new signature; add the tests above. Expect failures.
2. In `resource_limits.py`:

   ```python
   RESOURCE_FAILURES = ("minimum-cpu-ram", "insufficient-disk", "slow-boot")
   IMAGES = {"x86_64": "rocky-kdive-ready-10", "ppc64le": "rocky-kdive-ready-10-ppc64le"}

   def cells(
       provider: str | None = None,
       failures: Sequence[str] = RESOURCE_FAILURES,
       arch: str | None = None,
       *,
       every_arch: bool = False,
   ) -> list[Cell]:
       """``failures``' ``failure-resource`` cells of ``provider`` for ``arch`` (this host's)."""
       arch = arch or platform.machine()
       return [
           c for c in build_contract().cells
           if c.operation == "failure-resource"
           and failure(c) in failures
           and (provider is None or c.provider == provider)
           and (every_arch or c.guest_arch == arch)
       ]
   ```

   `image_of(cell) = IMAGES[str(cell.guest_arch)]`. Replace `IMAGE` with `image_of(run.cell)` in
   `registered`, `local_guest`, `local_insufficient_disk`; `fixture(arch)` loads
   `load_fixture(Path(root), "longterm", arch)`, callers pass `str(run.cell.guest_arch)`.
   `remote_guest` uses `remote_representative(REMOTE_FAMILY, str(run.cell.guest_arch))`.
   `provider_accelerator(dest, arch)` uses `--arch {arch}` and returns
   `accelerator("kvm", arch)` on success. `bindings`/`remote_bindings` take `failures` instead of
   `owner`, select `cells(provider, failures, host_arch)`, and use `IMAGES[host_arch]` /
   `remote_representative`. `main` replaces `--owner` with
   `--failures {resource,orchestration}`; `orchestration` maps to `orchestration_faults.FAILURES`
   imported inside `main` (the module imports `resource_limits`).
3. In `orchestration_faults.py` replace `OWNER` with
   `FAILURES = ("worker-interruption", "lost-response", "backing-service")`; `frame` calls
   `fixture(str(run.cell.guest_arch))`.
4. Live nodes: local `cells("local-libvirt", ...)`, `ids=failure`; remote
   `cells("remote-libvirt", ..., every_arch=True)`, `ids=lambda c: f"{c.guest_arch}/{failure(c)}"`,
   and `skip_foreign_provider(cell)` before `run_cell`.
5. Green: `uv run python -m pytest tests/integration/live_stack/test_resource_limits.py
   tests/integration/live_stack/test_orchestration_faults.py -q`. Commit
   `test: take the failure-resource architecture from the cell`.

## Task 4 — remote quiescence

Verification: Mode: focused-test. `test_remote_quiescence.py`: `cells()` returns one cell per
native arch; `guest_identity`/`bindings` use `remote_representative("enterprise", arch)` and the
binding accelerator is `accelerator("kvm", arch)`. Green:
`uv run python -m pytest tests/integration/live_stack/test_remote_quiescence.py -q`.

Steps: `cells()` filters `operation == "remote-quiescence"` only. `guest_identity` takes the cell
arch. `bindings` keeps the cells whose arch is `host.host_arch`. The live node parametrizes over
`cells()` with `ids=lambda c: str(c.guest_arch)`, calls `require_remote_lane()` and
`skip_foreign_provider(cell)`, then `run_cell`. Commit `test: carry the quiescence proof to POWER`.

## Task 5 — mapping and docs

Verification: Mode: focused-test. `tests/scripts/test_coverage_contract.py` expects every
`failure-resource` cell bound to its node set by failure and provider (not owner), and every
quiescence cell bound. Green: `just coverage-check` and
`uv run python -m pytest tests/scripts/test_coverage_contract.py -q`. Runbook text:
Mode: task-test-not-applicable — prose with no executable consumer; `just docs-check` covers links.

Steps: add the 13 lines after their x86_64 siblings; update the runbook `--owner 3117` commands to
`--failures orchestration` and the cell names to `<arch>`. Commit
`test: map the native POWER failure and quiescence cells`.

## Then

Run `just lint`, `just type`, `just test-changed` and `just test` on the POWER host, and the local
live scenarios there. Report each cell's recorded outcome.
