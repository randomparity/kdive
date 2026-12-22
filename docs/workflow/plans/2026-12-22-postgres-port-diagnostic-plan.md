# PostgreSQL fixture diagnostic implementation (#3969)

Expected implementation size: 300–340 changed lines (S) — 95–105 fixture lines plus 205–235 regression-test lines, measured against the first implementation and its explicit failure-path doubles.

Base: main. Scope token q3969-80d4ba30. One tightly coupled Cast unit.
No ownership transition, production change, dependency, ADR or shared protocol change.
The initial 180–260 estimate undercounted fixture formatting and client/context failure
cases with shared doubles to keep function complexity bounded. Scope and S100 stay fixed.

## Task: annotate owned connection failures

Files: modify tests/db/conftest.py and tests/db/test_postgres_url_fixture.py.
Interfaces: consume existing per_run_root(factory), kdive-pg.json coordination state,
Docker SDK containers.get(id).ports and psycopg.connect; retain the shared URL yield.
Add `_postgres_connection_note(server_url: str, root: Path) -> str` and the private
keyword `_provision_worker_db(..., *, owned_root: Path | None = None)`.
Both postgres_url and _migrated_db pass a root only when KDIVE_TEST_PG_URL is absent;
_migrated_db receives tmp_path_factory as an additional pytest dependency.

Verification inventory (all Mode: focused-test, file tests/db/test_postgres_url_fixture.py):

- Boundary and identity: synthetic connect failure, same exception object and fixed note,
  exact owned ID lookup, no enumeration; old behavior has no note.
- Mapping: selected port 15432 with matching 15432 and mismatching 5432 publication,
  missing/invalid mapping and safe host class; replacing selection with 5432 must fail;
  deleting comparisons must fail assertions on the classification.
- Failure containment: invalid/missing state, URL mismatch, metadata failure and private
  sentinels; removing containment must replace the original exception and fail assertions.
- Authority: both first and migrated fixture overrides and direct unowned calls add no
  note and never instantiate Docker; removing only the migrated override guard must fail; removing authority
  checks must trip a forbidden-call assertion.
- Lifecycle: both real fixture functions under mocked boundaries, successful setup and
  teardown, connection failure cleanup, DDL failure without diagnostics; moving the catch
  over DDL or omitting the second fixture's root must fail the corresponding test.

Green command: `just test-verbose tests/db/test_postgres_url_fixture.py`.
First red run: introduce tests before implementation; expect missing keyword/note failures.
Deliberate controls: temporarily remove ownership guard, suppress annotation, misclassify
mapping and include sentinel diagnostic detail, run corresponding cases, restore after each.

Implementation algorithm (all executable changes remain inside the two files):

1. Import json, Path and urlsplit from the standard library in conftest.
2. Implement note collection with this connection-independent body:

```python
history = "unknown"
comparison = "unavailable"
try:
    state = json.loads((root / "kdive-pg.json").read_text())
    if _server_url_without_db(state["url"]) != _server_url_without_db(server_url):
        raise ValueError("unowned server")
    cid = state["container_id"]
    if not isinstance(cid, str) or len(cid) != 64 or any(c not in "0123456789abcdef" for c in cid):
        raise ValueError("unknown identity")
    history = "passed at acquisition"
    import docker

    client = docker.from_env()
    try:
        container = client.containers.get(cid)
        if container.id != cid:
            raise ValueError("identity mismatch")
        bindings = container.ports.get("5432/tcp")
        if not bindings:
            comparison = "missing"
        else:
            port = urlsplit(server_url).port or 5432
            raw_ports = [binding["HostPort"] for binding in bindings]
            if any(
                not isinstance(p, str) or not p.isascii() or not p.isdecimal() for p in raw_ports
            ):
                raise ValueError("invalid mapping")
            ports = [int(p) for p in raw_ports]
            if any(not 0 < value < 65536 for value in ports):
                raise ValueError("invalid mapping")
            comparison = "match" if port in ports else "mismatch"
    finally:
        client.close()
except Exception:  # diagnostic collection cannot replace the connection failure
    comparison = "unavailable"
try:
    host = urlsplit(server_url).hostname
    host_class = (
        "loopback"
        if host in {"localhost", "127.0.0.1", "::1"}
        else "docker gateway"
        if host == "host.docker.internal"
        else "other"
    )
except ValueError:
    host_class = "unknown"
return (
    f"PostgreSQL fixture: internal readiness={history} (historical only); "
    f"external worker connection=failed; selected host class={host_class}; "
    f"published port comparison={comparison}; mapping does not prove reachability"
)
```

3. Isolate connection creation before the existing context manager:

```python
try:
    connection = psycopg.connect(admin, autocommit=True)
except psycopg.OperationalError as exc:
    if owned_root is not None:
        exc.add_note(_postgres_connection_note(server_url, owned_root))
    raise
with connection as conn:
    # Retain the two existing DROP/CREATE statements unchanged.
```

4. At both fixture-owned `_provision_worker_db` calls, supply:

```python
owned_root = (
    None if os.environ.get("KDIVE_TEST_PG_URL") else xdist_backend.per_run_root(tmp_path_factory)
)
```

5. Add parameterized tests using monkeypatched SDK clients and connection factories.
   Test fixture functions through their pytest `__wrapped__` callable, advancing and closing
   their generators to observe acquisition and teardown. Synthetic state uses private tmp_path.
   Docker failures carry private sentinels that may not appear in exception notes.
   Include coercible malformed ports; assert recorded calls after diagnostic return so
   its exception containment cannot swallow forbidden-call assertions.
   Existing real-container tests remain and run when Docker is available.
6. Run just format, just lint, just type, focused tests and doc guards; commit logical changes.
   Run the exact committed candidate via just test-linux, then two-pass-default branch review,
   simplification, pre-push hook through the dispatcher adapter and GitHub CI.

Cleanup: restore deliberate controls; close clients and fixture generators; tmp_path owns state.
Rollback is reverting the test-only change. No external backend or container cleanup policy changes.
