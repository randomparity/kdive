# Reprovision follows provision's size rules (#4127)

## Problem

`systems.reprovision` accepts a profile without `vcpu`, `memory_mb` and `disk_gb`, although the
profile documentation says that sizes can be omitted. The job removes the old guest before it
builds the new one, so it finds the missing sizes only after the old guest is gone.

## Scope

The tool settles the sizes with the function that provision uses, `stored_profile_for`
(ADR 0067), and the System's own Allocation. It does so under the System lock, before the profile
digest, the job key and any write. The stored profile and the job payload then name the settled
sizes.

The idempotency-key kind stays a digest of the profile as requested: it names the request. So one
key cannot be reused for the same sizes first omitted and then stated once the System has left
`reprovisioning`, while two unkeyed requests of that kind find the same job.

Not changed: remote-libvirt and authority-owned Systems (already refused), what a rebuild does
with the disk, the job handler.

A reprovision job that was queued before the upgrade keeps its stored profile. Nothing rewrites it.

### Failure model

1. Actors and deployments: a project contributor who calls `systems.reprovision`.
2. Invariants and assets: a request that cannot be built leaves the System and its guest as they
   are.
3. Accepted failure classes: a job queued before the upgrade without sizes still fails as before.
4. Covered elsewhere: none.

## Success

- Omitted sizes are filled from the Allocation, for a `ready` and for a `crashing` System.
- A size that provision refuses is refused by the tool; no job is created and the state is kept.
- A repeated call returns the same job.
