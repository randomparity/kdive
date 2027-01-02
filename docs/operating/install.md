# Installing KDIVE

KDIVE's portable core runs as three processes — `server`, `worker`, `reconciler` — plus a
`migrate` one-shot, on top of operator-provided backends (Postgres, an S3-compatible object store,
and an OIDC issuer). Kubernetes runs the dedicated `lifecycle-witness` as its fourth long-running
workload. The `lifecycle-witness` is Kubernetes-only; Compose and systemd keep the three-process
core, with Compose using an operator-side lifecycle wrapper rather than a witness service. This page
covers where the code comes from, what the host needs, and the three ways to run it. To install
KDIVE 0.6.0 on a fresh host, follow [Fedora 44 clean install](#fedora-44-clean-install).

The S3-compatible object store is a **required** backend (ADR-0337): it is load-bearing for
vmcore retrieval, debuginfo staging, console parts, and artifact egress.
`server`/`worker`/`reconciler` fail startup validation with an actionable
`configuration_error` when `KDIVE_S3_ENDPOINT_URL` or `KDIVE_S3_BUCKET` is unset or blank.

### Object-store preflight

The configured bucket must have bucket-wide versioning `Enabled`, with MFA Delete off and no
MinIO prefix or folder exclusions. The runtime credential needs its existing object permissions
plus `s3:GetObjectVersion`, `s3:GetBucketVersioning`, `s3:ListBucketVersions`, and
`s3:DeleteObjectVersion`. The standard
S3 versioning response does not expose MinIO's prefix/folder exclusions, so the operator must
verify that provider-specific policy separately for an external store.

Upload a disposable probe file and give its SHA-256:

```bash
aws s3api put-object --bucket "$bucket" --key "$probe_key" --body "$probe" \
  --checksum-sha256 "$(openssl dgst -sha256 -binary "$probe" | base64)"
aws s3api head-object --bucket "$bucket" --key "$probe_key" --checksum-mode ENABLED
```

Set `version_id` to the `VersionId` that `put-object` returned, and read that exact version:

```bash
aws s3api get-object --version-id "$version_id" --bucket "$bucket" --key "$probe_key" \
  /tmp/kdive-version-probe
```

Delete that exact version after the bytes compare equal. Do not start KDIVE until this exact-version read succeeds with the runtime identity.

`head-object` must print the same `ChecksumSHA256` as `put-object`. Uploads and vmcore captures are
refused otherwise: a capture job fails with `vmcore_checksum_missing` and no core is published. After
the store is fixed, ask again with `vmcore.fetch` while the System is still `crashed`.

KDIVE presigns object-store URLs with SigV4, which signs the `Host` header. Set
`KDIVE_S3_ENDPOINT_URL` to the one address every consumer reaches: the server, workers, MCP
clients, and remote guests. A proxy in front of the store that rewrites `Host` breaks every
presigned URL with `403 SignatureDoesNotMatch`. SigV4 also caps a presigned URL at 7 days, so
`KDIVE_ARTIFACT_DOWNLOAD_TTL_SECONDS` outside 1 to 604800 fails startup validation.

## Release compatibility

Capture publication protocol 4 requires a new empty Postgres database and a new versioned
object-store bucket or namespace. Migration 0113 refuses existing worker, job, capture-operation,
or artifact rows. There is no supported migration, cutover, rollback, preservation, inspection,
or cleanup path for protocol-3 state or objects. This boundary applies to every deployment mode.

For another release whose upgrade is supported, use the deployment's authority procedure:

- **Kubernetes:** the [staged worker-fence upgrade](
  runbooks/kubernetes-deploy.md#staged-worker-fence-upgrade).
- **Compose:** the [worker-fence upgrade](
  ../../deploy/compose/README.md#upgrading-worker-fence-authority).

These procedures own stopping old workers, migration, credentials, and restart order. Do not
substitute raw lifecycle commands or an old image for their evidence checks. The historical
versioning and schema decisions remain in ADRs; they do not authorize a current upgrade.

### Migrations 0210, 0220 to 0228, 0230, 0231 and 0233 need the old roles stopped first

The release carrying migration 0210 (#3940) adds a column to the job table. Stop the server,
reconciler and workers before migrating. An older worker would claim jobs and then drop them,
because it rejects a job row with the new column. Both procedures above stop all three roles.

The release carrying migration 0220 (#3942) needs the same stop. Let running installs finish first.
The migration removes the mark of installs that were running, and KDIVE cannot tell later whether an
install that an older worker started is still working on the guest.

The release carrying migration 0221 (#3989) needs the same stop. It adds a column to the table of
recorded changes, and an older server, reconciler or worker fails when it reads a whole row of that
table. Changes that are still open keep their Systems held.

The release carrying migration 0222 (#3989) needs the same stop. It moves the position of console
rotation from the object store into the database, and an older worker or reconciler would go on
with the old one. For each local-libvirt System that runs during the upgrade, the console log of
its current boot is saved once more, as a new generation of `console-part` artifacts.

The release carrying migration 0223 (#3942) needs the same stop. Let running boots finish first. The
migration removes the mark of boots that were running, and KDIVE cannot tell later whether a boot
that an older worker started is still working on the guest.

The release carrying migration 0224 (#3942) needs the same stop. From then on KDIVE keeps an object
while a download link that a tool gave out is valid. An older worker or reconciler would remove it.

- Links that the older version gave out are not protected. Their object can go before they expire.
- `artifacts.get` returns `refs.download_uri` only for an artifact that is too large to return, or
  with `download_link=true`. Change scripts that read the link of a small artifact.
- After `images.delete`, the kernel config of the image stays while a link to it is valid. The disk
  image goes as before. An expired image waits as a whole, and so does each artifact of a System that
  was torn down. A link is valid for 15 minutes by default and 7 days at most, and the object stays
  15 minutes longer, for clocks that differ. A project member can ask for another link to an expired
  image or to such an artifact while it is still there, which starts the time again. The log names
  each object that waits, and until when. The audit log names who asked.
- The clocks of the server, the database and the object store may differ by up to 15 minutes.

The release carrying migration 0225 (#3989) needs the same stop. Let running power actions finish
first. The migration fails a `cycle` or `reset` job that was running or waited for another attempt,
with `power_not_repeated`, because KDIVE cannot tell later whether the guest has restarted. An `on`
or `off` is tried again.

The release carrying migration 0226 (#3989) needs the same stop. Let running forced crashes finish
first. The migration fails a `force_crash` job that was running or waited for another attempt, with
`crash_not_repeated`, because a second request could damage a dump that is being written. A System that
is `crashing` during the upgrade is never called `crashed` afterwards: call `systems.reprovision` or
`systems.teardown`. A System that was `crashed` stays as it is.

The release carrying migration 0227 (#3989) needs the same stop. Let running SysRq commands finish
first. The migration fails a `diagnostic_sysrq` job that was running or waited for another attempt,
with `sysrq_not_repeated`, because the guest may have run the command already.

The release carrying migration 0228 (#3943) needs the same stop. Let running captures finish first.
The migration fails a `capture_vmcore` job that was running or waited for another attempt, with
`capture_not_repeated`, because KDIVE cannot tell later whether its call has ended. If the System is
still `crashed` after the upgrade, ask for the core again with `vmcore.fetch`, except on remote libvirt,
where new captures are refused for now. Cores that were published stay as they are.

The release carrying migration 0230 (#3989) needs the same stop. It allows new kinds of recorded
changes, and an older server, reconciler or worker does not count them when it decides whether the
state of a guest is known.

The release carrying migration 0231 (#3943) needs the same stop. Let running captures finish first. From
then on a worker saves the SHA-256 of both objects with each core, and the database refuses a core
that an older worker publishes without them. Cores that were published before have no saved digest.
The object store must return the SHA-256 of an object; see the
[object-store preflight](#object-store-preflight).

The release carrying migration 0233 (#4088) needs the same stop: stop the server, the workers and the
reconciler. It adds the caller of a debugger call to the table of recorded changes. An older server that
still runs makes no debugger call that changes the guest and answers `change_not_saved`, and an older server,
reconciler or worker fails when it reads a whole row of that table. Changes that were recorded before
have no caller.

### Migration 0234: upgrade the reconciler with the server

The release carrying migration 0234 (#4090) moves the pass of `ops.reconcile_now` from the server
into the reconciler. Upgrade the reconciler together with the server. An older reconciler never
answers, and the tool returns `reconcile_pass_not_answered`. The migration itself adds one table and
needs no role stopped.

### Hosts that share a database need different host names

KDIVE recognizes a reboot by the host name and the boot ID of the workers that start later, and of
servers and reconcilers whose [starts are recorded](systemd.md#recorded-starts-and-ends). If two
hosts had the same name, a start on one would look like a reboot of the other. A System could then be
released while the other host may still change its guest.

### Recorded starts need Linux 6.5

This applies to a server and a reconciler that run as system units on a host with the live-worker
lifecycle. The start fails with `the service witness needs Linux 6.5 or later` on an older kernel.
If the witness's journal says that a directory `must belong to root`, the directory named there must
belong to root; run the installer again.
See [recorded starts and ends](systemd.md#recorded-starts-and-ends).

### Every host needs a KDIVE host ID

After the upgrade to the release carrying migrations 0217 and 0218 (#3941), a host without a
[host ID](runbooks/host-id.md) takes no new work. Its running work goes on. Create the ID in the
libvirt that KDIVE uses on every host, before or after the upgrade. For a remote host, run
`site.yml` again. For a local host, `stack-services.sh` does it, and with systemd units it is one
command. A host opens when the reconciler has read its ID. The reconciler names the hosts that have
none.

If two resources lead to one machine, only one of them takes new work from then on.

### Worker-host `depmod` is resolved without `PATH`

The release carrying explicit `depmod` resolution (#2300, shipped by PR #2313) changes how a worker
host finds `depmod`. Before it, module staging ran the bare name `depmod`, so resolution followed
whatever search path the worker process inherited — and, where the process environment carried
none, CPython's `os.defpath` fallback of `/bin:/usr/bin`. A `depmod` anywhere on that effective
path resolved. The worker now looks in exactly four directories, in this order, and runs the
absolute path it finds:

`/usr/sbin`, `/usr/bin`, `/sbin`, `/bin`

`PATH` is never consulted, and there is no environment variable that changes the list.
[ADR-0631](../adr/0631-no-operator-override-for-depmod-location.md) records that decision and holds
those four directories as the contract for where a worker host's `depmod` must live.

- **Scope** — worker hosts running the local-libvirt provider, for the host-side `depmod -b` that
  indexes an extracted kernel module tree while staging it into a guest. It applies per
  `runs.install` operation. Deployments that stage modules through the remote-libvirt guest helper
  index inside the guest and are unaffected.
- **Consequence** — a `depmod` that does not resolve fails the operation with a non-retried
  `missing_dependency` whose message names the four directories it searched. Resolution screens on
  execute permission as well as presence, so a `depmod` that sits in one of those directories but
  is not executable by the account the worker runs as reads as unresolvable and produces that same
  message: check the mode bits and the mount options before concluding the binary is missing. A
  binary that resolves but then cannot be executed at all — not an executable format, or exec
  denied — reports the same `missing_dependency` with a different message, that the resolved binary
  could not be executed, so read the message rather than the category before concluding `depmod` is
  absent. Resolution is silent when it succeeds: where a host carried a `depmod` both outside and
  inside the four directories, the one inside now runs and the outside one is ignored, so a host
  that relied on a locally built `kmod` or on a wrapper must confirm the binary now selected is the
  one it wants.
- **Recovery** — install the distribution's `kmod` package, which places `depmod` in `/usr/sbin`
  under a merged-`/usr` layout and `/sbin` under a split one. For a `depmod` built from source or
  installed to a non-FHS location, relocate or symlink it into `/usr/sbin`: the first of the four
  directories holding an executable `depmod` wins, so putting it in a later one leaves it silently
  shadowed by a packaged binary in an earlier one. It must be executable by the account the worker
  runs as, on a mount that permits execution. A symlink is supported and carries one condition:
  resolution follows the link and the target is what executes, so the target must be root-owned
  too. A link in `/usr/sbin` pointing into `/usr/local` or another group-writable path satisfies
  the search and reinstates the exposure the list excludes — `/usr/local/sbin` and
  `/usr/local/bin` are left out deliberately, because `/usr/local` is group-writable by default on
  part of the Debian family and a binary placed there would run with the worker slot account's
  authority over guest overlays. Repairing the host does not resume the install that already
  failed — issue the install again once `depmod` resolves. That failure does not drive the System
  to `failed`, so the allocation survives.

An operator whose `depmod` comes from the distribution package needs no action: on a worker exec'd
without a `PATH`, that packaged `depmod` in `/usr/sbin` is what this release makes resolvable.

## Fedora 44 clean install

This is the install path for 0.6.0, for a fresh Fedora 44 host on x86_64 (KVM) or ppc64le
(KVM-HV). The guest is Fedora 44 too.

It installs the demo deployment: Postgres, SeaweedFS and a mock OIDC issuer in Docker Compose, with
passwords that are published in this repository. The mock issuer gives a token to any caller. Use it
as a single-user lab install only. Do not use it on a shared host or on a host that others can reach.

You need a user with `sudo`, hardware virtualization (`/dev/kvm` exists) and network access.

### 1. Prerequisites

A fresh host has no Git and no container engine. Install them, start Docker and add yourself to the
`docker` group:

```bash
sudo dnf install -y git curl moby-engine
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"
```

Log out and log in again. On ppc64le, now
[install Rust](../development/cross-platform.md#ppc64le-only). Then install `uv` and `just`:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
uv tool install rust-just
```

### 2. Source, kernel tree and developer setup

Run all later commands from the checkout. The kernel tree is where you work and where your MCP client
starts. If you have your own tree at `~/src/linux`, keep it and skip the fetch.

```bash
git clone https://github.com/randomparity/kdive ~/kdive
cd ~/kdive
scripts/fetch-kernel-tree.sh ~/src/linux
just setup
```

### 3. Host preparation

The [lifecycle witness](systemd.md#recorded-starts-and-ends) needs the database login of the demo
stack. This value is the published local one:

```bash
export KDIVE_LIFECYCLE_WITNESS_DATABASE_URL='postgresql://kdive-witness-member:kdive-witness-local@localhost:5432/kdive' # pragma: allowlist secret
just prepare-local-libvirt-host
```

It asks for your `sudo` password; if your `sudo` needs none, press Enter. Log out and log in again
for the new groups. Then check the host and correct each reported failure. A warning about
`qemu:///system` is expected here, because the demo uses its own session libvirt. So is a line
`BASHRCSOURCED: unbound variable` from `/etc/bashrc`:

```bash
cd ~/kdive
just check-local-libvirt
```

[Local-libvirt host preparation](#local-libvirt-host-preparation) explains what it changes.

### 4. Start the stack and build the guest image

```bash
examples/local-libvirt/demo-up.sh
examples/local-libvirt/build-image.sh fedora-kdive-ready-44
sha256sum /var/lib/kdive/rootfs/local/fedora-kdive-ready-44.qcow2
```

On ppc64le the image name is `fedora-kdive-ready-44-ppc64le` in both commands. Keep the `sha256`
value with your records. It identifies the image that you built. There is no published value to
compare it with.

### 5. First use

```bash
export KDIVE_TOKEN=$(examples/local-libvirt/mint-token.sh)
export KDIVE_SERVER_URL=http://127.0.0.1:8000/mcp
uv run kdivectl doctor
uv run kdivectl images list
```

`doctor` must report no failed check, and `images list` must show your image. `kdivectl` first prints
`Tool ... not listed by server, cannot validate any structured content`, and `doctor` can say that the
libvirt URI targets a remote host. Both are expected on a healthy install. Then start your MCP
client in `~/src/linux` and follow the [core workflow](../guide/core-path.md). The
[local-libvirt example](../../examples/local-libvirt/README.md) describes the scripts, tokens and
settings.

### 6. Repeat the install

Use these steps to repair an install or to install a new version. First stop the stack. The start
applies database migrations, and the stop needs the checkout that matches the installed workers. A
plain `demo-down.sh` keeps your data.

```bash
cd ~/kdive
examples/local-libvirt/demo-down.sh
```

For a new version, check it out now. Then run:

```bash
just setup
export KDIVE_LIFECYCLE_WITNESS_DATABASE_URL='postgresql://kdive-witness-member:kdive-witness-local@localhost:5432/kdive' # pragma: allowlist secret
just prepare-local-libvirt-host
just check-local-libvirt
examples/local-libvirt/demo-up.sh
```

Before you move to another version, read [Release compatibility](#release-compatibility). After a
host reboot, follow [After a host reboot](runbooks/live-stack.md#after-a-host-reboot) first.

### 7. Removal

```bash
examples/local-libvirt/demo-down.sh --wipe --yes
```

This stops the stack and deletes the database, the object store and the KDIVE guests. It keeps the
checkout, the guest images, the installed packages and the host services. It also keeps
`~/.config/kdive/systems.toml` and the `.mcp.json` file in your kernel tree. To remove all of it,
reinstall the host.

### Limits

- Leave `KDIVE_VMCORE_RETENTION_DAYS` unset. Automatic deletion of published crash dumps is not
  verified in 0.6.0.
- If you take a vmcore capture before you import the
  [retention baseline](runbooks/vmcore-retention.md), you cannot import the baseline later
  ([#4045](https://github.com/randomparity/kdive/issues/4045)).
- [What 0.6.0 does not ship](platform-support.md#what-060-does-not-ship) lists the features that are
  switched off or not verified.

## Install paths

### From source

Source development targets Linux with Python 3.14 managed by `uv`.
Bootstrap with Git, Bash >= 4.4, `uv`, and `just`, and put `uv tool dir --bin` on `PATH`.
Then clone the repository and run its developer setup recipe:

```bash
git clone https://github.com/randomparity/kdive
cd kdive
just setup
```

The recipe installs the complete developer toolchain before syncing the locked environment,
building the capture-bootstrap manifest, installing Ansible collections, and installing and
running the commit hooks. Native libraries and tools come from distribution packages (root
or sudo required). On Debian/Ubuntu, install `sudo` before `just setup`, even when running
as root: the package-install helper invokes `sudo` for its bounded apt operations. Pinned
user tools go into `uv tool dir --bin`. These include `prek`,
ShellCheck, actionlint, Helm, gitleaks, and promtool. Docker and Compose are required
for developer setup, as are the compiler and native headers exercised by the tests.
Go tools build natively. On Debian 12, the distro Go 1.19 remains installed. When a pinned
Go tool needs building, setup reuses an existing Go with automatic toolchain selection
(Go 1.21 or later). Otherwise it downloads official native Go 1.27.5 into a temporary directory,
checks the committed SHA-256 before extraction, and shares that compiler across the needed
shfmt, actionlint, Helm and gitleaks builds. The directory is removed when those builds finish
or fail; system Go, shell profiles and formatter selection remain unchanged. Matching installed
tools are reused when their version/build metadata can be read, without a bootstrap download.
Official downloads and Go module access must be reachable. A bootstrap failure stops setup
with a remedy; restore access or provide compatible Go on PATH, then rerun `just setup`.

On POWER, setup installs the C++ compiler package of the family
(`g++` on Debian/Ubuntu, `gcc-c++` on Fedora) when `c++` is absent, because `uv sync`
compiles `grpcio` there. If ShellCheck is absent on Fedora POWER, setup installs the matching
RPM from the configured repositories under the host's DNF signature policy. If it is absent on
Debian/Ubuntu POWER and the apt candidate has upstream version 0.11.0, setup installs that
package. Other POWER setups build ShellCheck with Cabal. That source build installs `ghc` and
`cabal-install`, then downloads the package index and about 50 packages from Hackage over
plain HTTP (`http://hackage.haskell.org`, TCP port 80) with Cabal's default configuration.
Allow that outbound access, or install ShellCheck 0.11.0 by another means before setup.

KDIVE installs its pinned shfmt 3.13.1 into `build/dev-tools/bin` within each checkout.
`just lint-shell` and developer preflight prefer that formatter; when it is absent, they accept
only ambient shfmt 3.13.1. An invalid private formatter fails with a setup remedy. The isolated
commit hook retains its separate pin. Setup does not change host PATH or remove an existing
shared-user formatter; reconcile pre-existing host-tool drift through its owner before testing
retained-toolchain preservation. See [ADR-0732](../adr/0732-checkout-scoped-developer-shfmt.md).

An installation failure or inaccessible Docker daemon fails setup before dependency sync.
Setup preserves an existing Docker installation and does not change group membership or
start services: follow the reported access/startup remedy, then rerun setup. Distributions
without a known Docker engine package require an operator-configured engine or reachable
Docker context. The full installer runs on Linux; use a Linux development VM from macOS.

`just check-deps` keeps its lighter report and optional per-tier fixes for repository users;
`just check-deps --setup` verifies all developer requirements without installing them.
Live VM provisioning, guest images, and host worker services remain separate operator steps.
Choose a [run mode](#run-modes) below to configure backends and start the processes.

Test recipes use `uv`; hooks manage their Python/Go environments. Ansible regression tests
may inspect `/usr/bin/python3` to check host provisioning behavior, but do not require system
`pip`. See [ADR-0694](../adr/0694-complete-developer-setup.md).

The manifest recipe removes group-write permission from current-user-owned bootstrap files
and their ancestor directories, including checkout parents and external Python installations
(such as uv-managed Python), and the staging directory's ancestors. This supports a `0002`
umask without weakening runtime attestation. It logs each changed path, preserves sticky
shared directories, and does not change files owned by another user or remove world-write
permission. Remaining unsafe permissions still fail the build. For an intentionally
group-writable shared checkout, use a private checkout and interpreter instead. Direct manifest
`build` calls only change these permissions when passed `--prepare-permissions`; `verify`
and runtime verification never repair permissions.

### Container image

Released images are published to the GitHub Container Registry:

```bash
docker pull ghcr.io/randomparity/kdive:latest
```

The image runs any of five commands (`server` / `worker` / `reconciler` / `lifecycle-witness` /
`migrate`) via `python -m kdive <command>`. How releases are cut and tagged is described in
[the release process](../development/releasing.md).

## Host prerequisites

KDIVE is configured entirely through `KDIVE_*` environment variables. Every setting,
its default, and whether it is required is listed in
[the config reference](../guide/reference/config.md). At minimum the processes need a
Postgres DSN, S3 endpoint and credentials, and the three OIDC values.

### Module staging (worker hosts)

Installing a built kernel indexes its modules with the host's `depmod` (ADR-0346), so a
worker host needs `kmod` — `apt install kmod` on Debian/Ubuntu, `dnf install kmod` on
Fedora, or `zypper install kmod` on SUSE. Resolution is **not** `PATH`-based: `depmod` is looked for in `/usr/sbin`,
`/usr/bin`, `/sbin`, and `/bin` only, so a copy installed elsewhere will not be found.
The service `doctor` (`kdivectl doctor --json`) carries a `depmod_toolchain` check when
local-libvirt is enabled. Supported container deployments disable local-libvirt under ADR-0088,
so they do not report this local worker-host check. If local-libvirt is enabled, install `kmod`
on that worker host as described above.

### Development and CI toolchain

Running the code from source, and reproducing the `just ci` gate, needs a build
toolchain in addition to the runtime backends. `libvirt-python` has no prebuilt wheels
and compiles against the system libvirt **and Python** headers, so those headers must be
present before `uv sync`. `just check-deps` reports gaps and may offer remediation when run
interactively; inspect its proposed actions before accepting them. Developers should run
`just setup` to install these dependencies and the remaining developer tools automatically.
The package examples below are for manual preparation.

**Debian / Ubuntu:**

```bash
sudo apt install build-essential pkg-config libvirt-dev python3-dev \
  libelf-dev shellcheck shfmt git curl ca-certificates
```

**Fedora:**

```bash
sudo dnf install gcc gcc-c++ make pkgconf-pkg-config libvirt-devel python3-devel \
  elfutils-libelf-devel ShellCheck shfmt git curl
```

**SLES / openSUSE:**

```bash
sudo zypper install gcc make pkg-config libvirt-devel python3-devel \
  libelf-devel ShellCheck shfmt git curl
```

On ARM64 and POWER, the optional `live` group's drgn builds from source and requires
`autoconf`, `automake`, and `libtool` (`libtoolize` on PATH), alongside the native headers
listed above. Worker host preparation installs these packages for both architectures;
the control-plane image carries matching build and runtime libraries. Rust requirements
remain POWER-specific.

On POWER, complete the [architecture-specific prerequisites](
../development/cross-platform.md#ppc64le-only), including Rust, before installing `just`/`prek`
or syncing the environment. Then install [uv](https://docs.astral.sh/uv/) and the CLIs:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
uv tool install rust-just
just setup
```

#### Bash and GNU tools (all hosts; Homebrew on macOS)

Developer scripts need Bash 4.4 or later as the first `bash` on `PATH`, and the GNU
versions of coreutils, findutils, and grep ([ADR-0673](../adr/0673-developer-host-bash-and-gnu-tools-floor.md)).
Linux distributions supply these. `just check-deps` stops when Bash is older than 4.4, and
it reports a missing GNU tool in its Recommended tier.

macOS ships Bash 3.2 and BSD tools. Install the Homebrew versions:

```bash
brew install bash coreutils findutils grep
```

Then put them ahead of the system directories. Add these lines to `~/.zprofile`, so login
shells, terminals, and the git hooks they start get them:

```bash
eval "$(/opt/homebrew/bin/brew shellenv)"   # /usr/local/bin/brew on Intel Macs
for formula in coreutils findutils grep; do
  PATH="$(brew --prefix)/opt/$formula/libexec/gnubin:$PATH"
done
export PATH
```

Open a new terminal and check that `bash --version` shows 4.4 or later and
`realpath --version` shows GNU coreutils. GUI git clients do not read `~/.zprofile`, so a push
from one runs the pre-push hook with the system `bash`. Push from a terminal. The `gnubin`
directories hide the BSD `stat`, `find`, `grep`, and other tools in every shell that reads
this file.

The full `just ci` gate additionally exercises Docker (disposable Postgres/SeaweedFS via
testcontainers). Tests that need Docker skip cleanly when it is absent unless
`KDIVE_REQUIRE_DOCKER=1` is set. Install Docker Engine from your distribution, or from
[Docker's official apt repository](https://docs.docker.com/engine/install/ubuntu/) on
Ubuntu, and add your user to the `docker` group.

### Architecture-specific setup

For POWER source builds, follow the [cross-platform prerequisites](
../development/cross-platform.md#ppc64le-only) before installing the tools or running `just setup`.
That guide owns Rust, native-library build flags, and platform-specific tool installation. The
[platform guide](platform-support.md) owns supported guest/distro combinations and
[cross-architecture guests](platform-support.md#cross-architecture-guests).

Before the first start, run the provider preflight for the libvirt backend you intend to
use. The preflight reports missing prerequisites:

- Local provider: run `just check-local-libvirt`.
- Remote provider: run `just check-remote-libvirt HOST USER URI`.

See [remote-libvirt](providers/remote-libvirt.md) for remote-provider requirements.

### Provider limits in 0.6.0

A provision, reprovision, teardown, kernel install, boot, power action, forced crash, SysRq command or
vmcore capture now starts only if KDIVE could later prove that an interrupted one has ended (#3940,
#3941, #3942, #3943, #3989).

- **Remote-libvirt cannot prove that yet, and 0.6.0 switches it off**
  ([What 0.6.0 does not ship](platform-support.md#what-060-does-not-ship)). A new provision or
  reprovision there is refused with `capability_unsupported`. A System that the provider-host
  authority owns gets `conflict` (`authority_system_reprovision_unsupported`) for a reprovision.
  External boot, which covers a kernel that the authority applies, and `control.power` `resume`
  are refused with `capability_unsupported` too. Otherwise `runs.install`, `runs.boot`, `control.power` and
  `control.diagnostic_sysrq` there fail with `provider_change_not_recoverable`.
  **Before you upgrade, tear down every remote-libvirt System with the old version.** 0.6.0 cannot do
  it: the teardown job fails with `configuration_error` (`provider_change_not_recoverable`). This also
  holds for a `failed` System. The exception is a System that the provider-host authority owns.
- **Let running provisions, reprovisions, installs and boots finish before you upgrade.** KDIVE has no
  record of a call that the old version made. An interrupted job runs again if it has attempts left.
  If it has none, the System becomes `failed` without a teardown; run `systems.teardown` on it.
  After an install only the job and its Run fail. The guest may then hold parts of the kernel, so
  run `systems.reprovision` or `systems.teardown`. After a boot only the job fails;
  install and boot the Run again.
- **Install every Run again before you boot or debug it.** KDIVE did not record in which guest an
  older version installed a kernel, so it refuses `runs.boot` and `debug.start_session` with
  `install_not_recorded` until `runs.install` has succeeded again. This also holds for a guest that
  is running now. Finish debugging it before you upgrade: the new install and the boot after it
  restart the guest, and its state is lost. If the build of a Run has expired, the Run cannot be
  installed again; create a new Run with a new build. Runs whose kernel the provider-host authority applies are not affected.
- **Local-libvirt must run on the worker's own host**, through `qemu:///system`, `qemu:///session`
  or a local socket. A `KDIVE_LIBVIRT_URI` that names another host is refused with the same reason.
  A `?socket=` path must belong to a libvirt daemon on the worker's own host. KDIVE cannot check
  where a socket leads, and with one forwarded from another host, a reboot of the worker's host
  would wrongly count as proof that a request on the other host had ended.
- **Local-libvirt workers must run as host services** that record a boot ID, as the
  [live-stack runbook](runbooks/live-stack.md) sets them up. Others are refused with
  `worker_boot_id_missing`. The worker finds this out only when it starts the job, so a refused
  reprovision leaves its System `failed`, although the guest is untouched. Correct the worker, then
  run `systems.teardown`.
- **Expect more host reboots.** If a worker dies while it creates a guest, installs a kernel or
  boots a guest, or during a teardown that left the domain in place, only a reboot of the host proves
  that libvirt has finished. Until then the System is held; `systems.get` shows why in
  `data.recovery`.
- **A boot that loses its worker or its connection to libvirt now holds its System.** Older versions
  started such a boot again by themselves. Now no other job can change the System until the hold
  ends. A boot that only fails or reaches its time limit does not do
  this. To find a hold, look in `systems.get` for a `data.recovery` whose `operation` is `boot`. The
  way out is the one for other holds: record that the worker ended, then reboot the host. See
  [stopping a busy worker](runbooks/live-stack.md#stopping-a-busy-worker). KDIVE does
  not repeat the boot afterwards. Its job fails with `change_result_unknown`, and the user calls
  `systems.reprovision` or `systems.teardown`.
- **`systems.reprovision` is refused while a boot runs.** It returns `conflict` with the reason
  `system_held`. Older versions queued it and dropped the result of the boot. Wait for the boot job
  and call it again, or call `systems.teardown`, which is queued and starts after the current boot
  attempt. A boot that failed is not tried again while a teardown waits. Nothing
  interrupts the wait for a guest that never becomes ready, not even `jobs.cancel`, before its own
  time limit. With local libvirt that limit is `KDIVE_LIBVIRT_BOOT_WINDOW_S`, 900 seconds by default,
  after the old guest was stopped. For a guest without KVM it is multiplied by
  `KDIVE_LIBVIRT_TCG_DEADLINE_MULTIPLIER`, 10 by default. A libvirt call that hangs has no limit.
- **`control.power` holds its System too**, except for `resume`. If the worker or its connection to
  libvirt is lost during the action, the way out is the one for a boot. A `cycle` or `reset` that
  failed is not repeated by itself; its job fails with `power_not_repeated`.
- **`control.power` is refused after an unknown result.** If nobody can tell what the last install,
  boot, power action or SysRq command did, it returns `change_result_unknown`. Older versions let you reset such a
  guest. Call `systems.reprovision` or `systems.teardown`.
- **`control.force_crash` succeeds only if the guest was seen to crash.** Older versions called the
  System `crashed` after every request. If no crash is seen within 60 seconds, the job fails and the
  System stays `crashing`. KDIVE goes on looking, but does not ask the guest again. `vmcore.fetch` needs
  a `crashed` System, so without a seen crash there is no dump. The ways out, `systems.reprovision` and
  `systems.teardown`, destroy the evidence in the guest.
- **`vmcore.fetch` holds its System while the core is captured.** If the worker or its connection to
  libvirt is lost during the capture, the way out is the one for a boot. The capture is then tried again,
  if the System is still `crashed` and the job has attempts left. A new capture is refused for every
  remote-libvirt System, and for a local worker that does not run as a host service.
- **`control.force_crash` refuses a guest that does not run** (`guest_not_running`), for example one that
  has crashed or shut down by itself. It refuses every remote-libvirt System with
  `crash_not_observable`, and a local guest whose console has no kernel messages with a time.
- **`control.diagnostic_sysrq` sends its command only once.** Older versions sent it again after a
  failure. Now the job fails with `sysrq_not_repeated`, and the user calls it again if needed. The
  command holds its System only while it is sent, not while the output is read. If the worker or its
  connection to libvirt is lost while it is sent, the way out is the one for a boot.
- **The gdb debugger needs a server that runs as a systemd service** with the
  [service witness](systemd.md#recorded-starts-and-ends), in the first PID namespace of the host that
  runs the guests. Otherwise its calls are refused with `service_run_missing`. `drgn-live` sessions do
  not need this.
- **End all gdb sessions before you upgrade.** The old server does not let gdb leave the guest when it stops,
  so a running guest can keep breakpoints and halt later. A System that was debugged with a version that
  records debugger calls, but not yet the end of a session, is refused with `debugger_result_unknown` after
  the upgrade until its guest is booted or powered off.
- **Update the unit of the server**, so that it gives gdb the time to leave the guests at a stop. Copy
  `kdive-server.service` [again](systemd.md) and run `systemctl daemon-reload`, for a user unit
  `systemctl --user daemon-reload`. The installer or the playbook does this only for the live-stack unit.
- **gdb sessions are refused for every remote-libvirt System** with `provider_change_not_recoverable`.
- **A debugger call holds its System while it runs.** If gdb does not answer, the server ends it, and the
  session takes no more calls. After a call whose result is unknown, or if the server is lost while gdb is
  attached, most tools refuse the guest with
  `debugger_result_unknown` until `runs.boot` with `force=true`, `control.power` with `off`,
  `systems.reprovision` or `systems.teardown` has completed. If the virtual machine hangs, the hold stays; see
  [System held by a debugger call](runbooks/held-debugger.md).
- **The server and the reconciler read the console logs of local guests.** If you set
  `KDIVE_LIBVIRT_CONSOLE_ROOT` for the worker, set it for them too, and let them read that directory.
- **The server and the reconciler check whose a local guest is before they use it.** If you set
  `KDIVE_LIBVIRT_ROOTFS_ROOT` for the worker, set it for them too; with another value they refuse
  every local guest.
- **`runs.install` and `runs.boot` are refused for a `crashing` or `crashed` System**, with
  `system_crashed`. They would destroy the evidence.

### Local-libvirt host preparation

From a complete KDIVE checkout, prepare a local-libvirt host with the canonical Ansible-backed
recipe. It passes `--ask-become-pass`, so it requires an interactive become password and cannot run
unattended: the play installs distribution packages and writes system units as root, and this
repository holds no sudo credential to supply on the operator's behalf. On a host whose sudo
policy needs no password, an empty line on standard input answers the prompt; the
[host-installation producer](../development/coverage-qualification.md#host-installation-producer)
runs the recipe that way. It reads the lifecycle-witness database URL from the environment, so
the URL is not a process argument:

```bash
export KDIVE_LIFECYCLE_WITNESS_DATABASE_URL='<witness database URL>'
just prepare-local-libvirt-host
```

Before running the play, the recipe checks that the Ansible collections its roles need
(`deploy/ansible/requirements.yml`) can be resolved from `~/.ansible/collections` — the same tree
`just install-ansible-collections` installs to. Ansible resolves every module in an imported task
file at parse time, so a missing collection would otherwise break the play immediately, even for a
task guarded to run on a different host family. If a collection is missing, the recipe fails fast
and names `just install-ansible-collections` to run first.

The recipe installs and configures the local virtualization stack, worker lifecycle, project venv,
guestfs binding, and — on Debian and Ubuntu, which ship them `root:root 0600` — the `/boot` kernel
modes that guest-image builds need. It also installs an `/etc/kernel/postinst.d` hook that
re-applies those modes to a kernel a later upgrade installs, so no re-run is needed after one
(ADR-0668). Start a new login session after it completes so group
membership takes effect, then run `just check-local-libvirt`. Do not use `examples/local-libvirt/install-host.sh` as a
second installer; it only calls this recipe for compatibility with the example walkthrough.

On the supported Ubuntu AppArmor session deployment, the daemon's enforcing profile
is not per-domain guest confinement: libvirt reports security model `none` and QEMU
runs `unconfined`. [ADR-0741](../adr/0741-apparmor-session-confinement-posture.md)
accepts that documented posture without granting privileged libvirt access or
changing daemon ownership. Do not treat it as a confined multi-user deployment.
The host-install confinement assertion remains failing for unconfined guests;
this decision does not qualify the Debian host-install cell or release 0.5.0.

The play's external-boot recovery capacity gate reserves
`live_vm_host_external_boot_concurrent_activations` (3 by default here, 96 GiB at 32 GiB each)
free bytes per worker slot, sized for a typical developer or lab host rather than the
self-hosted CI runner's own override. The gate's failure message names no byte counts; compute
the requirement yourself as 32 GiB times the knob's value, compared against
`df -B1 --output=avail` on each worker's recovery root
(`/var/lib/kdive/live-workers/external-boot-recovery/<worker>`). A host with less free space than
that needs a lower value, passed as an extra `-e` on the full recipe invocation (the `just`
recipe itself does not forward extra arguments):

```bash
export KDIVE_LIFECYCLE_WITNESS_DATABASE_URL='<witness database URL>'
ANSIBLE_CONFIG=deploy/ansible/ansible.cfg uv run --with 'ansible-core==2.22.1' \
  ansible-playbook deploy/ansible/playbooks/local-libvirt-host.yml --ask-become-pass \
  -e "local_libvirt_host_operator_user=${USER:?set USER to the operator account}" \
  -e live_vm_host_external_boot_concurrent_activations=2
```

| Family | Host-preparation status | Limits and proof strength |
|---|---|---|
| Debian / Ubuntu | Admitted, subject to the Python 3.14 guestfs binding check | Ubuntu 26.04 has a matching system binding. Other releases need the same check; no separate live apply is recorded here. |
| Fedora | Admitted, subject to the Python 3.14 guestfs binding check | Fedora 44 has a matching system binding. The generic worker role also installs `guestfs-tools` for the mandatory `virt-inspector` step in remote `stage-volume`; this does not enable an ARM guest provider. |
| RHEL / Rocky / AlmaLinux | EL10 on x86_64 admitted with matching-source binding build; other releases need an import check. Not supported on ppc64le: host preparation refuses it ([ADR-0877](../adr/0877-remove-ppc64le-enterprise-host-install-cell.md)) | EL10 packages Python 3.14 in AppStream but `python3-libguestfs` for system Python 3.12. Enable CRB/CodeReady Builder and a distribution source repository before host preparation. The role builds the 3.14 binding from the signed source RPM matching installed `libguestfs`, outside the recreated worker venv; the installer then verifies the linked import. A build failure stops preparation. See [local-libvirt](providers/local-libvirt.md#family-differences-that-matter) and the [support table](platform-support.md#host-and-guest-distributions) for live proof status. |
| SLES / openSUSE Tumbleweed | Admitted, subject to the Python 3.14 guestfs binding check | Structurally checked; no live apply is claimed. openSUSE Leap is a cataloged guest, not an admitted worker host. |

For foreign-architecture emulator packages and their availability, use the
[per-distro emulator table](platform-support.md#cross-architecture-guests); package names are
intentionally not duplicated here.
For each distro's separate host and guest status, see the
[host and guest distribution table](platform-support.md#host-and-guest-distributions).

## Run modes

Pick one of the three deployment shapes:

- [Docker Compose](../../deploy/compose/README.md) — the app tier plus dev backends in one graph;
  the quickest way to a working endpoint for demos and evaluation.
- [Kubernetes (Helm)](runbooks/kubernetes-deploy.md) — the chart deploys the three core
  processes, a dedicated lifecycle witness, and the migrate Job against external backends.
- [systemd](systemd.md) — run the processes as host services against external backends.

## Optional fixture catalog override

The filesystem fixture catalog contains provider-scoped profiles identified by `provider`,
`name`, and `arch`. These profiles do not define kernel `CONFIG_*` or command-line policy;
use the [external-build contract](external-build-upload.md) for kernel requirements. Baseline
images are listed separately through `images.list`.

To install an editable copy of the packaged catalog:

```sh
python -m kdive install-fixtures --dest "$HOME/.config/kdive/fixtures/local-libvirt"
export KDIVE_FIXTURE_CATALOG_PATH="$HOME/.config/kdive/fixtures/local-libvirt"
```

Edit the manifest and referenced YAML files, and set `KDIVE_FIXTURE_CATALOG_PATH` consistently
for the server, worker, and reconciler. The image does not overwrite an operator-owned catalog.

For Helm, create a ConfigMap containing `manifest.yaml` and all files it references. ConfigMap
keys cannot contain `/`: put those files at the top level and change manifest paths to bare
filenames. Set `fixtures.configMapName` using the [deployment runbook](runbooks/kubernetes-deploy.md).
The chart mounts this catalog and sets its path on server, worker, and reconciler; migrate does
not load it.

Call `fixtures.validate` after the change. It returns the resolved path and available profiles,
or `configuration_error` for unusable catalog data. This checks the **server's** view; confirm
that other processes use the same files and configuration.
