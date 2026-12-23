# Plan: keep claim history and reserve steps

**Goal:** give #3940 the order, interfaces and proofs for CR-1 and CR-2 in the
[specification](../specs/2026-12-23-claim-reservation-3976-design.md).

**Architecture:** the claim function records each charge. `dequeue` hands that exact record to the
handler. The shared service reserves a step against it.

**Tech stack:** the existing Python 3.14, psycopg and Postgres. No new dependency.

Expected implementation size: 900–1600 changed lines (M) — one migration, the queue, worker and
service edits, and the TR-1, TR-2 and TR-4 sites below, most of which share helpers. The band is the
frozen design complexity; test migration accounts for most of the range.

This issue changes documents only. The tasks below run under #3940.

## Global Constraints

- Fresh 0.6.0 installations only. Preserve applied migrations. Keep the deployment inactive until
  the last handler reserves through CR-2.
- Keep provider ports, `ProviderInvocation`, `Job`, tool responses and the `jobs` columns unchanged.
- Prove with `fault_inject` first. Provider calls stay outside transactions.
- Follow the #3921 test rules: no compatibility path, optional check or fabricated evidence.

## Files

| File | Change |
|---|---|
| New migration, number assigned to #3940 | Attempt, step and link tables; claim-function edit; reservation lock function; grants |
| `src/kdive/jobs/queue.py`, `src/kdive/jobs/models.py` | `ClaimedJob` from `dequeue`; `JobHandler` accepts it |
| `src/kdive/jobs/worker.py` | Carry `ClaimedJob` from claim to handler |
| Shared service module, named by #3931 | `reserve`; removes direct dispatch decisions from handlers |
| `src/kdive/jobs/handlers/` | Reserve before the first effect |
| Tests listed by the script | TR-1 to TR-7 |

## Task 1: record the claim (CR-1)

**Interfaces:** produces `ClaimedJob(job: Job, claim: JobClaim)`, both frozen. `JobClaim` has
`job_id`, `generation`, `admitted_at`, `attempt`, `invocation`, `claimed_at` and `lease_deadline`.
`dequeue` returns `ClaimedJob | None`.

1. Extend the two controls named in the specification with their record assertions. Run them and
   see them fail because no record exists.
2. Add the tables. Edit the installed claim function through `pg_get_functiondef`, as migration
   0150 does, and stop on an unexpected shape. Copying the body from 0112 would drop later fences.
3. Read the record back inside `dequeue`'s transaction and carry it through the worker.

**Verification** (`Mode: focused-test` for each contract)

- History and charge: `tests/jobs/test_queue.py`, including two claimers and T14's recycled job.
  Red: no record. Green: `uv run python -m pytest tests/jobs/test_queue.py -q`.
- Rollback and lost reply (T1, T2): `tests/jobs/test_worker.py`. Red: a record survives rollback when
  the insert runs on another connection. Green: `uv run python -m pytest tests/jobs/test_worker.py -q`.
- Exact handoff: stop a holder of g1 after commit, recycle the job, claim g3, then resume. Red: a
  lookup of the newest record hands it g3. Green: it still holds g1. Same file and command.
- Privileges: a new case in `tests/db/test_worker_fence_authority.py`. Red: a worker role inserts a
  record. Green: `uv run python -m pytest tests/db/test_worker_fence_authority.py -q`.

## Task 2: reserve a step (CR-2)

**Interfaces:** consumes `ClaimedJob`. Produces
`reserve(conn, claimed, step, *, incarnation_credential) -> Reservation`, whose result is one of
reserved, settled, inspection only, conflict, held or refused. The transaction needs an idle connection.

1. Write the trace tests, then add the lock function on the pattern of `lock_device_job_attempt`
   (migration 0203) and the service call.
2. Before coding the lock order, search the schema for functions that hold a worker-incarnation or
   job lock and then wait for an object lock. Stop and report any that #3920 retains.

**Verification** (`Mode: focused-test`; new tests under `tests/jobs/`, run with `fault_inject`)

- T3–T14, one case each, asserting ordinal, history, step, link and zero external provider calls.
  Red: remove one check at a time (generation, clock, state) and see its case fail. Green: restore.
- T8: retry after commit returns the same step and adds no link. Red: a second link or charge.
- T10 and T11: a barrier forces each order. Red: read job state before taking the lock.
- Lock order: run claim, reserve, heartbeat and cancel together under `tests/adversarial/`. Red: take
  the job row before the System lock and observe a deadlock.

Green: `just test-verbose` with the new paths. Then `just test`.

## Task 3: move handlers and tests

