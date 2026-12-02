# Missing preparation receipts during activation takeover

Issue #3808. A threshold for adoption is a completed receipt for the same activation and phase (ADR-0584, ADR-0713). Local and remote observation currently report a missing receipt as a target. The journal can carry that digest after a restart or upgrade.

## Scope and behavior

Both libvirt adapters retain their existing observation UUID namespaces and receipt digests. An absent phase receipt reports category `absent`. Completed receipts retain category `target`. Here absence refers only to the requested phase receipt. A stopped domain or pre-stop intent can coexist with it.

During an activating takeover of a suspended preparation, persist the observed evidence and refuse before closing the incomplete phase or acknowledging the new owner. The existing provider conflict leaves the lane available for an authorized teardown. The recorded original attempt remains available to its existing cleanup procedure. Only the original authorized ownership checks in teardown decide which resources may be collected.

For legacy observations saved as targets, reconstruct the canonical absent receipt digest from the recorded attempt, authority generation, phase operation, activation, plan, System and Run. Recognize only an exact match. Keep historical records immutable. Refuse before adopting a historical terminal missing receipt, and prevent a terminal replay from reporting successful preparation from that digest. The remote module begin and execute paths share the refusal before opening or replaying a host attempt. Remote abandoned and refused markers retain their existing disposition. A genuine completed receipt still passes the existing predecessor ownership comparison and provider verification.

## Routing the retained teardown

Migration 0209 adds a server-only lookup used by project-admin teardown after ordinary dispatch fails. Under the existing System and journal/authority locks it checks the newest preparing activation, original acknowledged boot owner, latest allocating boot owner, matching job and deployment identities, anchored pending watermark and exact suspended PREPARE. Earlier generations of this activation must have been superseded. At a later watermark the projection binds the original suspended operation. The authority verifies its observation from the authenticated journal during takeover. Ambiguous, settled or mismatched evidence declines the route. The authority still independently authenticates its journal, original materialization and private state before any cleanup. A retained queued job can use ordinary idempotency; the new route never recycles an exhausted job or creates the ADR-0875 witness. Emergency dispatch keeps its existing contract.

## Failure model

A provider may stop before or after a private receipt write. A process may restart after observation, before the terminal record. Receipt absence is insufficient evidence to repeat the operation. Repeated activation must preserve its fence and return a bounded refusal. If observation raises, retain the existing failure path. A conflicting journal or unreadable record remains subject to the current integrity checks. Database and provider authentication retain their existing boundaries.

## Verification

Use the real authority journal, database and provider adapter around disposable provider state. Cover fresh and historical observations, successful completion, interruption after materialization and pre-stop intent, repeated takeover, conflicting evidence, and ordinary authorized teardown. Verify relevant journal phases, provider call counts, retained storage and allocation state. Test both libvirt receipt mappings. No host deployment is needed.
