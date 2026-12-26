# 0676 — Host-wide breakdown and resources.availability breadcrumb on the at_capacity denial

## Status

Accepted (2026-09-23)

## Context

`allocations.request`'s `at_capacity` denial reports `in_use` as a bare number
(`host capacity exhausted (cap {cap}, in use {in_use})`). `_count_occupying`
(`services/allocation/admission/core.py`) counts every occupying allocation on the host
(`GRANTED`/`ACTIVE`/`RELEASING`) across **all** projects, but `allocations.list` — the denial's
only recourse (ADR-0132, ADR-0245) — returns only the caller's readable projects. An agent
denied at cap 4 with `in_use` 4 who sees 2 allocations of their own on `allocations.list` has no
way to reconcile the numbers, and no pointer to `resources.availability`, which applies the same
occupancy predicate fleet-wide (#2687; reported from the 0.5.0 ppc64le validation, where the two
unseen slots were another project's leaked allocations, #2686).

ADR-0132 decision 2 and ADR-0245's Decision both state that the host-capacity path "keeps
`[\"allocations.list\"]`" unchanged. This ADR amends that for the `at_capacity` reason only,
recording the decision `allocations.request at_capacity denial: say in_use is host-wide, break it
down, point to resources.availability` (#2687) actually made. Neither ADR's decision for any
other reason (affinity, budget, quota, generic) changes.

## Decision

For the `at_capacity` reason only:

1. **The detail states the count is host-wide.** `_denial_detail`
   (`mcp/tools/lifecycle/allocations/request.py`) rewords the prose to `host capacity exhausted
   (cap {cap}, in use {in_use} host-wide across all projects)`.
2. **The denial payload carries a disclosure-safe breakdown.** `_host_cap_check`
   (`services/allocation/admission/core.py`) computes `_OccupancyBreakdown` — the same
   `OCCUPYING_ALLOCATION_STATES` query, grouped by state and by whether the row's project matches
   the requesting project — and the denial's `details` dict carries three new keys:
   `in_use_own_projects`, `in_use_other_projects` (both `int`), and `in_use_by_state` (a
   `dict[str, int]` keyed by state value). No other project's name or id is ever included; only
   aggregate counts cross the boundary. `in_use_own_projects + in_use_other_projects ==
   in_use` and `sum(in_use_by_state.values()) == in_use` always hold, because both are derived
   from the same query result as the existing `in_use` total.
3. **`suggested_next_actions` leads with `resources.availability`.** A new
   `_HOST_CAP_NEXT_ACTIONS = ["resources.availability", "allocations.list"]` replaces the plain
   `_DENIAL_NEXT_ACTIONS` for `at_capacity`, for every caller — unlike the ADR-0245 funding
   remedies (`accounting.set_quota`/`accounting.set_budget`), `resources.availability` needs no
   elevated role, so it is not gated on `caller_is_admin`.
4. **Typing stays mixed by design.** The pre-existing `cap`/`in_use` fields stay
   stringified (`denial_details`, unchanged, ADR-0123) for envelope compatibility; the three new
   fields are plain `int`/`dict[str, int]` because nothing existing reads them as strings. A
   consumer that sums `in_use_own_projects + in_use_other_projects` and compares it to `in_use`
   must cast one side.

Every other denial reason (`affinity_denied`, `budget_exceeded`, `quota_exceeded`, generic) is
unaffected: ADR-0132 decision 2 and ADR-0245's Decision continue to govern them unchanged.

## Consequences

- An agent reading only the envelope learns that `in_use` is host-wide, how much of it is its own
  vs. every other project's (never which), the same total by occupying state, and which tool
  (`resources.availability`) shows the rest of the fleet.
- `resources.availability`'s existing fleet-wide, project-affinity-filtered view (ADR-0070) is now
  a named recourse from the denial, not just a tool an agent might discover independently.
- No schema, migration, or persistence change; `allocations.request` advertises the generic
  denial envelope `outputSchema`, so the new `details` keys invalidate no committed snapshot.
- A future reason that wants the same breadcrumb can reuse `_HOST_CAP_NEXT_ACTIONS` by name; this
  ADR governs only `at_capacity`.

## Considered & rejected

- **Stringify the three new fields to match `cap`/`in_use`.** Rejected: nothing existing reads
  `AdmissionOutcome.details` values as strings (unlike the two fixed top-level fields, which
  `denial_details` stringifies itself), and an aggregate breakdown is more naturally `int`. The
  mixed typing is recorded here instead of hidden.
- **Gate `resources.availability` on caller role, like the ADR-0245 funding remedies.** Rejected:
  `resources.availability` requires no elevated role and every `allocations.request` caller
  (`Role.CONTRIBUTOR` or above) may already call it; gating it would withhold a diagnostic from
  exactly the caller who hit the denial.
- **Also add queue-wait-time guidance to the breadcrumb.** Out of scope for #2687 (explicit
  exclusion): queue ETA / wait-time estimation is a separate, larger feature; the existing
  `on_capacity="queue"` documentation already covers the recourse this denial can offer today.

### Amendment (2026-12-25): a slot is held until its System is gone (#3941)

A slot was free as soon as its Allocation ended, although the guest, or a change that nobody had
confirmed as finished, could still use the host. The operator decided to count the slot until then,
and to report such slots apart, which partly supersedes Decision 2.

**Which slots are occupied.** One module, `services/allocation/occupancy.py`, lists the
Allocations that hold a slot, each once, however many Systems it has had. An Allocation holds its
slot:

- while it is `granted`, `active` or `releasing`; or
- after it ended, while any of its Systems may still exist.

| System | May still exist |
|---|---|
| has an unfinished change ([ADR-0902](0902-claim-begin-settle-and-recover-job-work.md)) | yes |
| `torn_down` | no |
| any other state except `failed`, also when its job has not started | yes |
| `failed`, and its last change that did anything is a completed teardown | no |
| `failed`, and its last change that did anything is another one | yes |
| `failed`, no change did anything, and no System of its Allocation was ever `ready` | no |
| `failed`, no change did anything, and a System of its Allocation was once `ready` | until a teardown job succeeds |

The last two rows judge Systems from before changes were recorded. They have one limit: an old
provision that failed before its System was ever ready counts as gone, as it does today, even if
it left part of a guest. Finding such leftovers is the leaked-domain part of #3941 (PR 3).

The host cap, the promotion of queued requests, PCIe claims, `resources.availability`
([ADR-0070](0070-fleet-availability-system-reuse.md)) and the `kdive.host.capacity.used` gauge all read
this list, so they agree. The project's quota and billing still end with the Allocation, and
`requested` still counts nowhere ([ADR-0069](0069-reservation-pending-queue-scheduler.md)).

The list is read under the placement locks, and nothing deletes old Systems or changes. It therefore
looks up only the last change of each System that may still exist on the host, with an index on
`effects (system_id, begun_at)` (migration 0215).

**The payload.** `in_use` is the number of occupied slots. The new integer `in_use_held_only` counts
those without a live Allocation. The other three fields still count live Allocations only, so both
equalities of Decision 2 become:

- `in_use_own_projects + in_use_other_projects + in_use_held_only == in_use`
- `sum(in_use_by_state.values()) + in_use_held_only == in_use`

The denial does not say whose the held slots are or why they are held. A cordon is not an
Allocation and is not counted. The field is also meant for diagnostic guests, but no production code
creates any, and their record names no host. Until such guests exist and carry a host, it contains
unfinished cleanup only; giving them a host is part of PR 3.

**Placement and changes to the host.** The gate used to decide on the host as it was read before the
lock, and capacity, cordon and removal took other locks or none. After the RESOURCE lock, placement
now locks the `resources` row with `FOR SHARE`, and decides, sizes and prices on what it reads there.
Every writer of the row waits for it and the reverse, whichever lock of its own the writer takes. A
host that stopped accepting placement during the request is refused with `configuration_error` and
the reason `host_unschedulable`. A request by kind or pool can be repeated, and the message says so.
A queued request is not refused: it goes on to its next matching host, or stays queued.

- The order is PROJECT, RESOURCE, the row, ALLOCATION. `ops.set_host_capacity` now takes the identity
  lock before the row, as pruning does.
- An inventory pass changes several hosts in one transaction, in its own order, so a promotion must
  not hold two. It tries each host in a savepoint and rolls it back if the request cannot be placed
  there. PostgreSQL then releases the advisory and row locks taken since the savepoint. PROJECT stays
  locked. The attempt had written nothing, and nothing it read or decided is used for the next host,
  which is locked, read and priced anew.
- Discovery kept its row locked while it read the local hypervisor, which has no time limit. It now
  reads first, and then locks the row and merges into what is stored by then. So nobody waits for the
  hypervisor, and a capacity set during the read stays
  ([ADR-0384](0384-refresh-discovered-resource-capabilities.md)).

**Consequences.** After a release, a new grant or promotion can wait until the teardown is saved. A
teardown that failed or was canceled, or whose result is unknown, keeps the slot until an administrator
repeats it. No quota limits such slots: the Allocation quota is free again, and a `failed` System
counts against no quota. A project operator can therefore keep slots of a shared host in use by
canceling teardowns. That is audited, and `ops.force_teardown` clears them.
Remote-libvirt refuses teardown until #3934, so a remote System keeps its slot after its lease. An
upgrade can show slots in use that were counted as free; the
[held-slot runbook](../operating/runbooks/held-host-slot.md) says how to find and clear them.

**Rejected:** taking the RESOURCE lock in every writer. That is about ten places, and a new writer
could forget it.

### Amendment (2026-12-25): a leaked domain closes its host (#3941)

A leaked domain, which [ADR-0111](0111-orphaned-domain-name-fallback-reaping.md) defines, holds no
slot, because it is unknown how much of the host it uses. Instead the whole host takes no new
placement while `resources.leaked_domains` names a domain that is being removed or that no operator
inspected. Placement checks this together with the cordon: when it chooses a host, and again under
the row lock. A host that closed in between is refused with `host_unschedulable`. `in_use` and the
other counts do not change. `resources.availability` shows such a host with `schedulable` false.

This replaces two statements of the previous amendment:

- Finding the leftovers of an old provision that failed before its System was ever ready is now done,
  as far as the leftover is a libvirt domain. It closes the host.
- Diagnostic guests get no host and are not counted in `in_use_held_only`. No production code creates
  one, and nothing removes one by itself any more
  ([ADR-0091](0091-doctor-diagnostics-model.md)). Whoever adds such guests must also count them.

It also corrects one: remote-libvirt refuses teardown until #3934 except of a System that a
provider-host authority owns.

### Amendment (2026-12-25): only an admin can keep a slot after the lease (#4017)

This replaces two sentences in the Consequences of the #3941 amendment above: "A project operator can
therefore keep slots of a shared host in use by canceling teardowns. That is audited, and
`ops.force_teardown` clears them." The operator approved the change on 2026-12-25.

**The role.** `jobs.cancel` on a teardown job needs project `admin` once the Allocation of its System
is `released`, `expired` or `failed`, whoever requested the teardown. That is the role that
`systems.teardown` needs. A lower role is refused, and the refusal names `admin`. While the Allocation
is live, `operator` is enough, as before. Other job kinds keep their rules. A job whose System cannot
be found needs `admin`.

The check asks whether the Allocation is `granted`, `active` or `releasing`, so any other state, also
one that is added later, needs `admin`. `releasing` is only set and left within the transaction of a
release, so no cancel sees it, and a crash leaves the state from before.

**The check.** Release and expiry change the Allocation under the PROJECT and ALLOCATION locks. The
cancel takes the ALLOCATION lock, reads the state, checks the role, and only then locks and cancels
the job, in one transaction. A cancel that waited for a release therefore needs `admin`, and a release
that waited for a cancel finds the job canceled. The cancel takes no lock before ALLOCATION. Whoever
locks the job row, such as a worker's claim or the reconciler under the SYSTEM lock, does not wait for
ALLOCATION afterwards, so there is no cycle.

**A cancel before the release** would have the same effect afterwards. The reconciler therefore queues
such a teardown once more when the Allocation has ended
([ADR-0435](0435-reclaim-failed-provision-artifacts.md), amendment for #4017).

**Consequences.** An admin can still keep a slot in use by canceling after the end. That is audited,
and `ops.force_teardown` still clears a slot. A teardown that failed or whose result is unknown also
keeps it, as before.

**Clarification (2026-12-25, #3941).** "The #3941 amendment above" in the amendment for #4017 means the
first of the two, "a slot is held until its System is gone".
