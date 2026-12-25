# ADR 0441 — Investigation-scoped agent-uploaded rootfs: reusable across Systems, reclaimed on investigation close

- **Status:** Accepted
- **Date:** 2026-07-23
- **Supersedes:** [ADR-0434](0434-local-libvirt-agent-uploaded-rootfs-staging.md) decisions §1
  (System-owned object + provision-time download by System key), §3 (per-System staging), and §4
  (lease-scoped teardown reclaim); the System-scoped rootfs *upload window* of
  [ADR-0048](0048-external-build-artifact-ingestion.md) §5/§6 as it applies to rootfs; and
  [ADR-0435](0435-reclaim-failed-provision-artifacts.md)'s uploaded-rootfs arms — its provision-failure
  reclaim of the staged base (§1, the `uploaded_rootfs_exists`/`staged_pre` snapshot) and its
  `systems`-owner manifest-reaper relaxation (§, the `{defined, failed}` gate) — both of which reason
  about a *per-System-private* base that no longer exists (decisions 5–6 below). ADR-0434 §2 (read-side
  checksum verify), the [ADR-0438](0438-rootfs-transport-strip-streaming-fetch.md) qcow2-magic gate, §5
  (`upload` outside `accepted_component_sources`), and §6 (dead-guard removal) are **retained**;
  ADR-0435's baseline/overlay provision-failure reclaim (per-System-private) is **retained**. It also
  **re-homes** [ADR-0439](0439-advertise-transport-encoding-upload-surface.md)'s transport-encoding
  advertisement (the `json_schema_extra`/`Field`/docstring/worked-example + the per-owner declaration-item
  schema with `accepts_encoding=True`) from the removed `create_system_upload` onto
  `create_investigation_upload` — the surface moves owner kind, unchanged in shape.
- **Depends on:** [ADR-0234](0234-external-build-default-and-contributor-role.md) (the
  investigation-close + grace reclaim model `gc_investigation_artifacts` this generalizes),
  [ADR-0048](0048-external-build-artifact-ingestion.md) (the agent→S3 upload transport and the
  `_UploadOwnerSpec`/`upload_manifests` machinery this re-scopes to a new owner),
  [ADR-0060](0060-per-system-rootfs-overlay.md) (the per-System overlay whose backing file the
  staged base is), [ADR-0017](0017-object-store-client-interface.md) (the object store).
- **Spec:** [`../specs/2026-07-23-investigation-scoped-rootfs-1502-design.md`](../specs/2026-07-23-investigation-scoped-rootfs-1502-design.md)

## Context

