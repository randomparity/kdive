# 0878 — The ppc64le KVM watchpoint and single-step debug cells are `unsupported`

## Status

Accepted (2026-12-18)

- **Issue:** #3894 (sub-issue of #2818)

This decision applies [ADR-0712](0712-debug-capability-table-refuses-single-step-and-watchpoints.md)
to the qualification contract of ADR-0722.

## Context

ADR-0712 refuses `single_step` and `hw_watchpoint` on a ppc64le KVM System with
`not_implemented` (`single_step_unsupported`, `watchpoint_unsupported`). Its table is
`_UNSUPPORTED` in `src/kdive/providers/shared/debug_common/gdbmi/policy/capabilities.py`.

The contract bound 32 `functional` cells that need one of these capabilities on a ppc64le
`kvm-hv` guest: `debug.advance` (its instruction step), `debug.set_watchpoint`,
`debug.list_watchpoints` and `debug.clear_watchpoint`, each in two configurations, two
exposures and two providers. A `functional` cell must record `success`, so these cells could
not qualify. The #3883 producer held them as `blocked`.

## Decision

1. `scripts/coverage_campaign/contract.py` names the capability each tool's functional cell
   needs (`DEBUG_NEEDS`): `single_step` for `debug.advance`, `hw_watchpoint` for the three
   watchpoint tools. The list and clear proofs need an armed watchpoint, so they need the
   capability although the product refuses only `debug.set_watchpoint`.
2. The contract asks the product policy, `supports(guest_arch, accel, capability)`, for each
   lane cell of these tools. The contract accelerators `kvm` and `kvm-hv` are the System
   accelerator `kvm`. When the policy says no, the cell has the kind `unsupported` and a
   reason that names ADR-0712, the capability and the refusing call with its code. For the
   list and clear tools that call is `debug.set_watchpoint`. The contract holds no list of
   cell ids.
3. A hermetic test fails when a cell's kind disagrees with the policy, or when the refusal
   requirement of `debug.set_watchpoint` or of a single-step `debug.advance` mode names another
   capability or code than the contract.
4. An `unsupported` cell proves the refusal through the cell's exposure: category
   `not_implemented` and the code, no state change (the program counter, or an empty
   watchpoint list), and a session that still works. It records `unsupported`.

## Consequences

- The 32 cells record `unsupported`; the total stays 6,998 and the matrix hash changes.
- A new row in the ADR-0712 table changes the contract with no contract edit. The hermetic
  test shows the change.
- A refusal requirement added to a tool outside `DEBUG_NEEDS` does not fail the hermetic
  test; that tool's functional cell then fails its native run until `DEBUG_NEEDS` names it.
- The contract binds no `tcg` debug cell, and the policy has no `tcg` row. If a later change
  binds one, the same rule gives it `functional`.
- The `debug.clear_watchpoint` refusal cell does not call the tool: with no watchpoint there is
  nothing to clear, and the answer for an absent number is a separate follow-up.

## Considered & rejected

- **Keep the cells `functional` and record `blocked`.** verified: `scripts/coverage_campaign
  qualify` counts a `blocked` cell as not qualified (`scripts/coverage_campaign/results.py`),
  so #2818 cannot close.
- **List the 32 cell ids in the contract.** judgment: a second copy of the ADR-0712 table that
  can drift from it without a failing test.
- **Remove the cells, as ADR-0877 did for a host.** judgment: fit. The product answers these
  calls with a documented refusal, and the `unsupported` kind exists to prove one.
- **Mark only `debug.set_watchpoint` and `debug.advance` unsupported.** judgment: the list and
  clear proofs need an armed watchpoint, so they cannot record `success` either.

## Amendment (2026-12-29, #4062): module reads and reads outside the linear map

With KVM on ppc64, the QEMU gdbstub (6.1.0 and later releases) translates each debug address
as if guest address translation were off. A linear-map address (`0xc000...`) reads correctly,
a module or vmalloc address (`0xc008...`) fails, and a low address returns physical memory
with no error. TCG is not affected. The evidence is in #4062.

On a System the capability table gives no `nonlinear_memory` (ppc64le under KVM):

1. `debug.list_modules` and `debug.load_module_symbols` refuse with `not_implemented`,
   `module_memory_unsupported`.
2. `debug.read_memory` and `debug.disassemble` refuse with `not_implemented`,
   `address_outside_linear_map`, unless the whole range that gdb reads lies in
   `0xc000000000000000 <= range < 0xc0003d0000000000`. For `debug.disassemble` the range is
   `instruction_count` * 16 bytes from the address, or from where the symbol resolves.
3. The refusal comes before any gdb command and any recorded change (ADR 0902). A symbol is the
   exception: gdb first attaches and resolves it, from the symbol file and not from guest
   memory.
4. KDIVE writes no MSR or other guest register to make a read work.
5. The 16 ppc64le functional cells of the two module tools are `unsupported`, since the
   contract asks the policy for every provider and configuration (decision 2). Their refusing
   call is the tool itself, and a session that still works reads the linear map.
   `debug.read_memory` and `debug.disassemble` keep their functional cells, which read the
   linear map.

The window ends where vmalloc starts on a hash-MMU kernel with 4K pages
(`H_KERN_VIRT_START` = `0xc0003d0000000000`). Radix and 64K-page hash kernels start vmalloc at
`0xc008000000000000`. One end serves all of them, so KDIVE does not ask the guest for its MMU;
it refuses only addresses more than 61 TiB into the linear map.

Known limits:

- The window is an architectural range, not the guest's RAM. An address in it above the RAM is
  not mapped by the kernel, and the gdbstub reads that physical address, which may be a device
  register.
- A `debug.read_frame` value that points to user memory can be wrong, and so can
  `debug.backtrace` frames that are unwound from user memory: gdb reads them through the same
  stub. Neither is refused. This comes from reading the code and was not observed.

A corrected QEMU alone would not lift the refusal: a CPU stopped in user mode would then refuse
kernel addresses.

Rejected for this amendment:

- **Read through another CPU, or walk the page tables over the linear map.** verified: the
  #4062 evidence shows the failure on a CPU stopped in kernel mode and in user mode. judgment:
  cost, for a page-table walk in the gdb/MI layer.
- **Read the kernel's `high_memory` as the upper bound.** judgment: cost. It needs a guest
  read and an engine operation for each call to close the first limit above.
- **Write the MSR through gdb to restore translation.** verified: in the #4062 evidence the
  write made the read work on that CPU only, and it changes guest registers.
