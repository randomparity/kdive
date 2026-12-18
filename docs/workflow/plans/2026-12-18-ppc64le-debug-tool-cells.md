# Run the debug tool cells on ppc64le: plan (#3883)

Goal: the debug tool-cell producer runs its ppc64le cells from a per-architecture fact table
(spec `docs/workflow/specs/2026-12-18-ppc64le-debug-tool-cells-design.md`).
Architecture: a new support module `debug_arch.py` owns the `DebugArch` rows, the row lookup
and the capability seam; `debug_cells.py` reads its facts from the row on `Session`; the live
test calls `runnable(cell)` in place of the architecture refusal. Stack: Python 3.14, uv, pytest.

Expected implementation size: 420–560 changed lines (L) — the file map below: about 110 new
module lines, 120 changed body lines, 200 hermetic test lines and 40 runbook lines.

Global Constraints: no change under `src/` or `scripts/coverage_campaign/`; no ADR or
migration; no edit of `tests/integration/live_stack/tool_cells.py`, `capture_cells.py` or
`run_system_job_cells.py`; runbook edits only in the "GDB debug tool cells" section; a test
module must not import another `test_*` module; absolute imports; `just lint`, `just type`,
focused tests and `tests/test_test_module_dependencies.py` (campaign rule: no full suite);
Conventional Commits; the x86_64 row holds exactly the present constant values.

| File | Change |
|---|---|
| `tests/integration/live_stack/debug_arch.py` | new: `DebugArch`, the two rows, `debug_arch`, `capability_gap`, `runnable` |
| `tests/integration/live_stack/test_debug_arch.py` | new: hermetic tests of the table and the seam |
| `tests/integration/live_stack/debug_cells.py` | drop the x86_64 constants; `Session.arch`; bodies, `return_sites`, `rejection`, `_prepare_target` and `fixture_code` read the row |
| `tests/integration/live_stack/test_debug_cells.py` | architecture on the `_session` cell; the row to `rejection`; add ppc64le cases |
| `tests/integration/test_debug_tool_cells_live.py` | `runnable(cell)` replaces the refusal; pass the row on |
| `docs/operating/runbooks/live-testing.md` | ppc64le prerequisites and facts in the debug section |

## Task 1: the architecture table and the seam

Files: create `tests/integration/live_stack/debug_arch.py` and
`tests/integration/live_stack/test_debug_arch.py`.

Interfaces (later tasks rely on these exact names):

```python
@dataclass(frozen=True)
class DebugArch:
    pc: str
    sp: str
    arg_registers: tuple[str, ...]
    kernel_base: int
    read_callers: frozenset[str]
    syscall_frame: str
    call_mnemonics: frozenset[str]
    call_entry_offsets: tuple[int, ...]
    breaks_at_entry: bool
    single_step: bool
    hw_watchpoint: bool

X86_64_KVM: DebugArch
PPC64LE_KVM_HV: DebugArch
def debug_arch(cell: Cell) -> DebugArch: ...      # ScenarioStop(BLOCKED) when no row
def capability_gap(tool: str, arch: DebugArch) -> str | None: ...  # "single_step" | "hw_watchpoint"
def runnable(cell: Cell) -> DebugArch: ...        # the row, or ScenarioStop(BLOCKED)
```

`Cell` is `scripts.coverage_campaign.contract.Cell` (fields `guest_arch`, `accelerator`,
`operation`, `kind`, `id`); `ScenarioStop` is `tests.integration.live_stack.scenario.ScenarioStop`;
`Outcome` is `scripts.coverage_campaign.evidence.Outcome`. Row values are the spec table. The
rows are keyed `("x86_64", "kvm")` and `("ppc64le", "kvm-hv")`. `capability_gap` maps
`debug.advance` to `single_step` and the three watchpoint tools to `hw_watchpoint`, and returns
the name only when the row lacks it. `runnable` returns `debug_arch(cell)` unless
`cell.kind == "functional"` and a gap exists; then it raises `ScenarioStop(Outcome.BLOCKED,
f"{cell.id}: the gdbstub on {guest_arch} {accelerator} has no {gap} (ADR-0712); the record of
this cell waits for the operator decision on #3883")`.

Verification:
- Row values. Mode: focused-test. `test_debug_arch.py::test_rows_hold_the_architecture_facts`
  (parametrized over both rows, every field compared with a literal). Red: change `r3` to `r2`
  in the ppc64le row; the ppc64le parameter fails.