ADR-0434 (#743) made a `{"kind": "upload"}` local System boot an agent-uploaded qcow2, but scoped
the whole lifecycle to **one System's lease**: the object is committed `owner_kind='systems'`, the
base is staged per-System, and both are reclaimed only at that System's teardown. That has two
costs #1502 targets:

- **No reuse.** A custom debug rootfs an investigation wants to boot on several Systems — the same
  same-arch rootfs across multiple kernels, or a re-provision after a crash, grouped by investigation and
  potentially across allocations on the host — must be **re-uploaded and re-staged per System**, paying
  the multi-GiB upload + download each time. (A different-arch rootfs is different bytes and a separate
  upload, so cross-arch is outside single-upload reuse; cross-host is remote, decision 8.)
- **Fragile reclaim.** Reclaim hinges on per-System teardown. ADR-0435 (#1501) already closed the
  *failed-provision* leak — it reclaims the staged base and the uncommitted object when `provision()`
  raises, and relaxed the manifest reaper to collect a `failed` upload System. What that does **not**
  reach is a System that reaches `ready` and is then stranded without a clean teardown: its **committed**
  `owner_kind='systems'` object is exempt from every artifact-expiry reconciler, so nothing collects it.
  More fundamentally, the whole reclaim model is teardown-shaped, which is the wrong shape once one
  object is meant to outlive any single System.

The domain already has the right scope for "reusable across Systems within one debugging effort":
**Investigation → Runs → Systems**. Build artifacts are already `owner_kind='runs'` and reclaimed on
investigation close + grace via `gc_investigation_artifacts` (ADR-0234). An uploaded rootfs is
conceptually the same kind of investigation-scoped *input*.

Three facts shape the decision. (1) The `artifacts.owner_kind` column is **unconstrained free
text** (`0001_init.sql`), so a new owner kind needs no schema constraint. (2) A **System has no
investigation link** today — it is created against an Allocation, and the only System↔Investigation
path is `runs(investigation_id, system_id)`, bound possibly *after* provision. (3) A per-System
overlay keeps its **base file open as the qcow2 backing file for the guest's whole lifetime**
(ADR-0060), so a base cannot be deleted while any live overlay backs onto it — and `close_investigation`
today does **not** tear down a bound System, so a System can outlive its investigation's close.

## Decision

### 1. Own the uploaded rootfs at investigation scope, content-addressed

The committed object is written `owner_kind='investigations'`, `owner_id=<investigation_id>`, with a
**content-addressed** object key `artifact_key("local", "investigations", <inv_id>, "rootfs-"<token>)`
where `<token>` is a path/key-safe rendering (base64url, no padding) of the declared SHA-256. Content
addressing lets one investigation hold **more than one** base (multi-arch reproduce) and keys the
per-host cache by checksum. The object is SENSITIVE, exactly as before.

The **ownership and reclaim *timing*** are artifact-type-agnostic — `owner_id` *is* the investigation, so
close+grace and the TTL backstop (decision 6) apply to anything owned at investigation scope with no
`artifacts→runs→investigations` join. The **liveness *gate*** in decision 6, by contrast, is
rootfs-specific: it exists only because a rootfs base is a live qcow2 backing file. Only **rootfs** is
wired in this change; reusing a *kernel build* across Systems is a separate **install-plane reference**
problem (kernel builds are already investigation-lifetime for reclaim via `gc_investigation_artifacts`,
and an installed kernel is not a live backing file, so a future adoption would reclaim on close+grace/TTL
*without* the overlay-liveness gate — it must supply its own predicate or none, not inherit rootfs's).
That follow-up adopts the ownership and timing, not the rootfs gate. **Evidence is never written at investigation scope** — console/vmcore/pcap/boot
stay System/Run-owned — so ADR-0234's "never reclaim crash evidence" constraint holds structurally:
the new sweep only ever sees `owner_kind='investigations'`, and no evidence is written there.

### 2. Bind a System to an investigation with a nullable `systems.investigation_id`

Migration **0076** adds `investigation_id uuid REFERENCES investigations(id)` to `systems`, **nullable**
— a classic allocation-only System keeps it NULL and is unaffected by everything below — the dedicated
`rootfs_cleanup_pending_at timestamptz` marker to `investigations` (decision 6), a **partial UNIQUE index**
`artifacts (object_key) WHERE owner_kind = 'investigations'` (decision 3's finalize idempotency; partial so
it never touches existing rows of other owner kinds), and nullable `artifacts.encoding text` +
`artifacts.uncompressed_size bigint` (decision 3, the durable home for the transport encoding a
post-finalize provision needs). `systems.define`
and `systems.provision` gain an **optional** `investigation_id`; an agent working in an investigation
sets it. This is an *advisory* binding (a System belongs to an Allocation for capacity; the
investigation link scopes the uploaded-rootfs trust boundary and the close coupling), not a second
capacity owner.

Binding is validated at define/provision: a supplied `investigation_id` must name an investigation in a
non-terminal state (OPEN/ACTIVE) whose project **equals the System's own (Allocation) project** — a
cross-project binding is rejected at admission. This same-project rule does double duty: it keeps a
SENSITIVE, investigation-owned base within one project's trust boundary (no P-inv object backing a
P-sys guest), and it forecloses the *cross-project* `close(force)` deadlock decision 7 would otherwise
admit (a closer holding the investigation's project but not the System's). It does **not** remove the
intra-project role-tier constraint — `force` still needs admin on the System's project (decision 7) — so
a same-project *contributor* may still need an admin to force-close; that is a deliberate authz choice,
not a deadlock the binding was meant to erase. A
profile that references an uploaded rootfs (decision 4) **requires** a bound `investigation_id`; the two
are validated together at admission (a `{"kind":"upload"}` rootfs with no investigation binding is a
`configuration_error` naming the missing binding, never a late provision failure).

`systems.investigation_id` is **write-once**, with the NULL-at-define case made explicit: if `define`
recorded a **non-NULL** binding, `provision` must supply the **same** value or omit it (a differing value
is rejected); if `define` recorded **NULL**, the first `provision` may set it **once**, after which it is
immutable. An upload-ref profile forces a non-NULL binding at `define` (the admission invariant above), so
only non-upload Systems ever reach the NULL-at-define branch. The decision-6 gate enumerates the Systems
that reference a base by this column, so a mutable binding could silently drop a still-backing System from
the enumeration and reclaim the base under its live overlay — the invariant is enforced at admission
because the gate's correctness depends on it, not on the mere absence of a rebind tool today.

### 3. The upload window opens against the investigation, with an explicit finalize

The rootfs upload is decoupled from any System. A new `_UploadOwnerSpec` for
`owner_kind='investigations'` drives two tools that reuse the ADR-0048 `_create_upload` machinery and
`upload_manifests` table (owner `('investigations', inv_id)`):

- **`artifacts.create_investigation_upload(investigation_id, [decl])`** — accepts when the investigation
  is OPEN/ACTIVE and the caller holds its project's CONTRIBUTOR role; mints the presigned single-PUT
  (chunking rejected, ADR-0436; gzip transport-encoding accepted and stripped, ADR-0438/0439), replaces
  the investigation's manifest, and audits the grant. It carries ADR-0439's encoding advertisement — the
  `accepts_encoding=True` per-owner declaration-item schema plus the `Field`/docstring/worked-example —
  re-homed from `create_system_upload` so the >5 GiB gzip-rootfs surface does not silently regress to an
  unadvertised field.
- **`investigations.complete_rootfs_upload(investigation_id)`** — the explicit finalize (symmetric with
  `runs.complete_build`). It runs **under the investigation lock** and requires the investigation
  **OPEN/ACTIVE**: this serializes with `close_investigation` (which takes the same lock), so a finalize
  cannot land a committed row on an already-closed investigation that neither sweep would collect (the
  close-driven sweep keys on a since-cleared `rootfs_cleanup_pending_at`; the TTL backstop skips closed
  investigations). A finalize that loses the race sees the terminal state and is **rejected**
  (`configuration_error`), leaving the manifest for the re-scoped manifest reaper; a finalize that wins
  commits the row while still OPEN, and a subsequent close sets `rootfs_cleanup_pending_at` so the row is
  reclaimed. It HEADs the object for its stored checksum, **asserts the HEAD checksum equals the declared
  checksum** the `object_key` was minted from (a mismatch — a store checksum-encoding surprise — fails
  `configuration_error` at finalize rather than as a silent permanent resolution miss at every later
  provision; single-PUT makes this an invariant, asserted defensively), writes the
  `owner_kind='investigations'` `artifacts` row via **`INSERT … ON CONFLICT DO NOTHING`** against a
  **UNIQUE index on `object_key`** (migration 0076) so two concurrent finalizes (retries, or two agents)
  converge on **one** row rather than inserting duplicate rows for the same content-addressed key, then
  re-SELECTs and returns the **`checksum_sha256` handle** the agent puts in
  each System's profile. The row also **persists the transport `encoding` + `uncompressed_size`** copied
  from the manifest entry: ADR-0438 keeps those only in the ephemeral `upload_manifests` JSONB, but finalize
  deletes the manifest and provision now resolves the durable row, so without this a gzip investigation
  upload (the >5 GiB-canonical case ADR-0437/0438 serve) would lose its encoding and stage gzip bytes that
  fail the qcow2-magic gate. Migration 0076 adds nullable `artifacts.encoding` + `uncompressed_size`
  (absent ⇒ identity). Idempotent by construction; deletes the manifest. This replaces the provision-time
  `_commit_uploaded_rootfs`: the row now exists **before** any System provisions, because multiple Systems
  reference it (and resolution — decision 4 — expects exactly one row).

The System-scoped upload path is **removed, not deprecated** (`artifacts.create_system_upload`, the
`_SYSTEM_UPLOAD` spec, `_commit_uploaded_rootfs`, `_system_accepts_upload`, the
`rootfs_upload_window_allowed` policy hook, and the `systems.define` upload window). `SYSTEM_ARTIFACT_NAMES`
accepted only `rootfs`, so nothing else rode that lane. Two other modules consume the removed symbols and
are updated in the same change: the `artifacts.expected_uploads` discovery tool's `'system'` rootfs item
is **re-pointed** to an `'investigations'` item for `create_investigation_upload` (not deleted — else the
new upload path has no discovery surface), and `SYSTEM_ARTIFACT_NAMES` (`read_model`) is retired/re-owned.

### 4. Reference by checksum; resolve only within the System's own investigation

`_UploadRootfs` becomes `{"kind": "upload", "checksum_sha256": <base64>}`. The `artifacts` table has **no
checksum column** (and this ADR adds none), so resolution is **content-addressed via `object_key`**, which
already embeds the checksum: the key is `artifact_key("local","investigations",<inv>,"rootfs-"<token>)`
where `<token>` is unpadded **base64url** of the SHA-256. At provision, `_materialize_uploaded_rootfs`
transcodes the ref's canonical-base64 `checksum_sha256` → the base64url token, builds the expected key,
and looks it up pinned to the System's own investigation:

```
SELECT object_key FROM artifacts
 WHERE owner_kind = 'investigations'
   AND owner_id   = <system.investigation_id>
   AND object_key = artifact_key("local","investigations",<system.investigation_id>,"rootfs-"<token>)
```

A System in investigation *Y* can therefore only name a base **its own investigation owns** (the
`owner_id` predicate is the no-escape boundary; the derived-key match is the content address). A miss
fails fast with `configuration_error` naming the unresolved checksum. The base64↔base64url transcoding is
the single canonical mapping between the profile ref (base64, the store's stored form) and the object-key
token (base64url, path/key-safe); it is total and reversible.

### 5. Per-investigation content-addressed staging, outside `allowed_roots`

The fetch stages to `rootfs-uploads/<investigation_id>/<token>.qcow2`, still **outside**
`allowed_roots` (ADR-0434 §3 no-escape, now at investigation granularity: a staged image is never a
`local` staged-path candidate for any System). The verify (ADR-0434 §2 read-side SHA-256) and the
ADR-0438 qcow2-magic gate are unchanged. A present ~~verified~~ file is **reused**, so the base is
downloaded **at most once per host per (investigation, checksum)** and shared by every System in the
investigation — the reuse #1502 asks for. Dedup is deliberately scoped to the investigation, not the
host: two investigations on one host that upload identical bytes each stage their own copy — isolation
(decision 4) is chosen over cross-investigation dedup.

> *Amended (#1526 / [ADR-0443](0443-durable-rootfs-staging-and-reuse-recheck.md)).* "A present
> **verified** file is reused" overstated the reuse path, which was a bare `dest.is_file()` and
> verified nothing — no checksum, no format probe, no size — so a base left corrupt by a crash
> mid-stage backed every System in the investigation, with the checksum machinery skipped *because*
> the file existed. The reuse path now re-applies the ADR-0438 qcow2-magic gate on **both** sides of
> the fetch lock. Read that as a *partial re-validation*, not a verification: a checksum re-verify is
> O(filesize) on every guest start and `uncompressed_size` is an upper bound (and NULL on the
> identity path), so ADR-0443 §3 settles on magic-only and states what it does not catch.

Because the staging path is now **shared** (per-(investigation, checksum), not per-System), two sibling
Systems provisioning concurrently — the explicit goal, run as parallel worker **processes** — would both
resolve the same `<token>.qcow2`. Two guards keep this safe, layered so correctness never depends on the
lock:

- **Unique per-fetcher `.partial`** — each download writes a `<token>.<uuid>.partial` and `os.replace`s it
  onto the shared `<token>.qcow2` only after the SHA-256 + qcow2-magic verify. Two concurrent downloaders
  therefore **never** share a partial, so neither can corrupt the other regardless of the lock. This is
  the correctness guarantee — *against a concurrent reader; see the ADR-0443 amendment below for the
  host-crash case.* The fetcher unlinks its own `.partial` in a `finally` on any verify/download
  failure. A **crash-orphaned** `.partial` (a killed worker) is a SENSITIVE multi-GiB leak that no row
  owns, collected on **two** paths: opportunistically, a live fetcher — ~~holding the lock, which serializes
  downloads so no *live* sibling exists~~ — glob-unlinks any other `<token>.*.partial` on the next fetch of
  that base; and as a backstop, the reclaim sweep globs and unlinks stale `<token>.*.partial` under
  `rootfs-uploads/<inv>/` **before** the empty-dir removal (else a leftover partial keeps the dir non-empty
  forever). So a crash-orphan is bounded by the *next fetch*, not only by full investigation reclaim.

  > *Amended (#1524 / [ADR-0446](0446-flock-guarded-orphan-partial-sweep.md)).* "Holding the lock,
  > which serializes downloads so no *live* sibling exists" is a conditional stated as an invariant,
  > and it is the whole justification for the unconditional unlink. The fetch lock is a **session**
  > `pg_advisory_lock` — a property of a Postgres connection, not of the process that took it — held
  > across a download during which that connection sends nothing, so an idle-connection reap or a
  > terminated backend releases it with the owner still writing. The sweep is now gated on an
  > `flock` the live writer holds on its own partial and skips any candidate it cannot lock, so its
  > safety no longer rests on the fetch lock at all. Crash-orphan *latency* is unchanged — the kernel
  > drops an `flock` when the holding descriptor closes, including on process exit, so a killed
  > worker's orphan is already unlocked by the time a sibling sweeps it — while *reach* narrows
  > slightly: `unlink` needed only directory permissions where the new `open` needs to read the file,
  > so an `EACCES`/`EMFILE`/`ENOLCK` candidate now falls to the reclaim backstop instead of being
  > unlinked blind, each skip `WARNING`-logged (ADR-0446 §4). **The reclaim-side backstop still
  > unlinks unconditionally**, and the reflex justification for that — it runs only once no committed
  > rootfs row remains, so no live fetcher can exist — is *derived* from `rootfs_base_reclaimable`'s
  > row-state classification, which `PROVISIONING -> TORN_DOWN` and `PROVISIONING -> FAILED` falsify
  > while the detached `asyncio.to_thread` download keeps writing. Filed as **#1544**; this decision
  > is the text a reader tracing the sweep reaches first, so it must not restate the invariant
  > ADR-0446 disproved.

  > *Amended (#1544 / [ADR-0452](0452-flock-guarded-reclaim-staging-sweep.md)).* The reclaim-side
  > backstop no longer unlinks unconditionally either: it runs the same `flock` gate, through the
  > shared `providers.shared.staging_partials.unlink_partial_if_unheld`, so neither of this
  > decision's two collection paths derives its safety from state it happens to hold. Its reach
  > narrows the same way the fetch side's did, and with no backstop behind it — so a skipped
  > candidate is a `WARNING` and, when the skip is a *held* `flock`, `rootfs_cleanup_pending_at` is
  > retained so a later reclaim collects it (ADR-0452 §4).
- **Deterministic advisory lock** — to avoid the *redundant* multi-GiB download (make "written once" hold,
  not just "not corrupt"), the fetch takes a **session-scoped** `pg_advisory_lock` on its dedicated sync
  connection, held across check-and-download and released after `os.replace`, keyed via the repo's
  **session** keyspace helper `db.locks._session_lock_key(f"rootfs-fetch:{investigation_id}:{token}")` —
  the session keyspace is separately salted from the transaction-scope keyspace (`_lock_key`, used by
  `advisory_xact_lock`) precisely so a long-held session lock never collides with a per-object xact op, so
  a session-held lock must use it, not `_lock_key`. It is **not** Python's `hash()`, which is per-process
  salted (`PYTHONHASHSEED`) and would derive different keys in different worker processes, silently no-op
  the lock, and re-admit the double download. Session-scoped (not `advisory_xact_lock`, which would hold a
  transaction open across the download and trip `idle_in_transaction_session_timeout`). After acquiring, re-check for the verified `dest` (cache hit
  populated while waiting). A lock lost mid-download degrades only to a redundant download, never
  corruption (the unique partial covers it).

  > **Amended (#1520).** The "redundant download" consequence understates the worst case now that
  > both staging paths stream. A dropped session lock (an idle-timeout or recycled connection during
  > a multi-GiB transfer) lets a sibling acquire the lock and run the opportunistic sweep, which
  > glob-unlinks the first fetcher's *live* partial — that fetcher then writes into an unlinked fd
  > and fails at `os.replace`, so the degradation is a **failed provision**, not only a redundant
  > download. Correctness is unaffected: no partial is ever shared and `dest` is never an unverified
  > base. The window was the gzip path's alone; #1520 extends it to identity, and bounding the sweep
  > away from live partials is ~~tracked in~~ **closed by** #1524 /
  > [ADR-0446](0446-flock-guarded-orphan-partial-sweep.md) — the sweep now skips any partial a live
  > writer holds an `flock` on, so a lost session lock degrades to the redundant download this
  > decision originally claimed, not to a failed provision.

  > *Amended (#1526 / [ADR-0443](0443-durable-rootfs-staging-and-reuse-recheck.md)).* The unique
  > partial plus `os.replace` is the correctness guarantee against a concurrent **reader**, not
  > against a **host crash**: `os.replace` orders the directory entry, not the data behind it, so on
  > a default ext4 mount the rename can become durable while the blocks are not, leaving a
  > full-length `dest` of zeros or stale blocks that the (then unverified) reuse path handed back.
  > The publish is now `fsync`(partial) → `os.replace` → `fsync`(staging directory), the sync placed
  > at the publish point so no rejected partial pays for it. ADR-0443 §1 has the ordering argument
  > and the stated exclusion for a newly created per-investigation directory.

The fetch reads the object's `encoding`/`uncompressed_size` from the **durable `artifacts` row** (decision
3), not the deleted manifest, and strips a gzip transport encoding exactly as ADR-0438 does.

Because the base is now **shared and investigation-owned**, it is no longer "created by" the provision
that happened to stage it: an individual provision's failure path (ADR-0435 §1) must **not** reclaim it,
or a failing System A would delete the base a concurrently-provisioning or already-booted sibling B
reuses. ADR-0435's `uploaded_rootfs_exists`/`staged_pre` snapshot arm is therefore superseded — the
shared base is reclaimed **only** by the decision-6 sweep, under the liveness guard. ADR-0435's
baseline/overlay reclaim (those artifacts stay per-System-private) is unchanged.

### 6. Reclaim on investigation close + grace, with a TTL backstop, via a liveness-gated sweep

Reclaim moves from per-System teardown to **two** reconciler sweeps, mirroring the pair ADR-0234
deliberately used (`gc_investigation_artifacts` **and** its TTL backstop `gc_expired_build_artifacts`).
Adopting only the close-driven half would let a never-closed investigation accumulate SENSITIVE rootfs
objects forever — a regression against ADR-0434, whose teardown reclaim fired regardless of close — so
the TTL backstop is mandatory here too:

- **`gc_investigation_uploaded_rootfs` (close-driven)** — investigations whose **`rootfs_cleanup_pending_at`**
  (a **dedicated** marker migration 0076 adds, set at close alongside `cleanup_pending_at`) is older than
  `KDIVE_INVESTIGATION_CLEANUP_GRACE_DAYS`. It does **not** reuse `cleanup_pending_at`: that marker is
  owned by `gc_investigation_artifacts`, which clears it to NULL as soon as *its own* (`owner_kind='runs'`)
  worklist drains — immediately, for an investigation with no build artifacts. Sharing it would let the
  build sweep null the marker before the rootfs base's overlays finish draining, dropping the rootfs from
  the close-driven worklist and leaving it to the far-slower TTL backstop — defeating close+grace, the
  change's central goal. The rootfs sweep owns and clears `rootfs_cleanup_pending_at` itself, cleared only
  when its own worklist drains.
- **`gc_expired_investigation_rootfs` (TTL backstop)** — committed `owner_kind='investigations'`,
  `retention_class='rootfs'` objects older than `KDIVE_INVESTIGATION_ROOTFS_RETENTION_DAYS` whose
  investigation was **never** closed. (`retention_class` is only an S3-lifecycle label, not an enforced
  expiry — ADR-0234 Context — so the reaper enforces the wall.)

Both are deferred, audited, drain-and-retry, and reclaim **per checksum**, with the object + row +
staged file for one checksum reclaimed **on a gate with two conditions, *both* required for every bound
System that references the checksum**: (a) its per-System overlay file is **absent** on the host (the
backing-file hazard — a filesystem probe), **and** (b) it is **not** in a pre-overlay or re-materializing
non-terminal state — `defined`, `provisioning`, `reprovisioning`, or `restoring` — each of which can read
or re-create against the base with the overlay momentarily absent (the ADR-0435 `provisioning`-exclusion
hazard, generalized to every state whose handler re-materializes the base). When both hold, reclaim in a
**pinned order that never strands the file**: delete the object, then **unlink the staged base** under
`rootfs-uploads/<inv>/`, and **only then** delete the `artifacts` row (fail-loud-in-txn, ADR-0234/0434).
Both the object delete and the unlink have the **same fault contract**: an already-absent target (S3 404,
filesystem `ENOENT`) is **success**; any **real** fault (a non-404 store error, a real unlink error)
**defers the whole checksum** (`drained=False`, row kept) *before* the row delete — so a genuine
object-store fault never lets the sweep continue on to drop the row while the SENSITIVE object survives
(which would orphan it beyond any reaper, since the row is the only worklist/download handle).
"Best-effort" here means "404-tolerant", **not** "continue past a real fault". The row is the worklist
anchor, so removing it **last** guarantees a failed object-delete or unlink never orphans a SENSITIVE
object/file with no row. Idempotency + defer-on-fault together make every partial failure converge: a
next pass finds the already-done steps absent (success) and completes the row delete, rather than wedging. Gate fails → skip
the checksum this pass (`drained=False`, retried next); remove the empty `rootfs-uploads/<inv>/` dir once
drained. Condition (b) matters mainly for the TTL backstop, which fires on never-closed investigations with
no close-time block; the close-driven sweep already sees no `defined`/`provisioning` System because
default close blocks on them (decision 7). Condition (b) is the one place the gate trusts *state* rather
than the overlay probe, so its allowlist is a **named constant co-located with the `SystemState`
definition**, guarded by a **structural CI test that fails when a new non-terminal state is added without
being classified** as base-re-materializing (in the set) or not — so a future state that re-creates the
base with its overlay momentarily absent cannot silently escape the gate and have its base unlinked under
an about-to-open backing file.

**Referencer enumeration.** A System is bound to an investigation by `investigation_id`, not to a
checksum, and one investigation can own several bases (multi-arch) while a bound System may reference a
`catalog` rootfs or a different checksum. The gate must therefore run over exactly the Systems that
reference **this** checksum, not all bound Systems (else one unrelated live System would pin the base
forever). For checksum *X* the sweep selects `systems WHERE investigation_id = <inv> AND state <> 'torn_down'`,
parses each `provisioning_profile`'s rootfs ref, and keeps only those whose ref is
`{"kind":"upload","checksum_sha256": X}`; a profile that is unparseable, has no rootfs, or references a
`catalog`/`local`/different-checksum rootfs is **not** a referencer of *X* and is skipped. For each real
referencer it derives the overlay path from `overlay_path(system_id)` (`<ROOTFS_DIR>/<id>-overlay.qcow2`)
and stats it for condition (a). These sweeps read host files from the reconciler, which **already** does
host-FS access — `console_rotation` `os.stat`s each System's console log, deliberately built to tolerate a
**non-co-located** reconciler by degrading gracefully **per pass**. The rootfs sweeps reuse that model, not
a startup co-location gate:

- **Per-pass, fail-closed probe (no startup registration gate).** Each pass checks `ROOTFS_DIR`/`UPLOADS_DIR`
  accessibility. Condition (a) distinguishes *"`ROOTFS_DIR` accessible, this overlay file missing"* (overlay
  gone → reclaimable) from *"`ROOTFS_DIR` itself absent/inaccessible"* (**defer the whole pass**, retried
  next pass — never read a missing root as "all overlays gone"). A reconciler that cannot see the host FS
  reclaims **nothing** (defers every pass) rather than unlinking bases under live guests — fail-safe — and a
  host that *gains* the dirs later reclaims without a restart (unlike a one-shot startup gate).
- **Directory existence is the co-location signal — the reconciler does NOT ensure-create.** The probe's
  safety rests on `ROOTFS_DIR`/`UPLOADS_DIR` being **absent** on a reconciler that does not share the guests'
  filesystem, so `os.stat` fails and the pass defers. The reconciler therefore must **not** `mkdir` these
  roots at startup: a force-created *empty* dir on a non-co-located reconciler would make the probe read
  "accessible", every overlay then stat as absent, and the sweep delete SENSITIVE bases still backing live
  guests on the real host. The dirs are created lazily by the co-located provision path (`storage.py`), so a
  host with anything to reclaim already has them; a pristine, never-provisioned host has no committed base to
  reclaim, so deferring until its first provision creates the dirs is harmless.
- **Topology.** For local-libvirt (single-host M0/M1) the reconciler is host-local, so its dirs exist once it
  has provisioned and reclaim runs; a split reconciler/libvirt-host topology has no such dirs and simply
  defers rootfs reclaim (consistent with `console_rotation`'s own non-co-location tolerance) until the
  deferred remote lane (decision 8) designs remote reclaim. Local-libvirt reclaim therefore **requires** the
  reconciler be co-located with the guest host — the fail-closed probe enforces this rather than assuming it.

The **backing** hazard keys on overlay-file absence, **not** System state, because the overlay *is* the
exact thing that holds the base open as a qcow2 backing file (ADR-0060) — no state value is a faithful
proxy. In particular a `failed` System is terminal but per ADR-0435 can never run teardown
(`failed -> torn_down` is not a legal edge) and is excluded from the reconciler's orphan teardown
(`repair_orphaned_systems` treats `failed` as terminal), so its row persists indefinitely; keying the
backing hazard on state would let a single `failed` System pin the SENSITIVE base **forever**, defeating
even the TTL backstop. Overlay-absence lets the base drain the moment ADR-0435's provision-failure
reclaim removes the `failed` System's overlay. The narrow state read in condition (b) is only the
pre-overlay *read* window (`defined`/`provisioning`), never terminal-ness — so it does not reintroduce
the failed-System pin. The gate is a point-in-time probe, not a persistent refcount (a stale read only
defers one pass); keeping the object+row and file on one gate means a bound System that must
re-materialize (reprovision, or a host base lost to a disk fault) always finds the object present to
re-download.

> *Amended (2026-12-25, #3941, [ADR-0435](0435-reclaim-failed-provision-artifacts.md)).* The
> reconciler's orphan teardown now includes a `failed` System whose Allocation has ended. The System
> stays `failed`, so its row still persists indefinitely and the decision above does not change.

The per-System teardown rootfs reclaim (ADR-0434 §4) is **removed**, and so is ADR-0435's
provision-failure reclaim of the (now shared) base (decision 5). #1501's *failed-provision* orphan was
already closed by ADR-0435; what this removes is the residual **committed-object** exemption. The
upload-manifest reaper's `systems` arm (ADR-0435's `{defined, failed}` relaxation) is **re-scoped to
`investigations`**: it reaps a stale investigation upload window's uncommitted object + manifest past its
deadline, gated on the investigation being **terminal** (`closed`/`abandoned`).

**Accepted residual — uncommitted uploads on a never-closed investigation.** The reaper's terminal gate is
deliberate: `complete_rootfs_upload` finalizes on any OPEN/ACTIVE investigation without re-checking the
manifest deadline, so a slow-but-legitimate agent may finalize a past-deadline window — reaping an OPEN
investigation's window would race that finalize and yank the object out from under it. The cost is that a
PUT-but-never-finalized upload (an agent that crashes or abandons between the PUT and finalize) on an
investigation that is **also never closed** has no reaper backstop and no committed `artifacts` row, so the
committed-object TTL backstop (which enumerates rows) never sees it either — the SENSITIVE uncommitted object
lingers in S3 until the investigation is eventually closed (which reaps it). This is bounded to the
never-finalized-and-never-closed case and self-heals on close. Closing it fully (a deadline-governed reap of
uncommitted objects independent of investigation state, plus a past-deadline-manifest observability signal)
is a follow-up, since it trades against the slow-agent-finalize window above and is a behavioral-contract
choice beyond this change's scope.

### 7. Investigation close will not leave its bound Systems running

`close_investigation` gains bound-System coupling, scoped strictly to Systems with
`investigation_id = <this investigation>` (NULL-investigation Systems are untouched):

- **Default:** if any bound System is in a non-terminal state, close **fails** with a
  `configuration_error` listing them and refuses — the investigation stays OPEN/ACTIVE.
- **`close(force=True)`:** **all-or-nothing.** `force` requires admin on the bound Systems' project. Every
  bound System shares the investigation's project (the same-project binding invariant, decision 2), so this
  is a **single per-project admin check** — either the caller has it (all pass) or not (all fail); there is
  no per-System admin variance. The all-or-nothing order still matters for the **enqueue step**: validate
  admin, then enqueue *all* teardown jobs and close (set both markers — `cleanup_pending_at` for the
  build-artifact sweep, `rootfs_cleanup_pending_at` for the rootfs sweep, decision 6) in one transaction,
  so an enqueue error on one of several teardowns aborts with **zero** enqueued and the investigation
  unchanged, never leaving some Systems reaped while nothing closed. `force` is `_ADMIN` because a System
  teardown is `_ADMIN` (`systems.teardown`, exposure.py) while `investigations.close` is `_CONTRIBUTOR` —
  same tier, so `force` is not a contributor→admin escalation backdoor.

The role tiers mean the same-project binding rule (decision 2) forecloses only the *cross-project*
deadlock, not an intra-project one: a same-project **contributor** who opened the investigation can
neither default-close it (a live bound System blocks) nor `force`-close it (force needs admin), and must
have an admin `force`-close or tear the Systems down first. This is the deliberate cost of keeping
force-teardown at its existing destructive-op tier rather than lowering it through the close path; it is
not a new escalation. Force teardown is async, so a just-force-closed investigation may briefly carry
`cleanup_pending_at` while teardowns drain; the decision-6 overlay-absence gate keeps base reclaim safe
across that window. The two mechanisms compose: close removes the *root cause* (Systems outliving close),
the gate is the *safety net*.

### 8. Remote-libvirt (#1433/ADR-0440) stays per-System-lease for now

Remote's supplied base is a libvirt **volume** on a remote host, not an object-store artifact row, and
is reclaimed by `delete_volume` at teardown (ADR-0440). Bringing it to investigation scope is a
separate, larger change (remote has no `owner_kind` row for the sweep to see and the staging host is
not the reconciler host). It is a **follow-up**; this ADR changes local-libvirt only, and the ADR-0428
parity waivers stay accurate.

## Consequences

- One agent upload provisions **>1 System in the same investigation** with no re-upload, and the host
  base is fetched **at most once per host per (investigation, checksum)**. The #1502 acceptance criteria
  are met for local-libvirt.
- Reclaim is **investigation-close-driven with a TTL backstop**, closing the residual #1501 exposure
  ADR-0435 did not reach — a committed object on a `ready`-then-stranded System. Both sweeps are
  overlay-gated, so retention is bounded **provided overlay files drain** (the common path: teardown or
  ADR-0435's reclaim removes them). The one exception is an overlay that neither could remove
  (ADR-0435's unlink is best-effort) on a never-closed investigation: it pins its SENSITIVE object until
  an operator drains the marker (see the residual). Outside that case no `owner_kind` is left exempt from
  a reaper. The object and its host base share one lifetime and one liveness gate, so a live-referenced
  System can always re-materialize.
- Cross-investigation isolation is **stronger and simpler to reason about**: the SQL resolution
  predicate (decision 4) is the boundary, backed by per-investigation staging (decision 5).
- **New migration** (0076, `systems.investigation_id` + `investigations.rootfs_cleanup_pending_at`),
  **new MCP surface**
  (`artifacts.create_investigation_upload`, `investigations.complete_rootfs_upload`), **removed MCP
  surface** (`artifacts.create_system_upload`), a **new close parameter** (`force`) with a new refusal
  path, **two new reconciler sweeps**, and a **new setting** (`KDIVE_INVESTIGATION_ROOTFS_RETENTION_DAYS`,
  reusing `KDIVE_INVESTIGATION_CLEANUP_GRACE_DAYS`). This is a larger blast radius than ADR-0434 by
  design — it is a re-scope, not a bugfix.
- Not an AI surface (no LLM/prompt/retrieval/classifier), so no eval plan is required.
- **No backfill — pre-1.0, fresh DBs.** Migration 0076 adds a nullable column only; it does not re-own
  pre-existing `owner_kind='systems'` rootfs objects, and the new sweep filters strictly on
  `owner_kind='investigations'`. Removing the teardown reclaim therefore *would* strand any already-committed
  systems-owned rootfs object. This is safe **only** because KDIVE is pre-1.0 greenfield (no deployed
  instance holds such objects), which is also what makes the `create_system_upload` removal and the
  profile-ref change acceptable. If that assumption ever fails, a one-time reaper of legacy systems-owned
  rootfs objects is required before this lands; it is out of scope here on the stated pre-1.0 assertion.
- **Residual — cross-investigation identical rootfs is not deduped.** Two investigations on one host that
  upload the same bytes each store the SENSITIVE object and stage the base separately (isolation over
  dedup, decision 4/5). An operator opening a fresh investigation per kernel version while reusing one
  debug rootfs pays per-investigation storage/bandwidth; a shared cross-investigation cache is rejected on
  the trust boundary.
- **Residual — TTL-path TOCTOU is fail-closed.** On a never-closed (OPEN/ACTIVE) investigation, a System
  bound with a checksum *after* the TTL sweep enumerated its referencers is unseen; if nothing else pins
  the base, the sweep may reclaim it, and that System's later provision fails resolution with
  `configuration_error` (re-upload needed). This is fail-closed — a spurious re-upload, never a boot on
  stale bytes or corruption — and the retention TTL is days, so the window is narrow; not guarded further.
- **Residual — advisory System→Investigation binding.** `systems.investigation_id` is nullable and not a
  capacity owner; a System still belongs to an Allocation. A profile referencing an uploaded rootfs
  requires the binding, but the column itself permits NULL, so the "upload ref ⇒ binding present"
  invariant is enforced at admission, not by the schema.
- **Residual — object-store reclaim is best-effort.** As in ADR-0234/0434, a store fault leaves an
  object the sweep retries next pass; the `artifacts`-row delete (the download handle) is fail-loud.
- **Residual — a genuinely-orphaned overlay defers its base.** A base is reclaimable only once no
  referencing System's overlay file remains. In the normal path teardown (or ADR-0435's failure reclaim)
  removes the overlay and the base drains. If an overlay is left on disk that neither teardown nor
  ADR-0435 could remove (e.g. a `failed` System whose overlay reclaim itself failed), the base is deferred
  — correctly, since deleting it under a present overlay would corrupt it — and both sweeps surface it as
  an un-drained marker for an operator, the same way a stuck `gc_investigation_artifacts` marker does.
  So the TTL backstop bounds SENSITIVE-object retention only when overlays drain; a permanently-orphaned
  overlay retains its object indefinitely. That is a reasonable thing to **alert** on (implementation may
  add a metric on the un-drained marker) rather than leave silent.

## Considered & rejected

- **Reuse `owner_kind='runs'` (own the base on one Run).** Rejected: a base shared by Systems across
  sibling Runs would be "owned" by one arbitrary Run, misdescribing the sharing scope, and the
  `gc_investigation_artifacts` join reclaims on *that Run's* investigation close — fine when it is the
  same investigation, but the semantics lie. `owner_id = investigation_id` makes the owner equal to the
  sharing scope and removes the join.
- **Own at Allocation scope (the link the System already carries).** A System is created against an
  Allocation, so allocation ownership needs no migration, no `investigation_id` column, and no write-once
  binding — the cheapest scope on paper. Rejected: it is too narrow for the reuse #1502 targets. The
  in-scope reuse (same-arch rootfs across multiple kernels, or a re-provision after a crash) can span
  **more than one allocation** — a crash-and-re-provision or a fresh System is a new Allocation — and an
  Investigation is precisely the domain object that groups Runs/Systems *across* allocations. An
  allocation-scoped base could not be shared by those cross-allocation Systems, so the migration +
  write-once binding buys the scope that matches the sharing pattern. (The rejection rests on the
  cross-allocation grouping, not on cross-host or cross-arch reuse — both outside this scope.)
- **Keep `owner_kind='systems'` and add a shared content-addressed host cache only.** Rejected: it
  delivers download reuse but not *object* reuse (still one committed object per System), keeps the
  teardown-only reclaim and the #1501 orphan, and a cross-System shared cache would break ADR-0434's
  per-lease isolation without the investigation boundary to replace it.
- **Resolve the investigation from the driving Run at provision instead of a `systems` column.**
  Rejected: Systems are provisioned independently of Runs (a Run may bind *after* provision), so there
  is often no Run in scope at materialize time; there is nothing to resolve against.
- **Self-describing reference `{"investigation_id":…, "checksum_sha256":…}` with project-scoped authz.**
  Rejected: it avoids the migration but relaxes the boundary from *cross-investigation* to *cross-project*
  (two investigations in one project could share a base). #1502 asks to keep cross-investigation
  isolation; the nullable column buys the stronger boundary for one migration.
- **Content-addressed persistent refcount for base reclaim.** Rejected: it enables slightly-earlier
  reclaim of an unreferenced base mid-investigation, at the cost of stored refcount state and
  decrement-vs-new-reference races, for marginal benefit while the investigation is open. The
  point-in-time overlay-absence probe at sweep time gives the same safety with no stored state.
- **Gate base reclaim on `systems.state` (`torn_down`) instead of overlay-file absence.** Rejected: a
  `failed` System is terminal, can never reach `torn_down` (`failed` is a state-table sink), and is
  excluded from `repair_orphaned_systems`, so a state gate would let one `failed` System pin the SENSITIVE
  base **forever** — defeating even the TTL backstop and reintroducing the exact leak this ADR closes.
  Overlay-file absence is the true safety condition (the overlay is what holds the base open), drains a
  `failed` System the moment ADR-0435 reclaims its overlay, and needs no faithful state proxy.
- **Let a running System outlive its investigation's close (naive close + grace).** Rejected: the
  overlay backing-file dependency means the sweep could delete a base under a live guest. Blocking close
  on bound live Systems (with `--force` to reap) fixes the root cause; the liveness guard covers the
  async-teardown window.
- **A `CLOSING` investigation state for force-reap.** Rejected for this change as heavier than needed:
  it gives the strongest "CLOSED ⇒ no live Systems" invariant and removes the liveness guard, but adds a
  new state + a reconciler transition. Block-by-default + `--force` + the guard reaches the same safety
  with no state-machine addition; the `CLOSING` state stays available if a future need justifies it.
- **Bring remote-libvirt (#1433) to investigation scope in lockstep.** Rejected here: remote's base is
  a libvirt volume with no `owner_kind` row and a non-reconciler staging host; it is a separate design.
  Filed as a follow-up so remote and local re-converge deliberately, not by forcing an ill-fitting model
  now.
- **Gate ADR-0435's per-call failure reclaim of the shared base on the liveness predicate (keep the
  arm).** Rejected in favor of removing it outright (decision 5): an investigation-owned base is not a
  provision's to reclaim at all, so a liveness-gated per-call unlink would duplicate the sweep's job and
  add a second place the same shared object is deleted. Sweep-only reclaim keeps one owner of that
  decision.
- **Fix only the #1501 residual leak, defer reuse (minimal path).** A cheaper change closes just the
  committed-object exemption — give the systems-owned rootfs object a TTL, or add an `owner_kind='systems'`
  rootfs arm to the existing artifact-expiry reaper — with no migration, no removed MCP surface, and no
  profile-ref break. It is honest to record that this **fully satisfies the reclaim-completeness half** of
  the Context (the teardown-shaped reclaim leak), so that half does *not* by itself justify the larger
  blast radius. Rejected because it cannot deliver the **other** half — reuse — which genuinely needs an
  owner scope above the System: the *object*, not just the download, must be shared across Systems, and no
  reaper tweak provides that. The coupling of the migration + removed MCP surface + profile-ref break to
  the reuse goal is therefore a deliberate, visible trade: they are the cost of reuse, not of the leak fix.
  The reaper arm stays a valid standalone option if reuse is ever descoped.
- **Do nothing.** Rejected: the per-System model's re-upload cost is the primary motivation, and its
  reclaim is teardown-shaped — the wrong shape for an object meant to outlive any single System. (ADR-0435
  already fixed the *failed-provision* orphan; #1502 is about reuse and the residual committed-object
  exemption, not that orphan.)
