# Deliver the 0.6.0 architecture decision

**Goal.** Publish the approved
[architecture](../specs/2026-12-20-minimum-architecture-3920-design.md)
and the ordered handoff from deterministic tests to release evidence in #3920.

**Architecture.** Existing services share a durable ownership rule. The worker witness
establishes termination and the local provider establishes the state of external effects.
Admission retains occupancy until cleanup is proved.

**Stack.** Markdown decision records and repository documentation guards.

Expected implementation size: 3–6 changed lines (L) — one index paragraph outside the design set.

The L assessment covers the release decision spanning six traces and both native lanes.
Its substance is the design set itself. This estimate excludes that set and downstream code.

## Global Constraints

- Fresh Fedora 44 host and matching ready guest on local libvirt, x86_64/KVM and
  ppc64le/KVM-HV. Use Python 3.14, existing project dependencies and systemd.
- Keep HTTP MCP, OIDC, Postgres, versioned S3 and caller-built kernels.
- No migration from existing deployments, compatibility path, new provider, daemon,
  public recovery API, architecture or product workflow. Leave prior data in operator custody.
- Preserve project and platform grant separation, redaction, audit and native proof per lane.

## File map

- `docs/adr/0883-minimum-0-6-0-architecture.md` records the choice, cost and alternatives.
- `docs/workflow/specs/2026-12-20-minimum-architecture-3920-design.md` owns the approved
  scope, authority, operation cases 1–9 and failure and threat models.
- `docs/workflow/plans/2026-12-20-minimum-architecture-3920.md` owns sequence and gates.
- `docs/README.md` already links the evidence. Add the route to the decision and plan.
  The [code map](../../design/top-level-design.md) remains the authority on shipped behavior.

## Task 1. Connect the decision to its evidence

**Interfaces.** Readers of `docs/README.md` follow links to the specification and plan
above. The specification links [ADR 0883](../../adr/0883-minimum-0-6-0-architecture.md).
No callable or generated interface changes.

**Verification**

- Mode: focused-test. Exercise the ADR lifecycle in `scripts/guards/check_adr_status.py`.
  A draft keyword must fail. Restore Proposed and run `just adr-status-check` for exit 0.
  Stage the new record and run `just records` for exit 0 with no new shape warnings.
- Mode: focused-test. Exercise the tracked links with `scripts/check-doc-links.sh` via
  `just docs-links`. A stale decision target in the staged paragraph must name the
  broken link and fail. Correct it and require exit 0 and `markdown links resolve`.
