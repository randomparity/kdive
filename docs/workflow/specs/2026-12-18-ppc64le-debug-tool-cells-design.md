# Run the debug tool cells on ppc64le: design (#3883)

## Problem and authority

`tests/integration/test_debug_tool_cells_live.py` refuses every cell whose guest is not x86_64
with `blocked` "is the POWER lane's (#2818)". The contract binds 960 ppc64le cells of the 23
`debug.*` tools to that node (768 rejection, 192 functional; half local-libvirt, half
remote-libvirt; all `kvm-hv`), so none of them can pass and #2818 cannot close. The bodies in
`tests/integration/live_stack/debug_cells.py` also hold x86_64 facts as module constants
(`KERNEL_BASE`, `_ARG_REGISTERS`, `_READ_CALLERS`, the `rip`/`rsp` names).

Authority is the frozen charter on issue #3883 (token `q3883-b6b75743`). No product code, ADR,
migration or contract (`scripts/coverage_campaign/`) change. Product behavior of the tools and
the native run results are excluded (owners: a new issue per defect; #3848, #3849).

## Approach

One new support module, `tests/integration/live_stack/debug_arch.py`, owns a frozen
`DebugArch` row for each `(guest_arch, accelerator)` pair the contract binds, and
`debug_arch(cell)` selects the row. A pair with no row stops the cell `blocked` before any
stack mutation, naming the pair; this replaces the architecture refusal. The bodies read their
facts from the row carried by `Session`; the x86_64 row holds exactly the values the constants
hold today, so the x86_64 calls and comparisons do not change.

Rejected: a second ppc64le copy of the bodies (two sets of 23 bodies to keep equal); `if arch`
branches inside each body (the facts would have no single place for a hermetic test to cover).

### The table

| Fact | x86_64 / `kvm` | ppc64le / `kvm-hv` | Source for ppc64le |
|---|---|---|---|
| `pc` | `rip` | `pc` | #2739 native proof (`test_debug_gdbmi_live_smoke.py`) |
| `sp` | `rsp` | `r1` | ELFv2 ABI |
| `arg_registers` | `rdi rsi rdx rcx` | `r3 r4 r5 r6` | ELFv2 ABI |
| `kernel_base` | `0xFFFF800000000000` | `0xC000000000000000` | Book3S-64 `PAGE_OFFSET` |
| `read_callers` | `ksys_read __x64_sys_read ksys_pread64 __x64_sys_pread64` | `ksys_read sys_read ksys_pread64 sys_pread64` | powerpc syscall wrapper |
| `syscall_frame` (substring) | `syscall` | `system_call` | `system_call_exception` |
| `breaks_at_entry` | yes | no | gdb skips the ELFv2 global entry and the prologue |
| `frame_locals` | `ret` | none | `ret` is optimized out in the ppc64le fixture build; check with `gdb -batch -ex "info scope vfs_read" vmlinux` |
| `single_step` | yes | no | ADR-0712 |
| `hw_watchpoint` | yes | no | ADR-0712 |

### Body changes

- `Session.arch` is the row of the cell. `Session.register` reads `arch.pc` by default.
- Kernel-address checks use `arch.kernel_base`; stack reads use `arch.sp`.
- `backtrace_body` requires the caller in `arch.read_callers` and a frame whose function
  contains `arch.syscall_frame`.
- `read_frame_body` compares the arguments with `arch.arg_registers`. It requires the stop at
  the `/proc/kallsyms` address of `vfs_read` only where `arch.breaks_at_entry`; elsewhere the
  stop must lie inside `vfs_read` (already required by `stop_in_vfs_read`).
- `return_sites` reads its callers from `arch.read_callers`.
- Evidence keys that name a register are built from the row (`f"{arch.pc}_in"`,
  `f"{arch.sp}_kernel"`): the x86_64 records keep `rip_in` and `rsp_kernel`.
- Rejection calls and the rejection target read `arch.pc` in place of `rip`.

### The capability seam

Four tools need a capability the pseries gdbstub under KVM does not have (ADR-0712):
`debug.advance` (`single_step`), and `debug.set_watchpoint`, `debug.list_watchpoints`,
`debug.clear_watchpoint` (`hw_watchpoint`). What their functional cells record there is
#3894's (operator decision, 2026-12-18: `unsupported` cells through a contract change). Until
#3894 lands, one function,
`debug_arch.capability_gap(tool, arch)`, names the missing capability, and
`debug_arch.runnable(cell)`, which the live scenario calls first, stops those functional cells
`blocked` with the ADR-0712 reason before any stack mutation. `debug_arch.py` is
the only place that knows the gap: the decision later replaces this one stop. Their rejection
cells run. The count is 32 of the 192 ppc64le functional cells. The step and return oracles of
`advance_body` (`next_pcs`, `Instruction.transfers`, the `call` match in `return_sites`) stay
x86_64 forms: no ppc64le cell reaches them until the decision opens `debug.advance`.

### Runbook

The debug section of `docs/operating/runbooks/live-testing.md` states the ppc64le
prerequisites: a `gdb` on the MCP server that debugs ppc64le (native, or multiarch on another
host), `objdump` on the test host, the ppc64le `longterm` fixture under `KDIVE_FIXTURE_ROOT`,
and the local lane image `fedora-kdive-ready-44-ppc64le`; the remote cells take their image and
controller rule from `remote-live-stack.md` (a link). It lists the table facts and the 32 cells
held `blocked`.

## Failure model

1. Actors and deployments
   - An operator runs the `live_stack` debug cells against a stack on a native x86_64 KVM host
     or a native ppc64le KVM-HV host, with an optional remote-libvirt lane of the same
     architecture.
   - A CI job or a developer runs the hermetic tests on Linux.
2. Invariants and assets at stake
   - The x86_64 cells issue the same tool calls and make the same comparisons as before.
   - A cell records `success` only after its comparisons with guest ground truth.
   - A cell that cannot run on its target stops `blocked` before it provisions a System.
3. Accepted failure classes
   - A ppc64le fact that is wrong on real hardware (for example a caller name, or an argument
     register already changed at the breakpoint stop): the native run of a cell that reads the
     fact finds it (#3848, #3849), and the repair is in the table or the body.
   - ppc64le under TCG, and any other architecture: no row, so the cells stop `blocked`. The
     contract binds no such debug cell.
   - A stop on a breakpoint that is still inserted cannot be resumed on kvm-hv, because gdb
     steps off it with a single-step. The bodies that run there clear the breakpoint before
     they resume.
4. Covered elsewhere
   - Product defects the cells find: a new issue per defect.
   - Native ppc64le results: #3848 (local), #3849 (remote).
   - The record of the four capability-gap tools on kvm-hv (32 functional cells): #3894.
   - The repair of a ppc64le fact that the native run disproves: a new issue under #2818.

No threat model: the change adds no entry point, secret, parser of untrusted input or
permission.

## Verification and completion

- Hermetic `tests/integration/live_stack/test_debug_arch.py` covers both rows, the
  no-row stop, `capability_gap` for each of the 23 tools, and `runnable` over the contract's
  debug cells (no x86_64 cell stops; exactly the 32 gap cells stop on ppc64le).
- Hermetic `tests/integration/live_stack/test_debug_cells.py` keeps its x86_64 tests with the
  x86_64 row, and adds ppc64le cases for the bodies whose facts differ (`read_registers`,
  `read_frame`, `backtrace`) and the rejection arguments.
- `just lint`, `just type`, the focused tests and `tests/test_test_module_dependencies.py`.
- The native ppc64le run is the campaign lead's; its results belong to #3848 and #3849.
