# Remove the ppc64le Enterprise Linux host-install cell (#3893)

## Problem

`scripts/coverage_campaign/contract.py` binds `host-install/local-libvirt/<arch>/<family>` for
two architectures and three families. The cell `host-install/local-libvirt/ppc64le/enterprise`
cannot pass: the default Enterprise Linux repositories have no POWER emulator package, and the
`libvirt_stack` role refuses that host (#2405). The operator removes the cell
([ADR-0877](../../adr/0877-remove-ppc64le-enterprise-host-install-cell.md)).

## Scope

- `contract.py` gets one public constant, `UNSUPPORTED_HOSTS = frozenset({("enterprise",
  "ppc64le")})`, with a comment that cites ADR-0877. The host-install loop skips a (family,
  architecture) pair in that set. No other loop reads the constant.
- `scripts/host_install_proof.py` `run` reads the same constant. A selected pair in the set
  raises `ValueError` before the output directory exists and before the first remote step. The
  message names the family, the architecture and ADR-0877; `main` exits 2. The check follows
  the read of the bundle manifest, which supplies the architecture.
- Documents: `coverage-qualification.md`, `install.md`, `providers/local-libvirt.md` and
  `platform-support.md` state that Enterprise Linux on ppc64le is not a supported host and has
  no host-install cell.
- No ownership change. The Ansible refusal and the Debian cell stay as they are.

### Failure model

1. **Actors and deployments:** a release operator who builds the contract and qualifies
   results; the campaign lead who runs `host_install_proof` from a controller checkout.
2. **Invariants and assets at stake:** the qualification matrix. The rule must drop the one
   named cell and no other cell.
3. **Accepted failure classes:**
   - results recorded for the old matrix hash no longer qualify; the hash shows this.
   - a later Enterprise Linux emulator package is not seen until someone removes the pair;
     ADR-0877 states that condition.
   - the Ansible refusal and the constant state one fact twice; ADR-0877 names both.
4. **Covered elsewhere:** the remaining host-install cells — #3850; the ppc64le
   qualification — #2818.

## Success

1. `build_contract()` on the repository inventory binds exactly five host-install cells: the
   six (architecture, family) products minus `host-install/local-libvirt/ppc64le/enterprise`.
2. Compared with a contract built with an empty `UNSUPPORTED_HOSTS`, the cell set loses exactly
   that one cell, and the other cells are equal field for field.
3. Totals: 6,999 → 6,998 cells; #2818 2,630 → 2,629. The matrix hash changes. No file in the
   repository pins the hash, so the PR states the old and the new hash.
4. `run --family enterprise` with a ppc64le bundle exits 2, names the pair, and starts no
   `ssh`, `scp` or `git bundle` process.
5. The four documents agree with the rule.

## Validation

- Contract: cell set (Success 1–3). Mode: focused-test.
  `tests/scripts/test_coverage_contract.py::test_unsupported_host_pair_removes_one_cell`; red:
  the constant does not exist; green: `uv run python -m pytest` on that file.
- Contract: early refusal (Success 4). Mode: focused-test.
  `tests/scripts/test_host_install_proof.py::test_run_refuses_an_unsupported_host_pair`; red:
  the run reaches `git bundle`; green: `uv run python -m pytest` on that file.
- Contract: document wording (Success 5). Mode: task-test-not-applicable. The surface is prose
  for operators; no consumer parses it, and `just docs-check` covers the links.
