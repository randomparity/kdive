# Who may finish a kernel experiment after worker loss?

**Approved release design for [#3920](https://github.com/randomparity/kdive/issues/3920),
20 December 2026.** This is the implementation target for #3917. Use the
[current architecture](../../design/top-level-design.md) and
[platform guide](../../operating/platform-support.md) for today's checkout.
[ADR 0883](../../adr/0883-minimum-0-6-0-architecture.md) stays Proposed until implemented.

## Decision and scope

The operator chose **both native lanes**, **kdump** and **shared Postgres ownership**
in [three decisions](https://github.com/randomparity/kdive/issues/3920#issuecomment-7897952333).
The acceptance test is a developer reproducing a kernel failure, explaining it, checking
a fix under the same conditions and safely returning the slot to another project.
An operator must also be able to tell which action stopped halfway and why recovery can
or cannot continue.

## Global Constraints

- Fresh Fedora 44 host and matching ready guest on local libvirt, x86_64/KVM and
  ppc64le/KVM-HV. Use Python 3.14, existing project dependencies and systemd.
- Keep HTTP MCP, OIDC, Postgres, versioned S3 and caller-built kernels.
- No migration from existing deployments, compatibility path, new provider, daemon,
  public recovery API, architecture or product workflow. Leave prior data in operator custody.
- Preserve project and platform grant separation, redaction, audit and native proof per lane.

## Why this boundary

The [workflow comparison](../../development/0.6.0-workflows.md) credits repeat Fedora
installation at `f119602a8` and local kernel replacement at `09761ef44` on x86.
The POWER9 run at `f18b5da05` used Ubuntu and lacked a worker revision stamp.
Neither is evidence for the proposed two-host release. The x86-only minimum would lose
pseries reproduction and change Milestone 23. Two native paths retain that job at the
cost of POWER reservations, two builds per baseline and a new Fedora POWER proof.

The [six ownership traces](../../development/0.6.0-runtime-ownership.md) explain why
even one local host needs a change. In the
[#3924 exhibit](../../development/ownership-interruption/README.md),
attempt B could issue a second create while A could still return. The final inventory
looked correct. A released, seeded unbilled grant admitted a competitor during destroy.
Capture rejected stale publication but a modeled second dump followed a failed resume.
This experiment used a shared double. It establishes neither native behavior nor recovery
of active billed capacity.

- **Prune lanes and fix handlers separately.** This keeps the selected workflow on the
  same host services. Each caller would need to prevent job settlement racing domain
  and billing updates. Repeat that proof for compensation, expiry and orphan repair.
- **Consolidate settlement in services.** Keep the same installation and provider
  evidence. One decision covers late completion, admission and repair. Pay for durable
  state and occasional operator holds to gain one rule to test across callers.
- **Replace local dispatch with a provider authority.** A single writer can journal
  libvirt calls. Both installations then need another privileged service, credentials
  and reconciliation with disks, signed transfers and billing. Reconsider this if local
  effects cannot be observed even with the host drained.

Keep separate server and worker registration. A single process would tie long jobs and
recovery to request lifetime. Keep reconciliation independent of both. Postgres transactions
serialize decisions and store references. Streaming cores through the database would put
bulk transfer and row contention together. Versioned storage costs a second service but
allows independent access protection and exact cleanup.

## Supported path

1. The operator stages `fedora-kdive-ready-44` or `fedora-kdive-ready-44-ppc64le`,
   verifies its digest and tests confinement. A platform admin registers the host. A project
   admin sets budget and quota. A contributor opens an Investigation, chooses capacity,
   requests or waits for a lease, renews it as needed and provisions a System.
2. Create a bound Run, upload the external build, modules and matching symbols and
   complete the build. Wait for install and boot separately. Verify the actual running
   kernel, modules and worker-local SSH access. Start console observation before the
   reproducer. Use GDB for live inspection. Preserve evidence and escalate a watch
   without a crashed System. An induced crash can test capture only.
3. For a crashed System collect kdump, verify the core and analyze it with crash and
   offline drgn. If kdump is unavailable, preserve console evidence and inspect the
   guest configuration. No fallback dump or second forced crash. Repeat on a ready
   target with the fixed build in a second Run. Record both outcomes, preserve needed
   evidence, arrange admin teardown and contributor release, then close the Investigation.

### Surface to carry forward

Start with the [136-tool role inventory](../../guide/safety-and-rbac.md) at `5fd37dbb0`.
Keep existing role floors, opt-ins and object checks on retained calls. Keep status, wait,
cancellation, reporting, audit, metadata, intervention and diagnostics. Keep both the
verified direct CLI and agent gateway including search and invocation. Align packaged
resources, prompts (use GDB in `build_boot_debug`), profile examples, CLI confirmations,
wrapper descriptions and field constraints. Withdrawn operations must be unreachable
through direct calls, gateway invocation, queued work and nested profile options.

#3921 removes the following paths from the clean installation and its support claims.

- Use the staged catalog only. Remove `images.upload`, `images.publish`, private
  delete/extend/prune, Investigation upload and rootfs completion, arbitrary base sources,
  unbound Runs, `runs.bind` and public build reuse. Remove the reusable-build listing and
  recovery tools. Protect active build uses internally through the effect rules below.
- Remove external boot, activation, conflict, orphan and release operations specific to
  that authority, its listeners and its worker dispatch. Keep ordinary repair.
- Remove host dump, fadump, drgn-live, `introspect.run` and `introspect.script`,
  traffic capture, snapshot and restore operations, device operations including forced
  unplug, and guest `faultinject.*`. These require extra pause, volume, scripting,
  packet, firmware or device ownership without serving the selected two-Run path.
  Preserve the independent test provider for CI. Refuse removed options before effects.
- Keep native GDB where supported. On POWER apply
  [ADR 0878](../../adr/0878-ppc64le-kvm-debug-cells-are-unsupported.md)
  to instruction stepping and watchpoints, including list/clear proofs that need an armed
  watchpoint. Test refusal and unchanged session state through each retained exposure.
- Remove remote placement, full Compose and Helm deployment, extra distributions, build
  image and TCG paths from the supported product. Remote completion needs separate
  quiescence evidence. Compose uses retained container exit evidence and Helm uses exact
  terminal Pod UID and finalizer handling. Neither substitutes for a local worker witness.
  Compose backends remain disposable test infrastructure. Keep source and tagged image
  publication checks separate from deployment claims. No cloud or bare-metal lane.
  The BYO inventory skeleton in ADR 0813 is outside 0.6.0 support and qualification.
  In #3921 check the installation excludes BYO declarations from local placement and
  discovery of usable capabilities. Test refusal before dispatch. ADR 0813 still governs
  inventory identity and lossless export. Old inventory remains in operator custody.

### Amendment, 30 December 2026: switch off, keep the code

The operator decided that 0.6.0 switches these features off and does not erase their code.
This replaces every bullet above except the one on native GDB.

- One table keyed by provider kind and guest architecture says what is off. The provider
  resolver applies it. A refusal comes before any effect, also through gateway invocation,
  queued work and nested profile options.
- On ppc64le guests, an emulated ppc64le guest on x86_64 included, these are off: external
  boot, snapshot and restore, device operations, host dump, fadump, drgn-live,
  `introspect.run`, `introspect.script` and guest `faultinject.*`.
- On remote-libvirt hosts the same features are off for every guest architecture. 0.6.0 does
  not support remote placement.
- New activations are refused on ppc64le; recovery stays available. The same holds on
  remote-libvirt hosts.
- Traffic capture is switched off on both architectures in 0.6.0. It needs a redesign before
  it returns.
- On x86_64 the other features stay available, are not verified in 0.6.0 and are not part of
  the required qualification.
- These stay available on both architectures and are not verified in 0.6.0: image and rootfs
  uploads, image writes, `runs.bind`, public build reuse, other distributions, emulation,
  Compose and Helm, and BYO inventory. This also replaces what the last bullet above says
  about Compose, Helm, TCG paths and the BYO inventory skeleton: they are not removed from
  the product, and #3921 adds no BYO exclusion or refusal. 0.6.0 adds no refusal for any of
  them. A BYO host still cannot provision, as ADR 0813 records.
- The required qualification is a Fedora 44 host and a matching Fedora 44 guest on local
  libvirt, native x86_64/KVM and ppc64le/KVM-HV, with kdump and GDB. The release tests show
  Fedora 44 and native acceleration. The coverage contract marks the cells of other
  providers, distributions and Fedora 43 images, and of switched-off or unverified features, as
  not required; the cells stay.
- Code, tool registrations, ports, tables and job kinds stay, so the 136-tool inventory is
  unchanged. Clean-up and teardown keep working.
- A refused external boot never falls back to the ordinary boot.
- `control.power` `resume` is off only where snapshots are off.
- #3922 exercises the retained capabilities on both native lanes. The refusals are proved in
  ordinary CI, with one short live check for each change that adds them.
- The milestone "ppc64le feature parity" owns turning features back on.

## Recovery rule

Apply this rule to the effects below. Keep the existing typed ports. The server admits
authorized work, the worker performs queued operations, and the reconciler examines durable
facts and requests repair through the same services. No second implementation of this rule
in the MCP wrappers, worker finalizer, or reconciler.

1. **Reserve.** Under the applicable project, Resource, Allocation, System and Run locks
   in a consistent order, check scope, policy, current target and conflicts. Commit the
   authorized principal, normalized operation and inputs, resource identity, target
   generation, owner incarnation, attempt and expected outputs before allowing the effect.
   Queue admission can precede owner assignment. Claim and reserve before dispatch.
   Bind synchronous work to its actual actor and invocation. Equivalent requests replay
   recorded results. A different payload under the same key conflicts. Hold predecessors'
   unresolved effects across retries, cancellation, lease expiry, supersession and reboot.
2. **Act.** Only the reserved owner may start a step. Check the lease on the database
   clock and current authority again before dispatch. Keep a dispatched step outstanding
   until its outcome is known, even if the process loses contact just after the check.
   No replacement or compensator gets conflicting authority while that actor can still
   act. Keep network and guest I/O outside settlement transactions.
3. **Settle.** Lock and compare the current authorization, intent, target generation,
   holder, attempt and unexpired claim together with the affected rows. Commit the result,
   job state, references, accounting and audit in one transaction where applicable.
   A stale worker cannot change a Run, compensate, publish or clear a hold. A lost reply
   after commit replays the recorded result. A failed transaction leaves the intent for
   recovery. A successor claiming a job initially has inspection rights only.
4. **Recover.** Require positive handoff after the actor has relinquished dispatch and
   drained its work, or independently witnessed termination. Fence the previous generation
   against further dispatch. Separately prove provider quiescence. Recheck the same
   evidence under lock before transferring ownership. Adopt an exact completed effect
   through a fresh authorized settlement. Retry only a proved absent effect or a proved
   idempotent remainder, within the existing persisted attempt budget. Check live lease
   and eligibility for new tenant work. After release allow only authorized cleanup.
   Replay cannot reset an exhausted budget. Retain unresolved evidence past job expiry.
5. **Stop.** On missing, ambiguous, conflicting or exhausted evidence, block conflicting
   changes and capacity reuse. Show authorized callers a categorized result, affected
   object and job, last confirmed step, missing observation and safe next action via
   existing status, job and diagnostic surfaces. Drain the Resource, preserve evidence,
   inspect the named dependency, restore it and request reconciliation. If proof remains
   unavailable, keep it drained and escalate to the host operator. Force paths cannot
   waive proof. A timeout, cancellation or lost lock does not establish an outcome.

### Proof of quiescence

For workers require the privileged systemd witness to bind host, fixed unit, boot and
invocation before releasing the worker. Use that invocation's empty cgroup and verified
exit, or the witness's proof of a changed boot or successor invocation. Same-boot absence
and a successor's exit status are insufficient. Persist evidence before discarding it.
For server and repair work require a matching drained invocation or host-verified exit
of that service and its helpers. Unknown identity means hold.

Even after death, libvirt, guest commands, helper processes and accepted uploads can
outlive the submitter. Observe completion of the exact request or prove its execution
channel drained before a fresh inventory. Inspect the registered host, domain identity
and generation, attached paths, staging and active jobs. An empty lookup by name,
closed client socket or stale directory listing alone is insufficient. If the adapter
cannot order inspection after an accepted mutation, use the stop rule. A controlled
host restart can establish local process death. Recheck surviving guests, autostart,
storage and delayed writers separately before resuming.

## Effect and test inventory

The following groups share the recovery rule. Within each group interrupt at each
distinct transition named below. Use the case numbers in #3925, #3921 and #3922 so
a passing provision check cannot silently stand in for a teardown or storage check.

### 1. Host and operator

- The host operator provisions services, a fresh database and empty bucket namespace,
  trusted issuer, confined local libvirt and digest-checked catalog. The system manager
  alone starts installed daemons. Validate a reachable endpoint without launching a
  second daemon. On stale PID, missing binding, failed confinement or partial setup,
  verify service and path ownership before resuming the missing step. Retain old data
  outside this installation. Check the actual running roles after repeat setup.
- Require `platform_admin` for runtime registration, renewal, deregistration, forced
  drain, clearing inventory overrides and `ops.reconcile_systems`. Require
  `platform_operator` for passive drain, status, scheduling, capacity, queue controls,
  cost classes, shapes, diagnostics and export. Test each grant in isolation, including
  operator-only registration denial. Serialize changes with placement. For inventory
  writeback, verify the approved destination and compare prior and resulting content
  before retrying an atomic replacement. Hold drift for operator inspection. Diagnostic
  provisioning follows case 4 with dedicated identity and case 9 cleanup even after a
  report timeout. A failed probe has no authority to reset another System.

### 2. Admission, experiment records and billing

- Keep project admin budget and quota changes separate from platform intervention.
  A contributor's keyed request reserves quota and debit once under project and resource
  serialization. A queued request remains uncharged. Promotion rechecks the same caps,
  occupancy and holds. Exercise two contenders, lost replies, renewal against expiry
  and queued cancellation. Apply guarded, audited writes and readback to project
  experiment metadata, Investigation links, Run outcomes, shapes and reports using the
  existing role rules. Retry a lost response by inspecting the existing object first.
- Start actual usage once on verified readiness. Contributor release, reconciler expiry
  or idle reclamation and audited platform-admin force release settle the ledger once
  at the lease end. Preserve the existing reservation-to-use reconciliation. Atomically
  retain a physical occupancy hold while a System or outstanding effect could consume
  the slot. Reject alternate schedulable identities for the same physical slots.
  Check holds for direct grants, queue promotion and changed capacity. A release
  without provider work can finish immediately. Case 9 owns the last hold.

### 3. Build and access

- The server checks contributor scope and a bound Run before granting expiring PUTs.
  Isolate manifest generations and destinations. Recheck current window, declaration,
  digest, build ID, modules, symbols, exact versions and Run under lock after assembly.
  Publish one build with references and audit. Kill the server before commit, replace
  the manifest and delay a chunk. A late PUT cannot replace an accepted version.
  Reissue only for a current eligible Run. Reap abandoned chunks after excluding live
  grants, in-flight writes and build uses. Hold unidentifiable bytes.
- The server issues version-bound reads only after access checks, audit and applicable
  download protection commit. Withhold the URL on failure. Reauthorize each new grant.
  Race retirement with signing and loss of the protection transaction. A signed URL
  delegates access until expiry. It cannot prove download completion.

### 4. Provision, reprovision and key changes

- Contributor provision reserves a System and job together. Inspect overlay, domain,
  bootstrap material, console and readiness independently after interruption at each.
  Match generation, backing image, profile and host before adoption. A same-name guest
  cannot establish provenance. Count creations as well as surviving domains.
- Contributor reprovision checks active use, drains the old generation and proves case 9
  removal before replacement under the same reserved capacity. Preserve the original
  Investigation. Stop on mixed generations. For contributor SSH authorization verify
  the exact key fingerprint on the intended guest before replay. Probe reachability
  separately. If a guest write is uncertain, withhold success and inspect that guest.

### 5. Install and boot

A contributor selects the bound build. Pin its versions through worker loss. Verify
staging and installed bytes against the target and manifest. Complete only an absent
step after quiescence. An uncertain partial install blocks boot pending repair or clean
reprovision. For boot, distinguish submitted start, running domain, kernel identity,
loaded modules and usable SSH. A slow first boot gets observation before another start.
Check an unexpected running kernel and an interrupted staging cleanup. Release pins only
after the last verified use ends.

### 6. Control, console and debugger

- Contributors can watch, issue permitted diagnostic SysRq and change power. Forced
  crash requires project admin and profile opt-in. Check the observed power transition,
  boot identity, command receipt and console boundary appropriate to the action.
  Never repeat an uncertain reset, signal or crash. Preserve a pre-existing pause.
  Release an owned pause only with proof and authority. The public power action
  `resume` requires a paused restore and leaves with snapshots. In #3921 replace that
  success case with a refusal. Keep on, off, reset and cycle proofs independent of GDB.
- Fence console watch and rotation by System, boot and byte range. Commit a complete
  redacted part and cursor together. Retry a matching unpublished range once its writer
  has drained. Hold a gap, overlap or replaced stream for inspection.
- Contributors open GDB sessions. Fence transport, process, session, symbol loads,
  thread selection, execution control, breakpoints and watchpoints to the same guest
  generation. Verify stop reason, engine state and owned handles before reporting a
  mutation. On disconnect inspect before detaching or removing owned stops. An uncertain
  step or pause blocks automated continuation. Reconciliation closes only proven dead
  sessions and checks helper exit and transport closure before releasing their pins.

### 7. Kdump and analysis

- A contributor requests capture against a crashed System. Normalize the Run UUID and
  method. Bind source crash, execution, attempt, destination pair and writer before I/O.
  Require a complete matching core and verify both conditional writes, sensitivity,
  versions and digests. Publish the pair and settle together. Interrupt before either
  write, between them and before commit. An orphan pair stays private. A replacement
  can return the committed reference or collect the same verified source into fresh
  keys after quiescence. It cannot publish a stale execution or force another crash.
- Keep `postmortem.crash` and raw access contributor-only. A viewer can request
  `introspect.from_vmcore` for a redacted report. Pin the exact core and symbols. Drain
  readers before retirement. On lost authority discard output, inspect protection and
  retry only when the evidence remains available. Return redacted reports.
- Require the [retention prerequisites](../../operating/runbooks/vmcore-retention.md)
  before the first capture for a retirement proof.
  [ADR 0786](../../adr/0786-vmcore-retention-write-fence.md) records the isolated publication
  fault test that the runbook still lists as unrun.
  Verify applicability to the actual backend before activation.
  For published pairs require terminal Run, closed or abandoned Investigation, elapsed
  policy and clear jobs, writes and downloads. For abandoned attempts establish loss of
  publication authority and fence delayed writes. Test a slow conditional PUT against
  both tombstones, interrupted exact-version draining and a surviving published pair.
  Keep journal and tombstones. A disabled or unverified sweep earns no cleanup credit.

### 8. Cancellation and recovery

Check project authority and the operation's cancellation policy. Race queued cancellation
and running cancellation with dispatch and settlement. Suppress new work, retain intent
and reconcile completed or partial effects before compensation. Include last-attempt
expiry, a replacement that returns first and a predecessor that never returns.
Platform operators can request repair. Platform admins need audited reasons for emergency
teardown or release across projects. Exercise a wrong project, role and target generation
and a forced action while proof is missing. A rejected action cannot free or publish.

### 9. Teardown and reuse

A project admin, authorized emergency actor or reconciler with a recorded cleanup duty
can initiate teardown. Include failed and canceled provisioning and superseded work.
Inspect identity before destroying, then prove absence of domain, overlay, staging,
bootstrap keys, transports and temporary files. Stop on inaccessible storage or foreign
identity. Resume only the remaining owned steps after a partial destroy. Fence System
console and diagnostic artifact cleanup to exact references and versions. Preserve
protected Run evidence and shared bases. Commit discharge, terminal outcome, audit and
release of eligible occupancy together after verified cleanup. A failed System can retain
its failure verdict while cleanup completes. Attempt registration under another
name during cleanup. Try a second project before destroy, after
destroy before commit and after completion. Only the last can reuse the slot.

## Verification and release

- **#3925, ordinary CI.** Use the real queue, worker, reconciler, Postgres and versioned
  store. Keep a fixture-owned provider history and inventory outside replaceable worker
  processes. Exercise cases 4, 7 and 9 with observed live claims, stopped renewal,
  database-confirmed expiry and barriers before and after effects, before
  acknowledgement and during cleanup. Exercise late return and permanent loss.
  Require both normal controls and a failing deliberate duplicate or stale settlement.
  A missed barrier, silent fault or missing observation fails the experiment.
  Land passing controls and a way to reproduce existing violations outside the green
  selection. Preserve the failing observations for #3921.
- **#3921, ordinary CI.** Run those reproductions before each fix and land the corrected
  assertions beside it. Extend to cases 1–9 including server death, witness outage,
  reboot, mismatched identity, lock loss, races with expiry and denied cleanup. Assert
  effect counts, generations, versions, job and object outcomes, audit, ledger and
  capacity independently. Break and restore each new guarantee to demonstrate detection.
- **Assembled faults.** Through Resource capabilities exercise provision/reprovision,
  install, boot, connect (transport open), control (power, SysRq and crash) and retrieval
  (core capture). Require the expected categorized failure before the effect at 100%
  and an observed successful effect with faults off. Test each method, using its real
  System and attempt identity. #3925 exposes missing wrappers for connect, control and
  retrieval. #3921 wires them, rejects unknown or withdrawn fault configuration and
  checks configured latency too. Interrupt cleanup by barrier, outside random fault
  selection. Keep the CI fake unavailable for production placement.
- **#3922, both native lanes.** Run cases 1–9 through real operator and agent entry
  points. Exercise install twice with guest boot each time, both kernel baselines,
  each retained capability and refusal, restart and host reboot, worker loss during
  creation, capture writes and teardown, billed competing admission and final cleanup.
  Check actual libvirt and disk state, guest identity, exact store versions and access
  from a second project. Require evidence of a safe subsequent action after recovery.
  A legitimate hold passes only a designated hold assertion. Resolve it before claiming
  successful workflow completion, cleanup or reuse.

## Failure model

**Actors and deployments**

- Project users and agents, platform staff, host operator, fixed services and guests.
- The two fresh installations above and isolated ordinary CI with disposable state.

**Invariants and assets at stake**

- Tenant data, credentials, authority to change a guest, raw evidence and audit.
- Unique billing, physical occupancy, recoverable progress and truthful qualification.

**Accepted failure classes**

- An unresolved hold may cost the affected slot until operator inspection. Reuse
  under ambiguity could expose another project or destroy evidence.
- A guest unable to dump can leave only console evidence. Required kdump proof still fails.

**Covered elsewhere**

- Regression fixture #3925, fixes and install contract #3921, live cleanup #3922.
- AppArmor #3906, authority fixtures #3909, POWER host dump #3912.
- Wider proof #2803, native POWER #2818, scheduling and release gates #2819.

## Threat model

The target adds durable effect evidence inside the existing database trust boundary.
No new trust boundary or wider grant is required. Trust the managed host, identity
issuer, service owners, witness and configured backends to enforce their contracts.
Treat incoming data, including guest and debugger output, as untrusted.

- Anonymous or tenant client → server. Verify issuer, audience, principal, project,
  object and role at execution across direct and gateway calls. Conceal foreign IDs.
  Platform admin implies auditor only. Platform operator is independent.
- Server → jobs → provider. Bind the authorized target, action and generation to the
  claim. Validate inputs and owned paths against the registered Resource. Refuse drift
  before acting. Witness credentials stay separate from application roles.
- Guest, upload and debugger → storage and client. Limit inputs under existing contracts,
  validate format and identity, quarantine before redaction and resolve secrets by
  reference only at use. Log sanitized IDs and categories. Keep raw versions and bearer
  URLs out of logs, summaries and cross-project responses.
- Producer → qualification. Compare independent bindings against observed identities
  before credit. Publish sanitized evidence only. Keep untrusted PR code off privileged
  hosts. A compromised trusted host or issuer is outside this model because it can
  fabricate the underlying observations. Preserve operator custody of old installations.
