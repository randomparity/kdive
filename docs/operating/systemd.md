# Running KDIVE under systemd

The generic units below start the server and reconciler as host services. Worker startup
also requires an authority-issued incarnation credential; the shared environment file alone
is insufficient. Use the [fixed live-worker lifecycle contract](../../deploy/systemd/README.md#fixed-live-worker-lifecycle-contract)
for the supported local worker handoff. These generic units are not a complete worker setup.

The unit files live under
[`deploy/systemd/`](../../deploy/systemd/): system-scope units in
[`deploy/systemd/system/`](../../deploy/systemd/system/) and user-scope units in
[`deploy/systemd/user/`](../../deploy/systemd/user/).

## External-backend prerequisite

The units run only the KDIVE processes. Postgres, the S3-compatible object store, and the
OIDC issuer are external and are not ordered by these units — a process retries until its
backends are reachable rather than failing terminally. If you co-locate a backend on the
same host, ordering the KDIVE units after it is the operator's responsibility: add the
appropriate `After=`/`Wants=` via a drop-in. Run the provider preflight (see
[install](install.md)) before the first start.

The retry lives in the supervisor, not inside the process. Each process waits up to ten
seconds at start for its first database connection; if it cannot get one it logs an ERROR
record reading `no database connection within 10s of process start`, exits non-zero, and
`Restart=on-failure` with `RestartSec=5` brings it back — so a database that is down looks like a unit restarting roughly every
fifteen seconds, not one that stays active. That record is on the structured JSON log
floor, so it is greppable in the journal and scrapeable by a log pipeline. Waiting for that
first connection is deliberate: it keeps the connect out of the per-call budget the server
records tool usage under, which would otherwise drop usage rows during the startup window.

## System scope

Install the package under `/opt/kdive` with its `.venv`, create the service user, and place
the environment file:

```bash
sudo useradd --system --home-dir /opt/kdive --shell /usr/sbin/nologin kdive
sudo install -d -o root -g root -m 0755 /etc/kdive
sudo install -m 0640 -o kdive -g kdive \
  deploy/systemd/kdive.env.example /etc/kdive/kdive.env
```

The directory must belong to `root`, because the [service witness](#recorded-starts-and-ends)
requires it.

Edit `/etc/kdive/kdive.env` and fill in the `KDIVE_*` values and credentials from your
secret store; the file ships credential-less by design. Every name in it is a registered
setting documented in [the config reference](../guide/reference/config.md). Keep the file
at mode 0640 owned by `kdive` so secrets are not world-readable.

Install and enable the units:

```bash
sudo cp deploy/systemd/system/kdive-server.service \
  deploy/systemd/system/kdive-reconciler.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now kdive-server kdive-reconciler
```

Create the [host ID](runbooks/host-id.md) in the libvirt that `KDIVE_LIBVIRT_URI` names, for example
`sudo scripts/operations/host-id.sh --connect qemu:///system ensure`.

Follow the logs:

```bash
journalctl -u kdive-server -f
```

### Worker capacity: one in-flight job per dispatch lane (ADR-0550)

A configured worker runs **one in-flight job per accepted dispatch lane — two by default**, where it
previously ran one in total. `KDIVE_WORKER_ACCEPTED_LANES` defaults to `default,state-fenced`: the
`state-fenced` lane carries `restore`, `reprovision`, and `snapshot`, whose jobs fence a System or
Snapshot from the moment they are enqueued, so they get a claim loop that unrelated long work
cannot block.

Size the host accordingly — CPU, memory, and Postgres connections per worker rise on upgrade with
no configuration change. Idle cost scales with the lane count too: each lane polls independently
every poll interval whether or not work exists.

Narrowing `KDIVE_WORKER_ACCEPTED_LANES` to one lane restores the old footprint and starves the
omitted lane. Those jobs are never claimed, and the System or Snapshot they fence stays fenced with
nothing to sweep it — the abandoned-job repair reaps only `running` rows. The worker logs a warning
naming any routed lane it omits at startup. Do not use a lane change to bypass the worker-fence
compatibility contract. Use the
[staged upgrade procedure](runbooks/kubernetes-deploy.md) for its supported deployment;
old downgrade recipes do not establish compatibility with the current worker protocol.

## Stopping a worker

The worker units set `TimeoutStopSec=1800` (30 minutes) so that a stop lets a provision finish
its first boot. Stop workers when they are idle. See
[stopping a busy worker](runbooks/live-stack.md#stopping-a-busy-worker) for what the limit covers
and how to raise it; for the generic units, edit `kdive-worker.service` instead (add `--user` for
the user unit).

## Recorded starts and ends

A recorded change to a guest that has no job belongs to one start of the server or reconciler
([ADR-0902](../adr/0902-claim-begin-settle-and-recover-job-work.md)).
A root service, the *service witness*, records each start and its end in the database and gives the
process a secret for that start. The gdb debugger needs this: without the witness its calls are refused
with `service_run_missing`.

The [live-worker lifecycle installer](../../deploy/systemd/README.md#fixed-live-worker-lifecycle-contract)
installs the witness and a drop-in for `kdive-server.service` and `kdive-reconciler.service`. Start the
database and apply the migrations first: the installer writes this drop-in only after the witness has
proved that it can record. If it cannot, the installer says why and leaves both units as they are;
correct the cause and run it again. If
`/opt/kdive` is the checkout itself, pass `--source /opt/kdive`. Restart both units after the
installation. The witness uses the installer's lifecycle DSN, so that DSN must name the same
database as `kdive.env`. It needs systemd 254 and Linux 6.5 or later, and was tested with
systemd 257 and 259. On an older kernel the start fails with `the service
witness needs Linux 6.5 or later`.

A start is recorded whatever database login the service uses. The debugger calls that the server records
need a login with its database role, `kdive_server`. Changes that the reconciler will record later need
`kdive_reconciler`.
`kdive.env` is shared. For separate logins, put each `KDIVE_DATABASE_URL` in the service's own file, `/etc/kdive/kdive-server.env` and `/etc/kdive/kdive-reconciler.env`. The drop-in
reads that file after `kdive.env`. systemd reads it as root, so mode 0600 and owner `root` are enough.

- **The database is down at start.** The process logs `the service witness did not record this
  start` and exits. systemd starts it again, at first after 5 seconds and later every 30, with no limit on
  the number of tries.
  The type of the error is in `journalctl -u 'kdive-service-witness@*'`.
  The journal leaves out the text of the error, because it can hold parts of the connection string.
  To see an error of the connection, connect once as the witness does:

  ```bash
  sudo /opt/kdive-live-worker-lifecycle/.venv/bin/python -I -c \
    'import psycopg; psycopg.connect(open("/etc/kdive/credentials/live-worker-witness.dsn").read().strip()).close()'
  ```

  No output means that the connection works. Then one of these is the cause:

  - The witness refused the file of the DSN before it connected. Its journal then names the file or
    directory and the rule, `must belong to root` or `have mode 0600`. Run the installer again.
  - The database did not accept the record. Check that the migrations are applied, and that the login
    of the DSN has the role `kdive_lifecycle_witness`. The log of PostgreSQL has the details.

- **The end cannot be recorded.** The stop takes at most about 20 seconds longer and does not fail.
  The next start of the unit on this host records the missed end. The same holds after a power loss
  and after a host reboot, when systemd no longer starts the witness for the last stop.
- **A process of an earlier start is still there.** The new start is recorded, and the witness logs
  that earlier runs stay open. They end when the process is gone and the unit stops or starts again.
  A System that such a run was changing stays held until then.
- **Debug sessions end with the server.** At a stop the server lets each gdb leave its guest first, so the
  stop can take up to 90 seconds. What is left then is killed. Such a guest can stay halted or run on, and it can
  keep breakpoints; KDIVE then refuses it with `debugger_result_unknown`. A server that is killed cannot do
  this at all. After an update of KDIVE, copy the server unit again, or run the installer again for the
  live-stack unit, because `KillMode=mixed` in the unit is needed for this.
- **No core dumps.** A process with a recorded start writes none, because its memory holds the secret.
  To attach a debugger or a profiler to it, be root.
- **Several hosts share a database.** Give each its own host name. A start on a host with the same
  name but another boot counts as a reboot of the first one.

Compose, Helm, user units and hosts without the witness have no recorded starts. The services work
there as before, but gdb sessions are refused.

## User scope

The `--user` server/reconciler units run without root, reading the environment from
`~/.config/kdive/kdive.env` and the venv from `~/.local/share/kdive/.venv`:

```bash
install -d ~/.config/kdive ~/.config/systemd/user
install -m 0640 deploy/systemd/kdive.env.example ~/.config/kdive/kdive.env
cp deploy/systemd/user/kdive-server.service \
  deploy/systemd/user/kdive-reconciler.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now kdive-server kdive-reconciler
journalctl --user -u kdive-server -f
```

The separate fixed live-worker lifecycle contract is documented next to its installer in
[`deploy/systemd/README.md`](../../deploy/systemd/README.md#fixed-live-worker-lifecycle-contract).

## Debugging the MCP transport layer

Set `KDIVE_MCP_TRACE=1` in `kdive.env` to log one line per HTTP request to the server's
journal — method, path, whether an `Mcp-Session-Id` was present (and its value), the
`MCP-Protocol-Version`, the response status, and `duration_ms`. It is enough to reconstruct
an MCP session lifecycle (initialize → requests → a `404 Session not found` → whether the
client re-`initialize`s) from server logs alone ([ADR-0417](../adr/0417-opt-in-asgi-transport-trace.md)).

- **Off by default; debug-only.** It emits a line per request, so leave it unset in normal
  operation. It is a diagnostic aid, not standing telemetry.
- **Restart to take effect, and arm it first.** The flag is read at server start, so
  `systemctl restart kdive-server` after setting it. The restart drops in-memory MCP
  sessions — so enable it *before* reproducing an issue; the trace captures newly-established
  sessions, not the one currently wedged.
- **Emits regardless of `KDIVE_LOG_LEVEL`.** The trace lines appear whenever the flag is on,
  even under `KDIVE_LOG_LEVEL=warning`.
- **Never logs the bearer token.** The `Authorization` header is recorded as a presence flag
  only. The `Mcp-Session-Id` (a session handle, not an auth credential) is logged as its
  value so a server line correlates to a specific client session.

```bash
journalctl -u kdive-server -f | grep transport_trace
```
