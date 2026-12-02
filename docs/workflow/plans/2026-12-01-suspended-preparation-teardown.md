# Implement suspended preparation recovery

The scope and acceptance criteria are frozen on #3806 under q3806-514f8d54. The implementation
estimate is 180–340 changed lines across the resolver, repository, service, tests and runbook.

1. Extend the existing plan resolver in migration 0208. Join the leased successor to its pending
   and suspended records, then read the exact predecessor job and verify its plan. Preserve the
   original activation projection and grants. Reproduce multiple boot attempts with one initial
   commit, a later adopted receipt, and an advanced job attempt. Recompute both canonical receipts
   and verify the immutable audit anchor before observing the interrupted prepare. Exercise invalid peer, purpose, generation,
   System, Run and plan identities, plus suspended materialize or missing commit with the real authority database role.
2. Reconfirm the teardown binding after watermark installation. Resume observation with the
   predecessor request and leave the teardown on the existing proof-based release path. Exercise
   an interruption before preparation receipt publication and recovery after a service restart.
3. Verify startup and retries at the supersession and inherited completion boundaries. For
   same-generation supersession install the missing watermark. Require a bounded refusal for a
   newer claim that cannot link an installed predecessor watermark. Restart after the inherited
   prepare terminal clears the suspended record. Recheck release of the current leased teardown
   and reject a changed SQL materialization before provider cleanup.
4. Pass the verified receipt digest for the suspended prepare generation through the internal local teardown
   path. Use the production private receipt reader and owned-path removal against a retained
   foreign sibling and a same-named parent sentinel. Use the writer's production digest-directory
   layout for kernel, modules and optional payloads. Refuse a changed materialize authority, attempt, digest or pre-stop intent.
5. Extend the recovery runbook with the observable refusal and the supported retry route.
   Verify the database and file journal agree, provider cleanup is limited to the owning System
   and the allocation releases only after the authority proves absence. Run focused Linux tests,
   lint, type and the project's exact-commit gate. Coordinate the separately approved native
   ppc64le proof with the campaign owner.

6. Reproduce three unacknowledged teardown attempts with real worker claims, expiring only
   the disposable fixture leases. Prove a fresh authorized systems.teardown recycles the same
   job, and that viewer, live, mismatched and ambiguous cases preserve the queue and fences.
   Add the server-only exhausted-job lookup in 0208. Call it only on authorized project-admin
   teardown after the existing dispatch lookup misses.
7. Record a private witness in the recycling admin's existing idempotency entry and return
   the exact stored envelope on matching replay. Exercise replay before dequeue and while the
   next lease is live, changed marker or activation, wrong role/key/principal and unchanged
   job, lease, idempotency and audit rows.

The granted function signature, transport schemas and persisted journal format are stable.
No backfill is required. Deploy migration 0208 before starting the candidate authority.
