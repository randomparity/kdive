# 0877 — Remove the ppc64le Enterprise Linux host-install cell from the contract

## Status

Accepted (2026-12-18)

- **Issue:** #3893 (sub-issue of #2818)

This decision narrows the host-install obligation of ADR-0686 and ADR-0716.

## Context

The qualification contract binds one `host-install/local-libvirt/<arch>/<family>` cell for each
of two architectures (`x86_64`, `ppc64le`) and three families (`debian`, `fedora`,
`enterprise`). A cell records `success` only after a clean host installs KDIVE and boots a
guest with the host's native emulator.

The default Enterprise Linux repositories have no native emulator package for ppc64le. The
ppc64le package indexes of Rocky Linux 9 and 10 (AppStream at `dl.rockylinux.org`) and of EPEL
9 and 10 (Everything at `dl.fedoraproject.org`) supply `qemu-img` and no `qemu-kvm` or
`qemu-system-ppc` package (checked 2026-12-18). Subscribed RHEL channels were not checked. The
`libvirt_stack` role refuses each non-Fedora RedHat-family host on ppc64le before it selects a
package, whatever repository is enabled (`deploy/ansible/roles/libvirt_stack/tasks/main.yml`,
task "Refuse unavailable default-EL ppc64le native emulator", #2405).

The cell `host-install/local-libvirt/ppc64le/enterprise` therefore cannot record `success`.
While the contract requires it, the ppc64le qualification (#2818) cannot close.

## Decision

Remove that one cell from the contract. `scripts/coverage_campaign/contract.py` states the rule
as `UNSUPPORTED_HOSTS`, the set of (family, host architecture) pairs that the product does not
support as a KDIVE host. The set holds `("enterprise", "ppc64le")`. The host-install loop skips
a pair in the set. `scripts/host_install_proof.py run` reads the same set and refuses a
selected pair with exit code 2 before it changes the controller or the host.

The x86_64 `enterprise` cell and the `debian` and `fedora` cells of both architectures stay
required. The role refusal from #2405 does not change.

Look at this decision again when an Enterprise Linux release, or a repository that the install
documents accept, supplies a native POWER emulator package. Then remove the pair, remove the
role refusal, and qualify the cell.

## Consequences

- The contract has 5 host-install cells. The matrix hash changes, so results recorded for the
  earlier matrix do not qualify.
- Enterprise Linux on ppc64le is a documented unsupported host, not an unproven one. It stays a
  supported guest: the catalog keeps its ppc64le Rocky images, and the image-smoke and
  deep-lifecycle cells of the `enterprise` family on ppc64le stay required.
- The rule and the role refusal state the same fact in two places. A change to one needs the
  same change to the other.

## Considered & rejected

- **Keep the cell and record `blocked`.** verified: `scripts/coverage_campaign qualify` counts a
  `blocked` cell as not qualified (`scripts/coverage_campaign/results.py`), so #2818 stays open
  with no path to close.
- **Keep the cell with the kind `unsupported`.** judgment: cost. The contract can qualify a
  reviewed `unsupported` result, but host-install has no producer path for it, and each
  candidate then needs a ppc64le Enterprise Linux host only to record a refusal. The operator
  selected removal.
- **Supply an emulator for Enterprise Linux on ppc64le (a source build or a vendor channel).**
  judgment: cost. The product then owns an emulator build that no distribution maintains; the
  operator excluded this option.
- **Derive the exclusion from the Ansible role at contract build time.** judgment: fit. The
  contract then parses a Jinja assertion, and a format change of the task removes or adds a
  required cell without a contract diff.
- **Remove the `enterprise` family from host-install on both architectures.** verified: the
  x86_64 Enterprise Linux host installs `qemu-kvm` from AppStream (ADR-0641), so that cell can
  pass and stays a release obligation.