1. Run the script below at the implementation base. Resolve `UNASSIGNED` first.
2. Add one test helper that enqueues, registers a worker and claims through `dequeue`. It checks that
   it claimed the intended job. Convert one handler and its tests at a time under TR-1 and TR-2.
3. Convert TR-4 sites that enter a handler. Reach a final attempt by repeated real claims with an
   aged lease. For `tests/jobs/test_queue.py:1086`, that replaces the direct write of attempt 3.
4. Put one row per affected test in the PR table required by #3921.

**Verification** (`Mode: focused-test`): each handler's unclaimed refusal. Red: call the provider
before `reserve`. Green: `just test-verbose` on that handler's test file.

**Rollback:** revert the PR on a disposable database. No applied migration is edited.

## Call-site script

Save the block outside the repository and run it from the root with `python3`. It only reads files.
Path fragments given as arguments list matching sites. It follows aliases, test helpers, fixtures,
registry lookups and string patches; `tests` counts the test functions that can reach a site.

```python
"""Map affected test sites to rules. Arguments are path fragments whose sites are listed."""

import ast
import re
import sys
from collections import defaultdict
from pathlib import Path

WITHDRAWN = re.compile(r"external_boot|capture_traffic|snapshot|restore|device")
RACES = re.compile(r"\b(gather|create_task|TaskGroup|Thread|ThreadPoolExecutor|to_thread)\b")
STAGES = {"_dispatch", "_run_handler", "_invoke_handler"}
MODELS = {
    "kdive.domain.operations.jobs.Job",
    "kdive.providers.core.invocation.ProviderInvocation",
}
DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)


def takes_job(node):
    notes = [*(a.annotation for a in node.args.args), node.returns]
    text = " ".join(ast.unparse(a) for a in notes if a)
    return node.name.endswith("_handler") or re.search(r"\bJob(Handler)?\b", text)


HANDLERS = {
    node.name
    for path in Path("src/kdive/jobs/handlers").rglob("*.py")
    for node in ast.parse(path.read_text()).body
    if isinstance(node, DEFS) and takes_job(node)
}


def imports(tree):
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            found |= {a.asname or a.name: f"{node.module}.{a.name}" for a in node.names}
        elif isinstance(node, ast.Import):
            found |= {a.asname or a.name: a.name for a in node.names}
    return found


def units(tree):
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            yield from ((getattr(member, "name", node.name), member) for member in node.body)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            yield ast.unparse(getattr(node, "targets", [getattr(node, "target", node)])[0]), node
        elif not isinstance(node, (ast.Import, ast.ImportFrom)):
            yield getattr(node, "name", "<module>"), node


def job_write(text):
    changed = re.split(r"\bWHERE\b", text)[0]
    if "INSERT" in changed:
        idle = re.search(r"\b(queued|succeeded|failed|canceled)\b", changed)
        forged = re.search(r"\b(worker_id|attempt)\b", changed) or not idle
    else:
        fields = r"\b(worker_id|(max_)?attempts?)\s*=|state\s*=\s*(%s|\{|'run)|SET\s*[{'\"]"
        forged = re.search(fields, changed)
    return "TR-4" if forged else "TR-5"


def handler_rule(name, race):
    return "TR-6" if WITHDRAWN.search(name) else "TR-2" if race else "TR-1"


def classify(node, known, local, race, path):
    if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
        name = ast.unparse(node)
        root, _, rest = name.partition(".")
        full, leaf = f"{known.get(root, '')}.{rest}".rstrip("."), name.rsplit(".", 1)[-1]
        if leaf in STAGES and root not in local:
            return handler_rule(str(path), race), name
        if full.startswith("kdive.jobs.handlers") and leaf in HANDLERS | {full.rsplit(".")[-1]}:
            return (handler_rule(full, race), full) if full.rsplit(".")[-1] in HANDLERS else None
        if leaf.endswith("_handler") and leaf in HANDLERS and root not in local | {"self"}:
            return "UNASSIGNED", name
        if full == "kdive.jobs.worker.Worker" or leaf in {"dequeue", "run_once"}:
            return "TR-3", name
    elif isinstance(node, ast.Call):
        name = ast.unparse(node.func)
        if name in {"JOBS.insert", "JOBS.update_state"}:
            fixed = re.search(r"JobState\.(?!RUNNING)", ast.unparse(node))
            return "TR-5" if fixed else "TR-4", name
        if known.get(name) in MODELS:
            return "TR-7", name
        head = " ".join(ast.unparse(a) for a in node.args[:2])
        settles = re.search(r"heartbeat|complete|fail", name)
        hidden = name.isidentifier() and name not in known.keys() | local and not settles
        if hidden and re.search(r"^conn\w* .*\bjob\b", head):
            return handler_rule(str(path), race), f"indirect {name}"
    elif isinstance(node, (ast.Constant, ast.JoinedStr)):
        text = ast.unparse(node)
        if text.strip("'") in STAGES | HANDLERS:
            return handler_rule(f"{path} {text}", race), text
        if "claim_worker_job" in text:
            return "TR-3", "claim_worker_job"
        if re.search(r"(INSERT INTO|UPDATE) (public\.)?jobs\b", text):
            return job_write(text), "jobs write"
        if re.search(r"state\s*=\s*'running'.*\battempt\s*=", text):
            return "TR-4", "jobs clause"
    return None


sites, homes, uses = [], defaultdict(set), defaultdict(set)
for path in sorted(Path("tests").rglob("*.py")):
    tree = ast.parse(path.read_text())
    known, here = imports(tree), ".".join(path.with_suffix("").parts)
    local = {n.name for n in ast.walk(tree) if isinstance(n, DEFS)}
    for name, unit in units(tree):
        scope, key = ast.unparse(unit), (here, name)
        race = "adversarial" in path.parts or RACES.search(scope)
        homes[name].add(here)
        words = set(re.findall(r"\w+", scope)) - {name}
        modules = {here} | {known[w] for w in words if w in known}
        uses[key] |= {(m, w) for m in modules for w in words}
        uses[key] |= {tuple(known[w].rsplit(".", 1)) for w in words if "." in known.get(w, "")}
        parts = {v for f in ast.walk(unit) if isinstance(f, ast.JoinedStr) for v in f.values}
        for node in set(ast.walk(unit)) - parts:
            if hit := classify(node, known, local, race, path):
                sites.append((*hit, f"{path}:{node.lineno}", key))

callers = defaultdict(set)
for key, words in uses.items():
    for source, word in words:
        for home in homes.get(word, ()):
            fixture = home.endswith("conftest") and key[0].startswith(home[:-8])
            if home == source or fixture:
                callers[home, word].add(key)


def reached(key):
    seen, todo = {key}, [key]
    while todo:
        new = callers[todo.pop()] - seen
        seen |= new
        todo += new
    return {k for k in seen if k[1].startswith("test_")}


for rule in sorted({"UNASSIGNED"} | {s[0] for s in sites}):
    group = [s for s in sites if s[0] == rule]
    tests = set().union(*(reached(s[3]) for s in group))
    files = {s[2].split(":")[0] for s in group}
    print(f"{rule}: {len(group)} sites, {len(files)} files, {len(tests)} tests")
    for _, label, place, key in sorted(group, key=lambda s: s[2]):
        if rule == "UNASSIGNED" or any(part in place for part in sys.argv[1:]):
            print(f"  {place} {key[1]} {label} tests={len(reached(key))}")
```