- Mode: task-test-not-applicable. A reviewer must decide whether the tradeoffs,
  recovery decisions and release assignments faithfully implement the three operator
  answers. No executable consumer interprets that prose. Compare cases 1–9 with the
  handoff below and the signed-off
  [scope](https://github.com/randomparity/kdive/issues/3920#issuecomment-7897952333).

1. Review the design set together against the original requirements, then verify the
   file map and decisions against the approved scope.
2. After the interruption evidence in `docs/README.md`, stage the proposed paragraph
   with a missing decision target and run the link check above. Use this text with
   inline links to the mapped design and plan files relative to the docs directory.

   `For the approved 0.6.0 target, read the`
   `[release design][target-design] and`
   `[delivery plan][target-plan].`
   `Current support remains in force until implementation.`

3. Stage just the corrected index. Run the checks above, `just docs-paths`,
   `git diff --cached --check` and `prek run`. Require exit 0 for each.
   Inspect the staged diff, then commit the index. To withdraw the draft before
   publication, revert only these decision commits and their index links.

## Downstream implementation order

This section assigns later issues. It authorizes no product edits in #3920.
The [runtime inventory](../../development/0.6.0-runtime-ownership.md) links existing
callers and tests. Preserve their checked behavior unless the decision replaces it.

1. **#3925 before production.** Extend the ordinary CI test fixtures for cases 4,
   7 and 9. Drive the assembled fake through Resource binding. Demonstrate that the
   harness fails on unobserved requested faults, duplicate calls hidden by replacement,
   bad publication and early grant. Use explicit barriers, independent history, both
   worker outcomes and real backend cleanup. Record current failures for #3921.
   In case 7 the current fake admits only `host_dump` for core retrieval. Use this
   synthetic path to test retrieval and publication. Give no kdump admission credit.
2. **#3921 before candidate proof.** Split into ordered reviewable children under
   #3917 before implementing where necessary. For each step reproduce the gap with
   the fixture or a deliberate violation, restore, fix and keep the passing regression.
   Stop on an unobservable transition. Do not activate a partial deployment.
   - First align the fake and capability parser in `providers/fault_inject` with
     the six fault planes under Verification in the spec. Validate errors before
     placement. Confirm fault-off behavior and independent counts. Before retiring
     the synthetic host dump, show that an admitted `vmcore.fetch` kdump request
     reaches the configured retriever with faults on and off. Count refusals separately.
   - Establish the shared service transaction and durable intent in `services` and
     `db` under `src/kdive`. Retain applied migrations intact. Bind worker claims
     and witness recovery in `jobs/queue.py`, `jobs/worker.py` and
     `processes/lifecycle/systemd`. Exercise cases 1, 2 and 8 including outage.
   - Route System admission, dispatch, compensation, release, expiry, orphan cleanup
     and promotion through the shared decisions. Replace separate handler settlement
     and unlocked occupancy assumptions together. Prove cases 2, 4, 8 and 9 before
     extending deployment. Keep the host drained on failed proof.
   - Bind manifests, build uses, installation, boot, control and debug ownership.
     Fence capture, analysis, publication, signed access and retention in the catalog,
     worker and reconciler paths. Prove cases 3–8 and repeat teardown after each
     operation. Include concurrent slow transfers and missing witnesses.
   - Remove deferred registrations, ports, provider/config options, unsupported
     deployment paths and obsolete recovery branches. Change server and job assembly
     together with provider composition. Verify fresh role provisioning, startup
     and rejection before side effects. Align the qualification contract below
     alongside each surface change to keep the registry guard green.
   - Reconcile the ADR 0786 proof with the retention runbook and identify the
     exact backend build and conditional publication evidence required for activation.
   - Update the install and operating guides, generated resources, prompts, role
     matrix, CLI, tool reference and architecture. Reconcile affected earlier ADRs
     under the [ratification rules](../../adr/README.md) and accept 0883 only at
     completion. A partial rollout keeps this target Proposed.
3. **#3922 after alignment.** Verify the installed revision of each role, run the
   cases on each exclusive clean lane and repeat installation with confinement.
   Before the first capture, have the operator verify applicable backend proof,
   the empty catalog and namespace and stopped old producers. With roles stopped,
   import the fresh baseline under the runbook and obtain activation authorization.
   Missing evidence blocks retention and the associated cleanup proof.
   Prove reboot and worker replacement with preserved evidence, check that no
   unauthorized cleanup ran and account for remaining holds. Stop placement on failure
   and preserve state for diagnosis. Transfer only compatible results to qualification.

## Qualification changes and owners

At `5fd37dbb0` use the [#3918 inventory](../../development/0.6.0-workflows.md)
and [qualification rules](../../development/coverage-qualification.md) as the baseline.
The old 6,998 cases remain binding until the approved contract changes land.
Use this sequence within #3921 before gathering qualifying results.

1. **Product and inventory owners in #3921** narrow support declarations, discovery,
   registrars, catalog and provider capabilities at their source. Restrict admission
   and proof to exact Fedora 44 host and guest identities and observed native accelerator.
   A family name alone cannot qualify a lane.
2. **Qualification maintainers in #3921** change `scripts/coverage_campaign/contract.py`,
   `scripts/coverage_campaign/obligations.toml`, inventory readers, bindings, validators
   and producer assertions with those inputs. Compare old and new expanded IDs.
   Explain withdrawals and replacements by the approved scope. Require a mapped owner,
   producer and expected outcome for each surviving and new case. Keep these eight
   categories separate.

   - **6,912 tool cases.** Recompute from the retained tool census. Remove remote,
     authority and withdrawn option variants. Preserve direct, gateway and CLI proofs,
     functional and rejection cases, applicable recovery configurations, tenant denials
     and POWER refusals. Retain guest and role bindings for guest-observing tools.
     Add explicit denial checks for withdrawn operations outside live success counts.
   - **21 image smoke cases → 2.** One staged ready image per native architecture.
   - **24 deep cases → 4.** One local Fedora pair per architecture times stable and
     longterm kernels, with module, boot identity and reconnect assertions.
   - **5 clean and repeat installs → 2.** Keep Fedora x86 and POWER. Require installed
     units, real identity and storage integration, worker witness and confined boots.
   - **24 failure/resource cases → 12 base cases.** Keep worker interruption, lost
     reply, backing-service loss, scarce CPU/RAM, disk exhaustion and slow boot per
     native lane. Bind additional observations for cases 1–9 to explicit assertions
     or new cells. Test early release on both seeded and active billed capacity.
   - **2 remote quiescence cases → 0.** Require local quiescence within recovery proofs.
   - **8 corpus cases → 8.** Two broken/fixed pairs on each native architecture.
   - **2 foreign TCG cases → 0.** Do not count emulation as native proof.

3. **#3921** verifies the regenerated matrix, mapped executable nodes and documentation
   with `just coverage-check` and ordinary CI, including negative tests for omitted,
   extra, mismatched or downgraded obligations. Check outcomes against an independent
   expected inventory. Record the new count and matrix digest. A green mapping gives
   no live credit. Remove no case solely because its fixture failed.
4. **#3922 → #2803 and #2818.** Freeze expected candidate SHA, role revisions,
   matrix and input hashes before execution. Record sanitized outcomes, host, guest,
   accelerator, kernel source, config, compiler, build ID, image and artifact identities,
   ordered effects and cleanup. Reject stale or unknown revisions. #2803 owns the
   wider run and #2818 batches real POWER verification after x86. Keep unsupported
   outcomes only for reviewed refusal cases. Preserve blocked or failed results.
5. **#2819 after #2818.** Measure capacity and cadence. Before enforcement require a
   full pass on both architectures with zero failed, blocked or missing required cells.
   Reject omission, skip, duplicates, unexpected results, wrong SHA, changed fixtures
   and scenario failure. Prove a successful dry run. Apply the same evidence decision
   to source and tagged image releases and reruns. Keep signing, digest order and edge
   policy. A built container gives no live deployment credit.

Milestone 23 keeps its native POWER exit. Before collecting results, #3917 coordinates
the scope updates with #2803, #2818 and #2819. Reschedule deferred-only work including
#3845, #3846, #3849, #3850, #3906, #3909 and #3912 to the next applicable hardware
Milestone. Keep the POWER portions of mixed items such as #3844 and #3847 that still
apply. Review each remaining linked failure against the new scope. Keep verification
labels intact, including both on #3906. Scope removal gives no closure credit. Only
recorded tests on the specified hardware satisfy those labels. This plan changes no
tracker assignments.
