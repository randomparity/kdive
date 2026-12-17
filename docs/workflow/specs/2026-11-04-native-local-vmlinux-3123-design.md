# Native local authority vmlinux verification (#3123)

## Problem

Local staging and recovery are implemented by #3130, while #3135 / PR #3537 records
the x86_64 HTTP spine. Native local POWER HTTP evidence remains absent. The remote
authority proof under #3512 is a separate topology and cannot fill that gap.

## Scope

Run the existing `test_spine_live_script_over_the_wire` once on native POWER/KVM-HV,
with one authority-owned local System. Retain its upload, real MCP HTTP drgn script,
task walk, oversize rejection, session end, teardown and release assertions.
An operator-side observer records the uploaded and guest vmlinux identities on that
same System, explicitly releases its external boot before the carrier's teardown,
and observes recovery. It does not replace a provider operation or alter product code.
The observer and exact deployment commands require campaign-controller approval.

Reuse the canonical `live_vm_host` role, local authority Unix/mTLS client, installed
fixed worker lifecycle, and host server/reconciler. The native host runs its own
Postgres, SeaweedFS and issuer. Stop the distinct remote actors under controller
coordination before changing the shared installed authority. Preserve remote data,
transport inputs, original fixtures and snapshots. Pin landed main containing local
staging, authority attach and boot readiness. Remote-only #3512 changes are not a dependency.

No new interface, schema, dependency, provider or architecture decision is proposed.
ADR-0723/0724 remain Proposed; merged implementation provenance does not ratify them.
#3122, #3124 and #3125 retain ownership; boot readiness belongs to #3135. Parent
#3121's remaining architecture and remote-delivery criteria remain obligations.

## Success

For this one native local System: the authority route and installed revision match
the recorded candidate; the active domain is ppc64le KVM with KVM-HV evidence;
the Run uploads the pinned 433,015,104-byte DWARF input; the guest's local search path
has that size and SHA-256; provider tests cover mode 0644 and owner 0:0.
Actual default-search drgn resolves the
uploaded release and walks live tasks with no debuginfo warning.
Normal external-boot release restores the baseline kernel and prior file or absence.
The original carrier teardown/release completes; independent authority inventory,
base hash, public availability and database observations establish owned cleanup.
Record installation, publication, restoration and total wall times without claiming
that those observations satisfy a broader performance or free-space contract.

## Failure model

1. Actors and deployments: an authorized operator; one native POWER local authority,
   one fixed worker, host server/reconciler and isolated development backends.
2. Invariants and assets: matching installed/source revision; untouched remote evidence,
   credentials and original fixtures; correct vmlinux recovery; owned-resource cleanup.
3. Accepted failures: unavailable prerequisite or failed carrier produces no passing
   claim; retain evidence and stop before another attempt. Existing session AppArmor
   limitations remain disclosed under ADR-0741 and do not qualify a release cell.
4. Covered elsewhere: remote authority #3512, remote delivery #3124, catalog #3122,
   free space #3125, boot readiness #3135, other #3121 completion requirements.

## Threat model

1. Boundaries: existing SSH/operator, role installer, authority mTLS and Unix socket,
   role-specific database identities, S3 credentials, and public evidence publication.
2. Actors: trusted operator and authenticated project roles; no new untrusted actor.
3. Controls: canonical roles and worker witness; protected credential files referenced
   in place; no existing private-key export; exact candidate/digest pins; read-only
   independent inspection; explicit owned identities; body-file secret and PII scans.
4. Excluded threats: host compromise and unrelated workloads; no new public exposure,
   broad cleanup, filesystem repair or privilege relaxation is authorized.

## Validation

Deployment/proof protocol: the private campaign plan inventories commands and stop
conditions. Proof prose is `task-test-not-applicable`: it reports observations and
has no executable consumer. Any executable observer is reviewed before execution;
its digest assertion must fail with an intentionally wrong expected digest before
the real carrier, without replaying a VM operation. The native HTTP carrier is the
end-to-end proof; ordinary lint/type/Linux tests and documentation gates validate the
repository candidate, and full Linux pre-push parity plus CI precede merge handoff.

## Native verification

The [native POWER receipt](https://github.com/randomparity/kdive/issues/3123#issuecomment-7361399953)
records the completed single-guest run at `bc75e6d525a1`. The HTTP test explicitly released the
external boot. A separate fixed, read-only guest account observed kernel identity and debug-file
size and digest before install, on the uploaded kernel, and after restoration. The test verified
the file went from absent to matching the uploaded 433,015,104 bytes and back to absent. The
native receipt measures content and boot identity. Ownership and permissions are covered by the
provider's file-state tests. The guest debugger was confined to its resolution probe and the
fixed task walk. The usual live-stack HTTP case remains available for ordinary fixtures.