Output at `a767312a838db674d84028a390eb23d1c0ba040d`:

```text
TR-1: 212 sites, 40 files, 306 tests
TR-2: 59 sites, 11 files, 50 tests
TR-3: 189 sites, 46 files, 395 tests
TR-4: 204 sites, 84 files, 783 tests
TR-5: 202 sites, 75 files, 254 tests
TR-6: 95 sites, 32 files, 170 tests
TR-7: 55 sites, 37 files, 377 tests
UNASSIGNED: 0 sites, 0 files, 0 tests
```

A handler reference that the script cannot resolve is printed under `UNASSIGNED`. A trial file with
`plane.boot_handler(conn, job)`, where `plane` is an unknown argument, produced one. A test may reach
sites under several rules, so test counts overlap. Counts include possible callers and are not
proof that a test needs an edit. A handler hidden behind a callable with other argument names can
still be missed; the type change to `JobHandler` and the runtime refusal expose it in #3940.

The reviewed cases map as follows.

| Site | Rule |
|---|---|
| `tests/integration/test_fault_inject_spine.py:107` | TR-1 |
| `tests/integration/test_m1_allocation_accounting.py:572` | TR-1 |
| `tests/adversarial/test_provider_state_races.py:250,255,332,337` | TR-2 |
| `tests/integration/ownership/retries.py:385` and its handler bindings | TR-1 |
| `tests/integration/ownership/retries.py:282,401`, reached from `test_invocation.py:16` | TR-3 |
| `tests/jobs/test_queue.py:1092,1106` | TR-4 |

## This change

`Mode: task-test-not-applicable`: these documents have no executable consumer. The embedded script is
an investigation aid; its reproduced output above is its check. Run `just lint`, `just type`,
`just docs-links`, `just docs-paths`, `just adr-status-check`, `just records` and staged `prek run`.
No finding is deferred.
