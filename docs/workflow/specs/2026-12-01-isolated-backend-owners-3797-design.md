# Shared test backend ownership across controller filesystems

PostgreSQL and SeaweedFS use the same test fixture. Issue #3797 requires both to
survive a concurrent sweep from a controller with a private filesystem. Verified
abandonment still permits removal of the backend container and its anonymous volume.

## Ownership and liveness

Under the per-run state mutex, the first worker creates a fresh regular witness
for this backend, writes its random UUID and holds a shared flock before starting
the container. Record its path with the URL, container ID and refcount in private
run state. Other workers take a shared lock on that same witness before releasing
the mutex. Every holder keeps its descriptor until it releases its reference.
A successful final stop removes its own witness. A failed stop retains it. Starting
another backend creates a different witness, preserving evidence of an earlier leak.
Unreadable or incomplete state that lacks a witness cannot authorize reuse or cleanup.

The container receives its absolute witness path and UUID under two new test labels.
It omits the historical liveness key. Older sweepers therefore preserve it. A current
sweeper preserves old containers carrying only the historical key.

The sweeper validates both labels, opens the path without blocking or following a
final symlink, checks for a regular file, attempts a nonblocking exclusive flock and
reads at most one byte beyond the expected UUID. Only an exact match on the opened
descriptor permits removal. Missing or replaced paths, malformed evidence, held locks
and inspection errors preserve the container.

## Containerized Linux runner

The runner mounts a tester-owned named volume for witness files alone. The real
fixture starters use it in the containerized runner and the pytest run directory
on native Linux. Refcount state, URLs and other temporary files stay private.
A later runner can open an abandoned witness at its original path after a controller
container exits. A crash can leave a small witness file even after the backend is
swept. A sweep uses the label path for inspection and only removes the Docker
container and its anonymous volume. Loss of the volume makes its backends unverifiable.

## Failure model and verification

Hold both backend subjects in one controller while a second controller sharing the
daemon has an independent filesystem. Use a run-private Docker label for enumeration.
From the sweeper, assert the first path is absent and the second is an unlocked file
with different contents. Both live subjects must survive the same sweep that removes
a verified orphan. Repeat with shared witness storage and confirm the live holder
is preserved and the abandoned matching witness permits collection. Check the
subject IDs in Docker and end each proof by removing only its own resources.
