# Root selection for local authority baseline boot

## Outcome

For #3794, the first local authority boot must mount the same root that stage inspection
identified in the selected image. In the failing ppc64le boot the initramfs received
`root=/dev/vda`, although the filesystem was a Btrfs subvolume on a partition.

## Decision and data flow

The authority passes its required, DB-derived `RootSpecV1` to the local provisioner.
The existing snapshot and manifest checks bind the architecture and source digest to the
staged base. The provider accepts only a single matching root token and unique, nonempty
storage arguments emitted by inspection. Console, writable mount and crash capture
arguments remain the renderer's responsibility. The public profile and request do not change.

Resolve the root at baseline selection. With an initrd, use the inspected root arguments
in order. Direct roots must name the single virtio disk (`/dev/vda`) or one of its numbered
partitions (`/dev/vdaN` with a positive decimal N). Reject other device spellings and root
forms before guest mutation. These direct roots also work without an initrd. A filesystem UUID without an
initrd requires the ADR-0583 whole-disk proof. Use the existing read-only guestfs handle to
check that the inspected guest root fills its single disk and that the filesystem UUID
matches, then substitute the local virtio device through `direct_root_arguments`.
Reject partitioned or mismatched UUID roots without an initrd before staging or starting a guest.
The ordinary local provisioner continues to use its whole-disk default.

Carry the resolved arguments alongside the extracted kernel and initrd. Both the authority's
intent render and the actual domain render consume this selection. A retry using existing
baseline files reopens the verified base read-only for an initrd-less UUID. It repeats the
whole-disk proof and checks its rendered XML against the saved intent before defining a domain.
An incompatible intent from an earlier renderer stops provision.
A retained running domain remains subject to its recorded identity and observation rules.

## Failure model

- **Actors and deployments.** The worker requests a local authority provision. The authority
  validates the stored snapshot and its immutable staged image before preparing a private domain.
- **Invariants.** Reject malformed or conflicting storage arguments, invalid roots and image
  mismatches before guest execution. An inspection or retained-intent failure stops provision.
- **Accepted cases.** With an initrd, the inspected filesystem UUID identifies the staged root.
  The supported direct roots address the local virtio disk. The ordinary local provider uses
  its original whole-disk path because it provisions without an authority snapshot.
- **Other owners.** The provider owns console and crash options, and the existing authority
  journal owns retry identity. #3123 owns subsequent uploaded-vmlinux, drgn and restore proof.

## Alternatives

Changing only the renderer's default cannot express different image layouts. Inspecting the
image anew for every command-line token would duplicate the trusted catalog and snapshot
binding. A fresh read-only whole-disk check is necessary only where the kernel cannot use
the UUID and stage inspection did not record whether the filesystem fills the disk.

## Acceptance

Assert the exact pseries Btrfs UUID, filesystem, subvolume, serial and crash tokens in
the defined domain and its retained identity. Exercise supported direct roots, whole-disk
no-initrd equivalence, rejection before mutation and reuse after interruption. On native
POWER verify the exact candidate, a fresh authority-owned provision, its command line
and guest first-boot readiness. Issue #3123 owns uploaded-vmlinux, drgn and restore.
