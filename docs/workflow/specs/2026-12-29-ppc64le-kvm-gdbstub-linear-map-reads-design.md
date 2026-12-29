# ppc64le KVM gdbstub reads outside the linear map (#4062)

## Problem

With KVM on ppc64, the QEMU gdbstub translates each address as if guest translation were off.
Linear-map addresses read correctly, module and vmalloc addresses fail, and low addresses return
physical memory with no error. Decision:
[ADR-0878, amendment 2026-12-29](../../adr/0878-ppc64le-kvm-debug-cells-are-unsupported.md).

## Scope

One unit, no ownership change: the capability policy, the two module tools, `debug.read_memory`,
`debug.disassemble`, the module tools' gdb errors, the coverage contract, its debug cells, and the
tool and guide text. `debug.read_frame` and `debug.backtrace` get documentation only.

### Failure model

1. **Actors and deployments:** a project contributor calling debug tools on a ppc64le KVM System
   (local-libvirt; a NULL accelerator counts as KVM).
2. **Invariants and assets:** `debug.read_memory` and `debug.disassemble` read no address outside
   the window; x86_64 and ppc64le TCG unchanged; no guest register is written.
3. **Accepted failure classes:**
   - Addresses in the window above guest RAM are read as physical addresses: the operator chose
     a fixed window; the tool text states it.
   - `debug.read_frame` values and `debug.backtrace` frames that come from user memory can be
     wrong (read from the code, not observed): operator decision, documented.
   - A user-mode stop on a fixed QEMU is not handled: no release has the fix.
4. **Covered elsewhere:** remote-libvirt debugger sessions (#3934); the QEMU defect (upstream);
   the native run (#4062 stays open).

## Success

On ppc64le KVM, with the window
`0xc000000000000000 <= address`, `address + bytes <= 0xc0003d0000000000`:

1. `debug.list_modules` and `debug.load_module_symbols` return `not_implemented` /
   `module_memory_unsupported`.
2. `debug.read_memory` (`byte_count` bytes) and `debug.disassemble` (`instruction_count` * 16
   bytes, at the address or where the symbol resolves) return `address_outside_linear_map` for a
   range outside the window.
3. A refusal reads no guest memory and writes no audit row; with an address it also sends no gdb
   command and records no change. Its detail names another way to get the data.
4. A failed gdb command of the module walk or of `add-symbol-file` reports `data.gdb_reason`,
   redacted, at most 300 characters, without the staging path.
5. The 16 ppc64le module-tool functional cells (four of them local-libvirt, `default`) are
   `unsupported`, pass only on that code, and show that the session still works.
6. Tool and guide text names each refusal and limit.

## Validation

- Criteria 1-3: `Mode: focused-test`, `tests/mcp/debug/test_debug_ops.py` and
  `test_recorded_calls.py`; red: the call reaches gdb.
- Criterion 4: `Mode: focused-test`, `test_debug_ops.py`; red: key absent or path present.
- Criterion 5: `Mode: focused-test`, `tests/scripts/test_coverage_contract.py` and
  `tests/integration/live_stack/test_debug_cells.py`; red: `functional`, or another code passes.
- Criterion 6: `Mode: task-test-not-applicable`, prose with no structural consumer.
- Native behavior: `Mode: task-test-not-applicable`, no ppc64le host is available here.
