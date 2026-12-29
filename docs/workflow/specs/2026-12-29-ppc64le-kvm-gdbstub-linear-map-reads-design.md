# ppc64le KVM gdbstub reads outside the linear map (#4062)

## Problem

With KVM on ppc64, the QEMU gdbstub translates each address as if guest translation were off.
Linear-map addresses read correctly, module and vmalloc addresses fail, and low addresses return
physical memory with no error. Decision:
[ADR-0878, amendment 2026-12-29](../../adr/0878-ppc64le-kvm-debug-cells-are-unsupported.md).

## Scope

One unit, no ownership change: the capability policy, the two module tools, `debug.read_memory`,
the module tools' gdb errors, the coverage contract, its debug cells, and the tool and guide text. `debug.disassemble`,
`debug.read_frame` and `debug.backtrace` are unchanged; the operator has not decided on them.

### Failure model

1. **Actors and deployments:** a project contributor calling debug tools on a ppc64le KVM System
   (local-libvirt; a NULL accelerator counts as KVM).
2. **Invariants and assets:** no physical memory returned as the content of an address outside
   the window; x86_64 and ppc64le TCG unchanged; no guest register is written.
3. **Accepted failure classes:**
   - Addresses in the window above guest RAM are read as physical addresses: the operator chose
     the fixed window; the tool text states it.
   - A user-mode stop on a fixed QEMU is not handled: no release has the fix.
4. **Covered elsewhere:** other gdbstub reads (operator decision pending); remote-libvirt debugger
   sessions (#3934); the QEMU defect (upstream); the native run (#4062 stays open).

## Success

1. On ppc64le KVM, `debug.list_modules` and `debug.load_module_symbols` return
   `not_implemented` / `module_memory_unsupported`.
2. There, `debug.read_memory` returns `not_implemented` / `address_outside_linear_map` unless
   `0xc000000000000000 <= address` and `address + byte_count <= 0xc008000000000000`.
3. A refused call sends no gdb command, records no change and writes no audit row, and its
   detail names another way to get the data.
4. A failed gdb command of the module walk or of `add-symbol-file` reports `data.gdb_reason`,
   redacted and at most 300 characters.
5. The 16 ppc64le module-tool functional cells (four of them local-libvirt, `default`) are
   `unsupported`, pass only on that code, and show that the session still works.
6. The tool and guide text of the three tools names the refusal and, for `debug.read_memory`,
   the residual.

## Validation

- Refusals, window boundaries, overflow, no gdb command or change (criteria 1-3):
  `Mode: focused-test`, `tests/mcp/debug/test_debug_ops.py`; red: the call reaches the engine.
- Unchanged platforms (criterion 2 context): `Mode: focused-test`, the same file, x86_64 and
  TCG read a low address; red: refusal.
- `gdb_reason` (criterion 4): `Mode: focused-test`,
  `tests/providers/debug_common/test_gdbmi_commands.py`; red: key absent.
- Cell kind and refusal body (criterion 5): `Mode: focused-test`,
  `tests/scripts/test_coverage_contract.py` and
  `tests/integration/live_stack/test_debug_cells.py`; red: `functional`, or another code passes.
- Text (criterion 6): `Mode: task-test-not-applicable`, prose with no structural consumer.
- Native behavior: `Mode: task-test-not-applicable`, no ppc64le host is available here.
