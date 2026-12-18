# ppc64le guest images handle PCI hot-plug events (#3888)

## Problem

A pseries guest receives PCI hot-plug as an RTAS event. `rtas_errd` (package `ppc64-diag`)
handles the event and runs `drmgr` (package `powerpc-utils`). The ppc64le images carry neither,
so the guest never shows a hot-plugged device.

## Scope

- `arch_traits.py`: new field `rtas_hotplug` (true on ppc64le, false on x86_64).
- `CustomizeContext`: new required field `rtas_hotplug`. `rootfs_build._context` resolves the
  field from `arch_traits(spec.arch)`, like `fadump_capture`.
- `RhelFamily.customize_steps`: when `ctx.rtas_hotplug`, install `powerpc-utils` and
  `ppc64-diag` after the family package set and enable `rtas_errd.service`. The steps do not
  depend on the image kind or on a `--packages` override. `packages()` does not change, so the
  `FamilyCustomizer` protocol and the provenance package list keep their shape.
- `debian` and `suse` have no ppc64le catalog row and do not change; a catalog test fails
  when a ppc64le row's family emits no hot-plug steps.
- Ansible: `kdive_image_defaults` gains `pseries_hotplug_packages` and
  `pseries_hotplug_service`. `build_one.yml` appends the packages and enables the service when
  `ansible_architecture == 'ppc64le'`. The entries that admit ppc64le are RHEL-family.
- Docs: the systems toolset guide (with its generated MCP mirror), the image lifecycle runbook
  (project-private uploads) and the remote-libvirt provider page state the packages, the
  service and the `rpaphp` kernel driver; the provider page says to rebuild a staged ppc64le
  base with `force_image_rebuild=true`.
- `rootfs_catalog.toml` does not change: its rows pin base sources. The native rebuild
  writes the published digests as runtime catalog rows.

### Failure model

1. Actors: an operator who builds or publishes images on an x86_64 or ppc64le host (KVM or
   TCG); an agent that hot-plugs a device on a ppc64le System.
2. Invariant: the x86_64 customization steps and Ansible package lists stay identical.
3. Accepted: the package names are not proved on this change's build host (no ppc64le builder);
   a wrong name fails the customization boot and no image is published. Upload validation does
   not check a project-private image for the service; the docs state the requirement. A kernel
   without `rpaphp` sees no device: the kernel is the agent's input, not image content.
4. Covered elsewhere: native rebuild, published digests and the 12 functional cells (#3848,
   campaign lead); a product pre-check for a guest without the service (follow-up candidate).

## Success

1. For each ppc64le row in `rootfs_catalog.toml`, the customization steps install both packages
   and enable `rtas_errd.service`; for each x86_64 row they name neither.
2. The Ansible role does the same by build host architecture.
3. The three documents state the ppc64le requirement.

## Validation

- Trait — focused-test `tests/domain/platform/test_arch_traits.py`; red: flip the ppc64le value.
- Family steps — focused-test `tests/images/families/test_rhel.py`: steps present with the
  trait for debug and build kinds, absent without it; red: remove the gate.
- Context wiring — focused-test `tests/providers/local_libvirt/test_rootfs_build.py`; red:
  hardcode `False`.
- Catalog by architecture and family — focused-test `tests/images/test_rootfs_catalog.py`
  over each row; red: drop the steps.
- Ansible — focused-test `tests/deploy/test_guest_base_image_helpers.py`: render the package
  expression and the enable task condition for both architectures; red: remove the append.
- Docs — task-test-not-applicable: prose; `just resources-docs-check` gates the mirror.