- Row lookup. Mode: focused-test. `::test_a_bound_cell_has_a_row` (every debug cell of
  `build_contract()` resolves) and `::test_an_unbound_pair_blocks` (`ppc64le`/`tcg` and
  `aarch64`/`kvm` raise `ScenarioStop` with `Outcome.BLOCKED` naming the pair). Red: remove the
  ppc64le row; the first fails.
- The seam. Mode: focused-test. `::test_capability_gap_names_the_four_tools` (all 23 `TOOLS` on
  both rows) and `::test_runnable_holds_only_the_gap_cells` (over the contract's debug cells:
  no x86_64 cell stops, every rejection cell runs, exactly 32 ppc64le functional cells stop and
  their tools are the four). Red: make `runnable` ignore `cell.kind`; the count fails.
- Green command for all: `uv run python -m pytest tests/integration/live_stack/test_debug_arch.py -q`.

Steps: write the tests; run them and see the import fail; write the module; run green; break
each named value once and see the red; `just lint`; `just type`; commit
`test(coverage): add the debug cell architecture table (#3883)`.

## Task 2: the bodies read the row

Files: modify `tests/integration/live_stack/debug_cells.py`,
`tests/integration/live_stack/test_debug_cells.py`,
`tests/integration/test_debug_tool_cells_live.py`.

Consumes: Task 1's `DebugArch`, `X86_64_KVM`, `PPC64LE_KVM_HV`, `runnable`.

Changes in `debug_cells.py`:

1. Remove `KERNEL_BASE`, `_ARG_REGISTERS`, `_READ_CALLERS`. `_EXTRA` loses its
   `debug.read_registers` entry; a new `_extra(tool, arch)` returns `{"registers": [arch.pc]}`
   for that tool and `_EXTRA.get(tool, {})` otherwise.
2. `Session` gains the property `arch`, which returns `debug_arch(self.run.cell)`.
   `Session.register(session_id, name=None)` reads `name or self.arch.pc`.
3. `return_sites(vmlinux, truth, callee, arch)`: callers are `arch.read_callers & symbols`; a
   site follows an instruction whose `mnemonic in arch.call_mnemonics` and whose `target` is
   `truth.at(callee) + offset` for an offset in `arch.call_entry_offsets`.
4. Bodies: `continue_body` returns `{f"{arch.pc}_in": BREAK_AT}`; `interrupt_body`,
   `read_registers_body`, `select_thread_body` use `arch.pc`, `arch.sp`, `arch.kernel_base`
   (`read_registers_body` returns `{f"{arch.pc}_in": ..., f"{arch.sp}_kernel": True}`);
   `backtrace_body` uses `arch.read_callers` and `arch.syscall_frame`; `read_frame_body` uses
   `arch.arg_registers`, and asserts the entry stop only when `arch.breaks_at_entry`;
   `_echoed_thread` reads `arch.pc`; `advance_body` passes `s.arch` to `return_sites`.
5. `functional` and `debug_target` keep their signatures.
6. `rejection(tool, boundary, target, variant, arch)` and `_args(tool, target, variant, ident,
   arch)` use `_extra`. `_prepare_target` reads `debug_arch(run.cell).pc`.
7. `fixture_code`: when `objdump` exits nonzero and its stderr contains
   `can't disassemble for architecture`, raise `ScenarioStop(Outcome.BLOCKED, "objdump on the
   test host cannot decode the fixture's architecture")`; any other nonzero exit keeps the
   assertion.
8. Module docstring: name #3883 and the table module.

Changes in `test_debug_tool_cells_live.py`: `_scenario` starts with `arch = runnable(cell)` (no
architecture comparison remains), and passes `arch` to `rejection`. The docstring names both architectures.

Verification:
- x86_64 calls unchanged. Mode: focused-test. The existing tests of `test_debug_cells.py`, run
  with an x86_64 `kvm` cell in `_session` and `X86_64_KVM` passed to `rejection`; their scripted debugger answers only
  `rip`/`rsp` and their assertions on calls and records are not edited. Red: set `pc="eip"` in
  the x86_64 row; the body tests fail on the unanswered register.
