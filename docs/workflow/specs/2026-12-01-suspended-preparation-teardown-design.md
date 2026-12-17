# Teardown takeover of a suspended preparation

## Problem and scope

An external-boot preparation can stop a guest before publishing its receipt. A subsequent
teardown installs its watermark, then fails to reconstruct the preparation request because its
own job has no boot plan. The authority journal records the plan identity and operation binding.
The original boot job retains the plan. Issue #3806 requires the authority to join these facts
before observing the interrupted operation. ADR-0584 governs takeover and ADR-0620 governs
System teardown.

## Design

Keep the signature and grants of the authority-only plan resolver introduced in migration 0135.
Preserve its existing activation branch. For teardown, require the authenticated active worker,
the latest allocating teardown claim and the teardown job's current attempt and unexpired lease.
Look up its pending takeover and suspended prepare on the System and authority
instance. Match the predecessor authority ID, older generation, activation, System, Run, provider
kind and plan identity. Authenticate the suspended attempt from its durable authority and acknowledgement. The job's
current attempt may have advanced. Bind the first committed materialization on the exact same
boot job and activation to its immutable audit sequence, digest and original authority.
The restricted resolver supplies the validated plan, materialization and commit anchor on the
teardown branch. Before completing the suspended prepare, reconstruct the canonical
materialization receipt for the original record and every subsequent adopted materialize
terminal through the suspended authority. Each target receipt must reproduce its recorded
observation digest with only that generation's authority reference and operation identity
rebound. Reject missing, ambiguous or inconsistent evidence before provider access. The prior job
can have finished and its worker can have terminated.

Once the watermark is anchored, the service confirms the teardown binding with the repository
before reconstructing the predecessor. Retain the existing local-journal to database checks,
including operation identity, request digest, attempt, phase and ownership digest. Observe the
predecessor using its own plan and operation identifiers. Keep the successor as the writer of
inherited completion. A restart resumes from the latest anchored operation phase. The typed
teardown then inspects its owned objects and commits only its existing proof of terminal absence.

The pending watermark distinguishes the successor writer from an inherited phase's original
authority. Inventory and request replay compare sequence, digest, operation, phase, System,
instance and pending writer. Earlier files alone confer no provenance. An exact supersession
without its install can resume installation under the same claim. A newer claim facing that
incomplete supersession refuses before provider access. Inherited provider-returned, observed
and terminal records must be recognized on restart, including when a newer claim resumes.

Pass the verified materialization receipt digest for the suspended prepare generation to local
cleanup. When that generation adopted the materialization, its private receipt contains that
generation’s authority and operation identity. Its digest can differ from the original
SQL-anchored receipt that started the chain. Select the
materialize terminal from the original prepare authority, generation and operation history on
the exact Run, activation, System, instance and plan. Its observation digest is the canonical
digest of the entire original receipt, including the attempt, authority, materialization and
operation. Require the stored receipt and private pre-stop intent to agree on materialization
identity and check the domain inspection and existing path ownership rules. Verify the same
ownership before partial directory removal. Remove payload files relative to the verified projection
digest directory. Preserve a same-named file in the activation parent and withhold release
while foreign residue prevents exact absence. The successor remains the actor for removal and
the abort receipt. A matching preparation observation does not authorize capacity release.
An interrupted service can restart after the inherited terminal has cleared the suspended
record. Recheck the committed SQL anchor and canonical adoption receipts against the exact
journaled prepare through the currently acknowledged, leased teardown before physical cleanup.
The public request schema and journal format remain stable.

### Re-entry for the exhausted teardown

After the final unacknowledged teardown lease expires, a fresh project admin request can
recycle that same teardown job through the existing dispatch path. Only this project-admin path tries a separate server-only
lookup after ordinary dispatch returns no rows. It admits the job when the newest unsettled activation is preparing, all earlier authorities
are superseded, and the unique latest allocating teardown exactly owns this System, job
attempt and marker. Its installed journal watermark and suspended prepare must name their
respective owners, operation digests and generation on the same activation and route.
Check the owning System and allocation and both durable records. Take the existing allocation
authority and journal writers' System locks without waiting and re-read the witness. Lock the
same exhausted job through the queue update; refuse when a writer holds it. Keep the existing admission
authorization, marker equality and atomic recycle checks. Reject a live lease, stale or
ambiguous owner, missing marker, mismatched predecessor, or acknowledged or settled state.
The new claim must still authenticate the full materialization proof and complete provider
cleanup. Routing and recycling grant no capacity credit.

If the caller loses a successful recycle response, recognize only a replay witness written
with that response. Bind the stored envelope to the principal, key, project, System,
allocation, original job ID and recycle timestamp, and exact local teardown marker. Check
the current admin role, newest unsettled activation and matching live job before returning
the envelope. A different key, older or unwitnessed envelope, changed marker, recycled row
or changed ownership keeps the original routing refusal. Replay performs reads only.

## Failure and threat model

A missing plan, wrong plan owner, digest mismatch or unmatched predecessor must leave the
watermark in place and capacity fenced. Reject before provider observation if the plan cannot
be authenticated. A superseded or expired teardown claim confers no plan access. A restarted
service must distinguish an inherited journal record from the database writer that anchored it.
Admission and allocation release retain their current authorization and concurrency rules.
Compare unrelated provider objects and allocations before and after teardown.

## Validation

Exercise the actual authority service, file journal and authority-role database connection.
Interrupt prepare after a committed materialization and retry teardown, including a previously
installed watermark. Verify ownership, generation, plan authentication, refusal before observation,
retained capacity until terminal absence and isolation of a second System. On the retained
native ppc64le lane, use a verified candidate and supported teardown only after the operator
approves its bounded deployment. Record the observed outcome on #3806.