- ppc64le registers and kernel range. Mode: focused-test.
  `::test_read_registers_uses_the_ppc64le_row` (answers `pc`/`r1` above `0xC000000000000000`;
  record keys `pc_in`, `r1_kernel`; a stack below the base fails). Red: use
  `X86_64_KVM.kernel_base` in the body.
- ppc64le arguments and the non-entry stop. Mode: focused-test.
  `::test_read_frame_uses_the_elfv2_registers` (stop at `vfs_read+0x10`, arguments equal
  `r3`..`r6`; passes; a changed `r4` fails) and the existing x86_64 entry test still fails off
  entry. Red: drop the `breaks_at_entry` condition.
- ppc64le backtrace. Mode: focused-test. `::test_backtrace_uses_the_ppc64le_callers` (frames
  `vfs_read`, `ksys_read`, `system_call_exception` pass; a `do_syscall_64` walk fails). Red:
  use the x86_64 `syscall_frame`.
- Call sites. Mode: focused-test. `::test_return_sites_accept_the_local_entry_call`
  (`bl <vfs_read+0x8>` gives the next address on ppc64le; the x86_64 row rejects it; `blr` is
  no call). Red: `call_entry_offsets=(0,)` on ppc64le.
- Rejection arguments. Mode: focused-test.
  `::test_rejection_reads_the_architecture_pc` (`debug.read_registers` names `pc` on ppc64le
  and `rip` on x86_64) and the existing every-boundary test run for both architectures (384
  cells each per provider). Red: hard-code `rip` in `_extra`.
- A foreign `objdump` blocks. Mode: focused-test.
  `::test_fixture_code_blocks_on_a_foreign_objdump` (a stubbed `subprocess.run` returns exit 1
  with the message; `ScenarioStop` `BLOCKED`; another stderr keeps the `AssertionError`). Red:
  remove the branch.
- The live scenario wiring. Mode: task-test-not-applicable. Surface: `_scenario` in
  `test_debug_tool_cells_live.py`. Reason: it is a test module that another test must not
  import, and its body only passes `runnable(cell)`'s row on; `runnable` has its focused tests
  and `just type` checks the passed arguments.
- Green command: `uv run python -m pytest tests/integration/live_stack/test_debug_cells.py
  tests/integration/live_stack/test_debug_arch.py tests/test_test_module_dependencies.py -q`,
  plus `uv run python -m pytest tests/integration/test_debug_tool_cells_live.py --collect-only
  -q` (collection succeeds).

Steps: give the `_session` cell a `guest_arch` and an `accelerator` (default x86_64 `kvm`) and
pass the row to the `rejection` calls in the tests; add the
ppc64le tests; see them fail; change `debug_cells.py`; change the live test; run green; do each
red; `just lint`; `just type`; commit `test(coverage): run the debug tool cells on ppc64le (#3883)`.

## Task 3: the runbook

File: `docs/operating/runbooks/live-testing.md`, section "GDB debug tool cells" only.

Replace the sentence "The ppc64le local cells share the node but are owner #2818's; the remote
cells are #3113's." with a short ppc64le paragraph and list: the node carries the 960 ppc64le
cells; prerequisites (`gdb` for ppc64le on the MCP server, `objdump` for ppc64le on the test
host, the ppc64le `longterm` fixture under `KDIVE_FIXTURE_ROOT`, the lane image
`fedora-kdive-ready-44-ppc64le`); the facts the bodies use (`pc`, `r1`, `r3`..`r6`, kernel
addresses from `0xC000000000000000`, `sys_read`/`system_call` frames, stop after the ELFv2
entry); the 32 functional cells held `blocked` (ADR-0712, #3883). Adjust the x86_64-only wording
of the section's first sentence and of the `read_frame` bullet so that they name the table.

Verification:
- Runbook text. Mode: task-test-not-applicable. Surface: prose in one runbook section. Reason:
  no executable consumer reads this section; the repository's doc gates (`just docs-links`,
  `just docs-paths`) check its links and paths and are run.

Steps: edit; `just docs-links`; `just docs-paths`; `prek run` on the staged file; commit
`docs(runbook): state the ppc64le debug cell prerequisites (#3883)`.

## Deferred

- The record of the 32 capability-gap cells on kvm-hv — owner: the operator decision on issue
  #3883 (campaign lead answer, 2026-12-18). The change point is `debug_arch.runnable`.
