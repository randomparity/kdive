set shell := ["bash", "-euo", "pipefail", "-c"]

# Pinned git-cliff version — referenced by the changelog recipe and release.yml (one place).
GIT_CLIFF := "git-cliff@2.13.1"

# Import path that puts the working tree's src/ first for every recipe that
# executes repository code (#1987). The project's editable install appends src/
# to sys.path AFTER ambient PYTHONPATH and site-packages, so a stale kdive
# earlier on sys.path -- an exported PYTHONPATH pointing at another checkout,
# or a non-editable install left in the venv when UV_NO_SYNC=1 suppresses uv's
# auto-repair -- silently feeds generators and guards outdated registry data
# whose rendered output matches the stale committed artifact: the gate passes
# locally and fails only in CI. Prepending src/ makes each verdict describe the
# exact tree being checked.
WORKTREE_PYTHONPATH := justfile_directory() + "/src" + "${PYTHONPATH:+:$PYTHONPATH}"

# List available recipes.
default:
    @just --list

# Complete developer setup: install native/tool dependencies, sync, collections, and hooks.
# Installs system packages (root/sudo), user tools, and ~/.ansible/collections.
setup: (check-deps "--install-developer") sync build-capture-bootstrap-manifest install-ansible-collections install-hooks
    @echo "Development environment is ready."

# Stage and verify attestation for the explicitly selected worker interpreter. This is
# intentionally unprivileged and never writes /usr; operators install in a separate step.
# Remove group write from current-user-owned manifest inputs and their ancestors, including
# checkout parents and external Python installations, plus the staging directory ancestors.
build-capture-bootstrap-manifest interpreter=".venv/bin/python" output="build/capture-bootstrap-manifest.json":
    {{interpreter}} scripts/generate/build-capture-bootstrap-manifest.py build --prepare-permissions --interpreter {{interpreter}} --source-root src --output {{output}}
    {{interpreter}} scripts/generate/build-capture-bootstrap-manifest.py verify --interpreter {{interpreter}} --source-root src --manifest {{output}}

# Privileged operator action. The script requires euid 0, installs atomically as root:root mode
# 0644, and verifies byte identity with the already-staged manifest.
install-capture-bootstrap-manifest staged="build/capture-bootstrap-manifest.json" destination="/usr/share/kdive/capture-bootstrap-manifest.json":
    .venv/bin/python scripts/generate/build-capture-bootstrap-manifest.py install --staged {{staged}} --destination {{destination}}

# Report missing host packages with distro-specific install hints. Report-only in CI / when piped;
# at an interactive terminal it offers a [y/N] install per tier (pass -y to install unattended).
# --setup verifies all developer dependencies; --install-developer installs them first.
# Provider/VM preparation remains separate.
check-deps *ARGS:
    ./scripts/check-setup-deps.sh {{ARGS}}

# Preflight: can this host run the local-libvirt provider? (report-only)
check-local-libvirt:
    ./scripts/operations/check-local-libvirt.sh

# Onboard the local-libvirt demo project (preflight + seed budget/quota). See #497.
setup-local-libvirt:
    ./scripts/operations/setup-local-libvirt.sh

# Prepare this host for the local-libvirt provider. Supply the witness DSN through the
# environment so it is passed to Ansible stdin rather than a process argument. Requires an
# interactive become password (--ask-become-pass): the play installs packages and writes system
# units as root. The play pins its own interpreter, so uv's ephemeral env is not used for modules.
#
# Preflights that the collections the play's roles need (deploy/ansible/requirements.yml) can be
# resolved at all, in the same ~/.ansible/collections tree `install-ansible-collections` installs
# to. Ansible resolves every module in an imported task file at parse time, so a missing
# collection breaks the play immediately with an opaque `unknown-module` error rather than only
# on the host family whose tasks need it (#2782). This is a read-only presence check, never a
# second `ansible-galaxy` install path (#2499): `install-ansible-collections` stays the only
# recipe that installs collections.
prepare-local-libvirt-host:
    test -n "${KDIVE_LIFECYCLE_WITNESS_DATABASE_URL:-}" || { echo "set KDIVE_LIFECYCLE_WITNESS_DATABASE_URL" >&2; exit 2; }
    uv run python3 scripts/guards/check_ansible_collections.py --presence-only \
        deploy/ansible/requirements.yml ~/.ansible/collections \
        || { echo "missing Ansible collections -- run 'just install-ansible-collections'" >&2; exit 2; }
    ANSIBLE_CONFIG=deploy/ansible/ansible.cfg uv run --with 'ansible-core==2.22.1' ansible-playbook deploy/ansible/playbooks/local-libvirt-host.yml --ask-become-pass -e "local_libvirt_host_operator_user=${USER:?set USER to the operator account}"

# Fund a dev-stack project + mint a token (preflight, migrate, seed, verify; KDIVE_PROJECT=demo). See #834.
onboard:
    ./scripts/live-stack/onboard.sh

# Preflight: can the remote-libvirt provider reach a target host? (report-only)
check-remote-libvirt host user="root" uri="":
    ./scripts/operations/check-remote-libvirt.sh {{host}} {{user}} {{uri}}

# Onboard the remote-libvirt demo project (preflight + token + audited budget/quota). See #497.
setup-remote-libvirt host user="root" uri="":
    ./scripts/operations/setup-remote-libvirt.sh {{host}} {{user}} {{uri}}

# Create the venv and install pinned dependencies from the lockfile.
sync:
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ "$(uname -m)" == ppc64le ]]; then
        export GRPC_PYTHON_BUILD_SYSTEM_OPENSSL=1 GRPC_PYTHON_BUILD_SYSTEM_ZLIB=1
    fi
    uv sync --locked

# Install the pinned Ansible collections from the source lock. `just setup` and CI both call
# this recipe, so the developer path and CI resolve the same pinned commits from one definition
# rather than two command strings that can drift (#2499). CI additionally points
# ANSIBLE_GALAXY_SERVER at a dead port, making the "sources only, never Galaxy" boundary
# executable there, and verifies the result separately -- that check rejects any collection
# outside the pinned four, which a developer's shared collections directory is free to hold.
#
# Not idempotent and not confined to the checkout: --no-cache re-clones all four repositories
# on every run, and the install claims those four names in ~/.ansible/collections, ansible's
# default user path, which may hold unrelated collections this repository knows nothing about.
install-ansible-collections:
    uv run --with 'ansible-core==2.22.1' ansible-galaxy collection install \
        --requirements-file deploy/ansible/requirements-ci.lock.yml \
        --collections-path ~/.ansible/collections --no-deps --no-cache

# Install commit and push hooks; run only the commit stage across the tree once.
install-hooks:
    prek install --hook-type pre-commit --hook-type pre-push
    prek run -a

# Lint and check formatting (read-only; mirrors CI).
lint:
    uv run ruff check .
    uv run ruff format --check .

# Apply lint fixes and reformat in place.
format:
    uv run ruff check --fix .
    uv run ruff format .

# Validate independent live-coverage ownership without claiming live qualification.
coverage-check:
    uv run python -m scripts.coverage_campaign check

# Type-check the whole tree (src + tests). Whole-tree, not `src`: this is the single
# definition CI and the pre-commit ty hook both invoke, and the only place tests/ is
# type-checked (scoping to src once let a test-tree type error merge green).
type:
    uv run ty check

# The gated-tier exclusion, defined once so what `test`, `test-verbose`, `test-lf`,
# `test-changed`, and `test-collect-order` select cannot drift apart. The bare expression
# rather than `-m "…"`, because bash recipes need it as a shell value. Split from the
# parallelism below: the recipes deliberately differ on parallelism and must not differ on
# selection.
_TEST_MARKERS := 'not live_vm and not live_stack and not agent_smoke'

# Worker count and the cap, explained under `test:` below. Its own variable because `test-lf`
# takes the cap without the scheduler flag: on a warm cache `--lf` reruns a handful of tests,
# where there is no straggler tail for `--dist worksteal` to shorten. A cold or stale cache
# makes it a full run under xdist's default `load` scheduler, which is the cost of matching
# the flag set to the recipe's normal case rather than its fallback.
_TEST_WORKERS := '-n auto --maxprocesses=16'

# What every whole-suite recipe runs under.
#
# With `_TEST_MARKERS` above, this is also how you reproduce the gate's topology by hand: a
# `test-verbose` run with arguments is serial, so an xdist-caused failure can vanish under it.
# Run that case as direct pytest under `PYTHONHASHSEED=0` (xdist workers must agree on
# collection order — see `test:` below) carrying `-m "<_TEST_MARKERS>"` and these flags, plus
# `-vv --tb=long` — no fourth copy of the flag list, which is what this split exists to end.
_TEST_XDIST := _TEST_WORKERS + ' --dist worksteal'

# Run the test suite, excluding the gated live_vm, live_stack, and agent_smoke suites.
# (oidc_issuer-marked tests stay selected; they skip cleanly without the issuer container.)
#
# `-n auto` runs the suite in parallel via pytest-xdist; workers share one Postgres and one
# SeaweedFS container per run (xdist_backend). `--maxprocesses=16` caps the worker count on
# high-CPU-count machines (e.g. 128-logical-CPU ppc64le POWER hosts where -n auto falls back
# to multiprocessing.cpu_count()=128 when psutil is absent): saturating a single shared
# container causes timing-sensitive tests to flap. The flag lives here, not in addopts,
# because --maxprocesses is a pytest-xdist option and bare pytest (used by the image-smoke
# CI step with --no-project) would reject it as unrecognised. CI runners have ≤8 CPUs so
# the cap is never reached there (#1921).
# `--dist worksteal` lets an idle worker pull queued tests from a busy worker's queue
# instead of running its up-front chunk to completion (the `load` default); durations here
# range from ~2ms to hundreds of ms per test, so worksteal shortens the straggler tail
# (#1332). It only changes execution order, not collection order, so it doesn't interact
# with the collection detector below. PYTHONHASHSEED is pinned so every xdist worker
# collects parametrized tests in the same order. It defaults to 0 but is overridable: the
# weekly test-ordering workflow sets the run number as a concrete seed, records it in the
# log and job summary, and surfaces order-dependent assertions reproducibly with
# `PYTHONHASHSEED=<seed> just test-shard <shard>` (#2065). That workflow also runs `test-collect-order`
# under the fixed seeds 1 and 2, directly detecting parametrization backed by an unsorted
# set from the resulting ordered node-id diff (#2072).
#
# `-q` bounds nothing on the failure path: it drops the per-test progress line and the header
# and nothing else. Every failure still prints a traceback under pytest's default `--tb=auto`,
# which long-styles the first and last frame — full source context and argument values — and
# short-styles only what is between them. `--tb=short` is what bounds it (ADR-0577): a
# `file:line: in func` entry and its source line for *every* frame, plus the failing
# expression and the assertion message — roughly half the bytes of a real failing run,
# each failure still individually diagnosable. (Captured log/stdout sections read the same
# under `short` as under `long`; only `--tb=no` drops them, along with everything else.)
# `test-lf` and `test-changed` carry the same bound: both can fall back to the whole suite —
# an empty `--lf` cache, an unmappable change — so both have the same mass-failure shape.
# `just test-verbose <paths>` is the escalation when a full frame or an assertion diff is
# actually needed.
# Extra arguments go to pytest unchanged; pytest keeps the last value of a repeated option such
# as `--maxprocesses`, which is how `test-linux` lowers the worker cap.
test *ARGS:
    PYTHONHASHSEED="${PYTHONHASHSEED:-0}" uv run python -m pytest -m "{{_TEST_MARKERS}}" {{_TEST_XDIST}} -q --tb=short {{ARGS}}


# CI partitions the ordinary suite by path; local test/ci still run every selected test.
# New test paths belong to other automatically. Every shard retains the gate's marker exclusion,
# parallelism, hash seed and failure output. Each invocation owns its own test backends.
# stack-scripts takes about half of the time that is left after mcp-db (#4053).
test-shard shard:
    #!/usr/bin/env bash
    set -euo pipefail
    case '{{shard}}' in
      mcp-db) paths=(tests/mcp tests/db) ;;
      stack-scripts) paths=(tests/integration/live_stack tests/scripts) ;;
      other)
        paths=(tests --ignore=tests/mcp --ignore=tests/db
          --ignore=tests/integration/live_stack --ignore=tests/scripts)
        ;;
      *) echo 'expected shard: mcp-db, stack-scripts or other' >&2; exit 2 ;;
    esac
    PYTHONHASHSEED="${PYTHONHASHSEED:-0}" uv run python -m pytest -m "{{_TEST_MARKERS}}" {{_TEST_XDIST}} -q --tb=short "${paths[@]}"


# Run the `test` selection in a Linux container at the container engine's native
# architecture (ADR-0717). This is the unit gate on macOS, where a host `just test` is not
# regression evidence. It tests the committed `sha` (default HEAD), never uncommitted edits;
# a dirty tree gets a warning. The git common directory is mounted read-only, so the run works
# from a worktree and changes nothing in the checkout. `CONTAINER_ENGINE` selects `docker`
# (default) or `podman` (`podman machine` on macOS; `CONTAINER_CONNECTION` picks the
# connection). The xdist worker cap fits the engine's memory; an explicit `-n` or
# `--maxprocesses` replaces it. Extra arguments go to `just test`, with the same shell
# splitting as `test-verbose`.
test-linux $sha="HEAD" *ARGS:
    #!/usr/bin/env bash
    set -euo pipefail
    engine="${CONTAINER_ENGINE:-docker}"
    case "$engine" in
      docker)
        socket=/var/run/docker.sock
        engine_args=()
        memory_format='{{{{.MemTotal}}'
        ;;
      podman)
        # `podman machine` reports the socket as a URI, and SELinux in its VM denies the
        # socket to a labeled container.
        socket="$(podman info --format '{{{{.Host.RemoteSocket.Path}}')"
        socket="${socket#unix://}"
        engine_args=(--security-opt label=disable)
        memory_format='{{{{.Host.MemTotal}}'
        ;;
      *)
        echo "test-linux: CONTAINER_ENGINE must be docker or podman, not '$engine'" >&2
        exit 2
        ;;
    esac
    # An xdist worker grows to 1.2-1.7 GiB by the end of a run, and the pytest controller,
    # PostgreSQL and SeaweedFS take about 1.2 GiB in the engine VM. Below 6 GiB even one
    # worker was OOM-killed. Keep 1.5 GiB for the rest and 1.5 GiB per worker, at most 8 (the
    # shared PostgreSQL lock limit).
    memory="$("$engine" info --format "$memory_format" 2>/dev/null)" || memory=""
    if [[ $memory =~ ^[0-9]+$ ]]; then
      memory_mib=$((memory / 1048576))
      if ((memory_mib < 6144)); then
        if [[ $engine == podman ]]; then
          fix='podman machine stop; podman machine set --memory 8192; podman machine start'
        else
          fix='raise the Docker Desktop memory limit (Settings > Resources) to 8 GiB'
        fi
        echo "test-linux: $engine has $memory_mib MiB of memory; the suite needs at least" \
          "6144 MiB. Give the engine VM more memory: $fix" >&2
        exit 1
      fi
      workers=$(((memory_mib - 1536) / 1536))
      if ((workers > 8)); then
        workers=8
      fi
      echo "test-linux: $engine has $memory_mib MiB; at most $workers xdist workers" >&2
    else
      workers=8
      echo "test-linux: warning: cannot read the $engine memory; at most 8 xdist workers" >&2
    fi
    # xdist clamps a numeric `-n` to `--maxprocesses`, so an explicit worker count in the
    # arguments replaces the memory cap with the lock limit of 8 instead of following it.
    set -- {{ARGS}}
    cap=("--maxprocesses=$workers")
    for arg in "$@"; do
      case "$arg" in
        -n | -n* | --numprocesses | --numprocesses=* | --maxprocesses | --maxprocesses=*)
          cap=(--maxprocesses=8)
          echo "test-linux: the arguments set the worker count; the memory cap is not used" >&2
          break
          ;;
      esac
    done
    commit="$(git rev-parse --verify --end-of-options "$sha^{commit}")"
    if [[ -n "$(git status --porcelain)" ]]; then
      echo "test-linux: warning: uncommitted changes are not tested; testing $commit" >&2
    fi
    common_dir="$(git rev-parse --path-format=absolute --git-common-dir)"
    "$engine" build --quiet --tag kdive-test-linux tests/container >/dev/null
    if ! "$engine" run --rm "${engine_args[@]}" --volume "$common_dir:/repo:ro" \
      --entrypoint test kdive-test-linux -r /repo/HEAD; then
      echo "test-linux: $engine cannot read the git directory $common_dir in a container;" \
        "share that path with the engine VM, or run from a checkout under a shared path" >&2
      exit 1
    fi
    exec "$engine" run --rm --init "${engine_args[@]}" \
      --volume "$common_dir:/repo:ro" \
      --volume "$socket:/var/run/docker.sock" \
      --volume kdive-test-backend-witnesses:/home/tester/backend-witnesses \
      --volume kdive-test-linux-uv-cache:/home/tester/.cache/uv \
      --env PYTHONHASHSEED \
      --env TESTCONTAINERS_HOST_OVERRIDE=host.docker.internal \
      --add-host host.docker.internal:host-gateway \
      kdive-test-linux "$commit" "${cap[@]}" "$@"

# Detect hash-order-dependent pytest collection directly and reproducibly (#2072). The
# weekly suite's shared per-run seed makes every xdist worker collect identically, so
# collection drift needs a separate comparison rather than an xdist mismatch. Both direct
# pytest runs select the same gated tier as `test` through `_TEST_MARKERS`; fixed valid
# PYTHONHASHSEED values make the verdict and the unified node-id diff reproducible locally.
# Optional arguments exist for a focused reproduction; without them the whole tier is
# collected. As in `test-verbose`, interpolation is unquoted and shell-split.
test-collect-order *PATHS:
    #!/usr/bin/env bash
    set -euo pipefail
    first="$(mktemp)"
    second="$(mktemp)"
    trap 'rm -f "$first" "$second"' EXIT
    PYTHONHASHSEED=1 uv run python -m pytest -m "{{_TEST_MARKERS}}" \
      --collect-only -q {{PATHS}} | sed -n '/::/p' > "$first"
    PYTHONHASHSEED=2 uv run python -m pytest -m "{{_TEST_MARKERS}}" \
      --collect-only -q {{PATHS}} | sed -n '/::/p' > "$second"
    diff -u --label PYTHONHASHSEED=1 --label PYTHONHASHSEED=2 "$first" "$second"

# Same selection as `test:` with full error output for inspection: `-vv` restores complete
# assertion introspection and diffs and `--tb=long` keeps every frame, where `test:` runs
# `--tb=short`. Optional arguments scope the run to the failing files, so a failure can be
# escalated to readable output without re-running the whole suite loudly or hand-assembling
# flags. `{{PATHS}}` interpolates unquoted and the shell re-splits it, so an argument
# containing a space does not survive: `-k retryable` works, `-k "a or b"` does not — use
# direct pytest for that.
#
# Passing *any* argument drops xdist and runs serially — the test is "did you pass arguments",
# not "did you pass paths", so `just test-verbose -x` runs the whole suite serially too.
# Interleaving up to 16 workers' output defeats the point of the recipe you reach for in order
# to *read* a failure, and every escalation flag (`-x`, `--pdb`) wants the same serial
# ordering (ADR-0577). A bare `just test-verbose` keeps the parallelism, because the whole
# suite serially is not a loop anyone waits on.
#
# Serial execution is a different topology from the gate's, so a failure caused by xdist
# itself — worker-scoped container resources, cross-worker contention, worksteal ordering —
# can vanish under escalation. For that case run pytest directly with the gate's parallelism
# and verbose output — described beside `_TEST_XDIST` above.
#
# The marker exclusion is `_TEST_MARKERS` either way, so selection stays identical to `test:`.
test-verbose *PATHS:
    PYTHONHASHSEED="${PYTHONHASHSEED:-0}" uv run python -m pytest -m "{{_TEST_MARKERS}}" {{ if PATHS == '' { _TEST_XDIST } else { '' } }} -vv --tb=long {{PATHS}}

# Rerun the tests that failed on the previous run, failures first — the fast inner loop
# (#1334, ADR-0420). Additive: `just test` stays the full pre-push gate and this never runs
# in CI. Same marker exclusion and pinned PYTHONHASHSEED as `test:`, so a stale/empty --lf
# cache (pytest then runs everything) still skips the gated live tiers and collects stably.
test-lf:
    PYTHONHASHSEED="${PYTHONHASHSEED:-0}" uv run python -m pytest -m "{{_TEST_MARKERS}}" --lf {{_TEST_WORKERS}} -q --tb=short

# Run only the tests your working changes touch — the fast inner loop (#1334, ADR-0420).
# scripts/select_changed_tests.py maps each changed src file to every tests/**/test_<stem>.py
# and lists changed test files directly; it prints `__ALL__` when a change is unmappable (a
# src file with no named test, a conftest, pyproject.toml, this justfile), which falls back
# to the full suite here. The map is by name, not import graph, so a change to a widely
# imported module runs only its own named test — `just test` stays the gate for the rest.
test-changed:
    #!/usr/bin/env bash
    set -euo pipefail
    marks="{{_TEST_MARKERS}}"
    run_full() {
      PYTHONHASHSEED="${PYTHONHASHSEED:-0}" uv run python -m pytest -m "$marks" {{_TEST_XDIST}} -q --tb=short
    }
    # Command substitution (not `< <(...)`) so a selector crash is caught, not read as "no
    # changed tests" — a false green is the one failure this recipe must never produce.
    if ! output="$(python3 scripts/select_changed_tests.py)"; then
      echo "changed-test selector failed — running the full suite" >&2
      run_full
      exit
    fi
    if [[ "$output" == "__ALL__" ]]; then
      echo "changed set is broad or unmappable — running the full suite"
      run_full
    elif [[ -z "$output" ]]; then
      echo "no changed tests detected — nothing to run (use 'just test' for the full suite)"
    else
      mapfile -t targets <<< "$output"
      printf 'running %d changed-test target(s):\n' "${#targets[@]}"
      printf '  %s\n' "${targets[@]}"
      # Exit 5 ("no tests collected") means every selected test was gated out by $marks
      # (a changed live_vm/live_stack/agent_smoke test) — report it, don't abort as a
      # false-red under set -e. Other non-zero codes are real failures and propagate.
      rc=0
      PYTHONHASHSEED="${PYTHONHASHSEED:-0}" uv run python -m pytest "${targets[@]}" -m "$marks" {{_TEST_XDIST}} -q --tb=short || rc=$?
      if [[ "$rc" -eq 5 ]]; then
        echo "all selected tests are gated (live_vm/live_stack/agent_smoke) — none ran; use 'just test' or a live recipe"
        exit 0
      fi
      exit "$rc"
    fi

# Run the doc-driven agent-smoke tier (#1370, ADR-0411): a deterministic walker drives the
# agent-index.md golden path over the served surface and fails on any stall. Non-PR-gate like
# the live tiers and NOT in `ci` — the harness for the deferred nightly live-LLM agent. It is
# infra-free (built app over a closed pool + dummy KDIVE_S3_* test env), so it needs no stack.
# --strict-markers fails a mis-marked test. Exit 5 ("no tests collected") is a FAILURE here, not
# a clean skip (#2540): the tier has carried marked tests since ADR-0411, so the tolerance's
# original "marked suite absent" justification no longer holds, and what it now covers is a run
# that silently stopped selecting them — the same silent green ADR-0389 kills for the live tiers,
# in a sibling recipe. (An import failure is a collection ERROR, exit 2, which never reached this
# branch; markers dropped or a carrier moved out of rootdir is what actually yields 5.)
test-agent-smoke:
    #!/usr/bin/env bash
    set -euo pipefail
    rc=0
    uv run python -m pytest -m agent_smoke --strict-markers -q || rc=$?
    if [[ "$rc" -eq 5 ]]; then
      echo "just test-agent-smoke: pytest collected no agent_smoke test, so this run proved" >&2
      echo "nothing and is not a pass. Exit 5 means every test was deselected and none was" >&2
      echo "left to run: either the tier's markers were dropped, or its carrier moved out of" >&2
      echo "pytest's rootdir. A carrier that fails to IMPORT is a collection error (exit 2)." >&2
      exit 1
    fi
    exit "$rc"

# Needs a KVM/libvirt host with a kdump-enabled guest. The marker selects all three native
# families, so preflight declares all three: an unsatisfied contract is RED here, matching the
# native spine in `.github/workflows/live.yml` rather than skipping through to a green exit.
#
# A run that proved nothing is RED here, never green (#2540). pytest exits 0 when every proof
# skips and 5 when none is collected, so neither code distinguishes "the tier passed" from "the
# tier never ran" — the silent green ADR-0389 exists to kill. Gate on the same '<N> passed'
# summary the hosted spine greps, which #2048 closed for the tcg tier and #2517 for its recipe.
#
# The emulated foreign-arch tier is `just test-live-tcg`, excluded here so the native run stays fast.
# Run the native live_vm suite (throwaway + provisioned + debug-stepping families).
test-live:
    #!/usr/bin/env bash
    set -euo pipefail
    ./scripts/live-vm/preflight-env.sh throwaway provisioned debug-stepping
    summary="$(mktemp)"
    trap 'rm -f "$summary"' EXIT
    rc=0
    # `pipefail` above is load-bearing: without it `| tee` would report tee's status and turn a
    # genuinely failing proof run into a second silent green.
    uv run python -m pytest -m "live_vm and not live_vm_tcg" -q | tee "$summary" || rc=$?
    if ! ./scripts/pytest-terminal-summary-has-passes.sh "$summary"; then
      echo "just test-live: no '<N> passed' summary from the native live_vm tier (pytest rc=$rc)." >&2
      echo "A skipped, empty, or wholly failed tier proved nothing and must never read green." >&2
      echo "Read the SKIPPED reasons above: a proof-level gate outside the native preflight" >&2
      echo "contract (KDIVE_DATABASE_URL, say) skips every proof while preflight reports success." >&2
      exit 1
    fi
    exit "$rc"

# --strict-markers fails a mis-marked test. Needs the foreign qemu emulator (e.g.
# qemu-system-ppc64) AND a running stack (`just stack-backends` + fixtures + `just onboard`).
# preflight-env.sh covers the tcg ENV CONTRACT only; a prerequisite outside it — the proofs' own
# KDIVE_DATABASE_URL gate, say — still skips at run time, which the summary gate below turns red.
#
# A run that proved nothing is RED here, never green (#2517): pytest exits 0 when every proof
# skips and 5 when none is collected, so neither code distinguishes "the tier passed" from "the
# tier never ran". Gate on the same '<N> passed' summary the hosted spine greps, which closed
# this hole for CI in #2048 while this developer-facing recipe kept it.
#
# Run the emulated foreign-arch (TCG) tier: the four ppc64le provision→boot→crash→retrieve proofs.
test-live-tcg:
    #!/usr/bin/env bash
    set -euo pipefail
    ./scripts/live-vm/preflight-env.sh tcg
    summary="$(mktemp)"
    trap 'rm -f "$summary"' EXIT
    rc=0
    # `pipefail` above is load-bearing: without it `| tee` would report tee's status and turn a
    # genuinely failing proof run into a second silent green.
    uv run python -m pytest -m live_vm_tcg --strict-markers -q | tee "$summary" || rc=$?
    if ! ./scripts/pytest-terminal-summary-has-passes.sh "$summary"; then
      echo "just test-live-tcg: no '<N> passed' summary from the live_vm_tcg tier (pytest rc=$rc)." >&2
      echo "A skipped, empty, or wholly failed tier proved nothing and must never read green." >&2
      echo "Read the SKIPPED reasons above: a proof-level gate outside the tcg preflight contract" >&2
      echo "(KDIVE_DATABASE_URL, say) skips every proof while preflight itself reports success." >&2
      exit 1
    fi
    exit "$rc"

# --strict-markers fails a mis-marked test. Needs an operator-provided qemu+tls:// host
# (KDIVE_LIVE_VM_REMOTE_URI + base-image volume + KDIVE_S3_* + a running reconciler); the
# require_live_vm_remote gate skips cleanly with no remote env and fails loud on a partial one
# (docs/operating/runbooks/remote-live-stack.md).
#
# pytest exit 5 ("no tests collected") is a FAILURE here, not a clean skip: it means no
# live_vm_remote test ran, so the run proved nothing either way. Today it means the family has zero
# carriers (ADR-0425 shipped the marker and gate ahead of the first remote proof). It would also
# fire if a future carrier skipped at MODULE level, which likewise yields exit 5 — hence the gate
# belongs inside the test, where an absent remote env is a reported skip and exit 0 (#1627).
#
# Run the remote-libvirt live_vm family: direct provider ops against a genuinely remote qemu+tls:// host.
test-live-remote:
    #!/usr/bin/env bash
    set -euo pipefail
    summary="$(mktemp)"
    trap 'rm -f "$summary"' EXIT
    rc=0
    uv run python -m pytest -m live_vm_remote --strict-markers -q | tee "$summary" || rc=$?
    if [[ "$rc" -eq 5 ]]; then
      echo "no live_vm_remote test ran — this recipe proved nothing, so it is not a pass." >&2
      echo "pytest collected nothing. Either no test carries the marker (ADR-0425 shipped the" >&2
      echo "gate ahead of the first remote proof), or a carrier skipped at module level." >&2
      echo "Mark the remote-libvirt proofs and call require_live_vm_remote() INSIDE the test —" >&2
      echo "an absent remote env is then a reported skip, not an empty run (#1627)." >&2
      exit 1
    fi
    if ! ./scripts/pytest-terminal-summary-has-passes.sh "$summary"; then
      echo "no live_vm_remote test ran — this recipe proved nothing, so it is not a pass." >&2
      exit 1
    fi
    exit "$rc"

# Apply database migrations using the live-stack default environment.
stack-migrate:
    ./scripts/live-stack/apply-migrations.sh

# Bring up the compose backends, create and verify the artifacts bucket, and migrate the
# schema. This is NOT a running stack: scripts/live-stack/stack-services.sh starts libvirt and
# the host processes, and `just onboard` funds a project. See docs/operating/runbooks/live-stack.md.
#
# One line, because the bring-up script owns the backend readiness contract (ADR-0655): the
# recipe and the script were two implementations of it, and only the recipe's propagated the
# bucket one-shot's exit status.
stack-backends:
    ./scripts/live-stack/stack-services.sh --stage backends

# Print a bearer token from the bundled Helm-demo mock-OIDC issuer (Kubernetes):
#   export KDIVE_TOKEN=$(just demo-token)                  # full admin grant (default)
#   export KDIVE_TOKEN=$(just demo-token --role viewer)    # narrowed, to test an RBAC denial
# Demo-only. KDIVE_DEMO_{NAMESPACE,FULLNAME,CONTEXT} override the target release.
demo-token *ARGS:
    @./scripts/demo-token.sh {{ARGS}}

# Run the live_stack suite (needs `just stack-backends` + VM fixtures). --strict-markers fails a
# mis-marked test instead of silently deselecting; pytest exit 5 ("no tests collected", e.g.
# the marked driver not yet present) is tolerated as a clean skip, other codes propagate.
test-live-stack:
    #!/usr/bin/env bash
    set -euo pipefail
    rc=0
    uv run python -m pytest -m live_stack --strict-markers -q || rc=$?
    if [[ "$rc" -eq 5 ]]; then
      echo "no live_stack tests collected — skipping cleanly (stack/fixtures or marked suite absent)"
      exit 0
    fi
    exit "$rc"

# `test-live-stack` also collects the local spine, which needs local guest-image fixtures this
# host may not carry; scoping to the remote module lets an operator proving the remote tier read
# one signal. NOT the same tier as `test-live-remote`, which selects the live_vm_remote
# (direct-provider) family by marker. See docs/operating/runbooks/remote-live-stack.md.
# Run ONLY the remote-libvirt arm of the live_stack suite (needs a genuinely remote qemu+tls host).
test-live-stack-remote:
    #!/usr/bin/env bash
    set -euo pipefail
    rc=0
    uv run python -m pytest tests/integration/test_remote_live_stack.py \
      -m live_stack --strict-markers -q || rc=$?
    if [[ "$rc" -eq 5 ]]; then
      echo "no remote live_stack tests collected — skipping cleanly (remote config absent)"
      exit 0
    fi
    exit "$rc"

# Mutation-test ONE module against an explicit test path (see docs/development/mutation-testing.md).
# Reports surviving mutants — code changes no test caught. mutmut runs ephemerally (not a locked dep).
#   just mutate src/kdive/domain/errors.py tests/domain/test_errors.py
mutate source *tests:
    uv run --with 'mutmut==3.6.0' python scripts/mutate.py {{source}} {{tests}}

# Build wheel + sdist with build info baked in, then remove the stamp so it never lingers
# in the editable checkout (a leftover would shadow live-git version reporting). Pass
# release=true only when building from a release tag.
build release="false":
    #!/usr/bin/env bash
    set -euo pipefail
    trap 'rm -f src/kdive/_buildinfo.py' EXIT
    ./scripts/stamp-buildinfo.sh "{{release}}"
    uv build

# Regenerate CHANGELOG.md from conventional-commit history (Keep a Changelog).
changelog:
    uvx {{GIT_CLIFF}} --output CHANGELOG.md

# Start the operator backing services (Postgres + SeaweedFS + mock OIDC) for a live run.
compose-up:
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ -z "${KDIVE_LIFECYCLE_WITNESS_DATABASE_URL:-}" ]]; then
      endpoint="$(KDIVE_POSTGRES_PORT="${KDIVE_POSTGRES_PORT:-5432}" bash scripts/live-stack/backend-endpoint.sh KDIVE_POSTGRES_PORT)"
      export KDIVE_LIFECYCLE_WITNESS_DATABASE_URL="postgresql://kdive-witness-member:kdive-witness-local@${endpoint}/kdive" # pragma: allowlist secret — local dev only
    fi
    KDIVE_WORKER_DATABASE_URL="${KDIVE_WORKER_DATABASE_URL:-postgresql://kdive-worker-member:kdive-worker-local@postgres:5432/kdive}" uv run python -m kdive.processes.lifecycle.compose.compose_worker_lifecycle up # pragma: allowlist secret — local dev only

# Stop the stack after recording worker termination, preserving named volumes for an upgrade.
compose-stop:
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ -z "${KDIVE_LIFECYCLE_WITNESS_DATABASE_URL:-}" ]]; then
      endpoint="$(KDIVE_POSTGRES_PORT="${KDIVE_POSTGRES_PORT:-5432}" bash scripts/live-stack/backend-endpoint.sh KDIVE_POSTGRES_PORT)"
      export KDIVE_LIFECYCLE_WITNESS_DATABASE_URL="postgresql://kdive-witness-member:kdive-witness-local@${endpoint}/kdive" # pragma: allowlist secret — local dev only
    fi
    uv run python -m kdive.processes.lifecycle.compose.compose_worker_lifecycle down

compose-recreate-worker:
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ -z "${KDIVE_LIFECYCLE_WITNESS_DATABASE_URL:-}" ]]; then
      endpoint="$(KDIVE_POSTGRES_PORT="${KDIVE_POSTGRES_PORT:-5432}" bash scripts/live-stack/backend-endpoint.sh KDIVE_POSTGRES_PORT)"
      export KDIVE_LIFECYCLE_WITNESS_DATABASE_URL="postgresql://kdive-witness-member:kdive-witness-local@${endpoint}/kdive" # pragma: allowlist secret — local dev only
    fi
    KDIVE_WORKER_DATABASE_URL="${KDIVE_WORKER_DATABASE_URL:-postgresql://kdive-worker-member:kdive-worker-local@postgres:5432/kdive}" uv run python -m kdive.processes.lifecycle.compose.compose_worker_lifecycle recreate # pragma: allowlist secret — local dev only

# Stop the operator backing services and remove their volumes.
compose-down:
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ -z "${KDIVE_LIFECYCLE_WITNESS_DATABASE_URL:-}" ]]; then
      endpoint="$(KDIVE_POSTGRES_PORT="${KDIVE_POSTGRES_PORT:-5432}" bash scripts/live-stack/backend-endpoint.sh KDIVE_POSTGRES_PORT)"
      export KDIVE_LIFECYCLE_WITNESS_DATABASE_URL="postgresql://kdive-witness-member:kdive-witness-local@${endpoint}/kdive" # pragma: allowlist secret — local dev only
    fi
    uv run python -m kdive.processes.lifecycle.compose.compose_worker_lifecycle down --volumes

# Run the isolated executable Compose/Docker lifecycle proof. The explicit environment makes
# unavailable Docker a failure and guarantees that the sole carrier cannot report a skip as proof.
test-compose-lifecycle:
    command -v bwrap >/dev/null || { echo "bubblewrap is required: install bwrap" >&2; exit 2; }
    KDIVE_RUN_COMPOSE_LIFECYCLE_PROOF=1 KDIVE_REQUIRE_DOCKER=1 uv run python -m pytest tests/compose/test_compose_worker_lifecycle_live.py -m live_stack --strict-markers -q

# Run the isolated executable proof that a plain `docker compose down` preserves the named data
# volumes and `down --volumes` still drops them (ADR-0552). Same fail-loud contract as above:
# the explicit environment makes unavailable Docker a failure rather than a reported skip.
test-compose-volumes:
    KDIVE_RUN_COMPOSE_VOLUME_PROOF=1 KDIVE_REQUIRE_DOCKER=1 uv run python -m pytest tests/compose/test_compose_volume_persistence_live.py -m live_stack --strict-markers -q

# Lint and format-check the shell scripts across the repo's listed directories.
lint-shell:
    ./scripts/shfmt.sh -f scripts deploy/compose deploy/remote-libvirt-guest-helpers deploy/ansible/roles deploy/ansible/tests examples deploy/systemd .github/scripts tests/container | xargs shellcheck
    ./scripts/shfmt.sh -i 2 -d scripts deploy/compose deploy/remote-libvirt-guest-helpers deploy/ansible/roles deploy/ansible/tests examples deploy/systemd .github/scripts tests/container

# Lint and syntax-check the Ansible automation (deploy/ansible).
lint-ansible:
    uv run --with 'ansible-lint==26.4.0' --with 'ansible-core==2.22.1' \
        yamllint -c deploy/ansible/.yamllint deploy/ansible
    ANSIBLE_CONFIG=deploy/ansible/ansible.cfg \
        uv run --with 'ansible-lint==26.4.0' --with 'ansible-core==2.22.1' \
        ansible-lint -c deploy/ansible/.ansible-lint deploy/ansible
    cd deploy/ansible && for p in site.yml playbooks/pki.yml playbooks/image.yml playbooks/local-libvirt-host.yml playbooks/installed-local-authority.yml playbooks/renew-local-authority-tls.yml; do \
        uv run --with 'ansible-core==2.22.1' \
        ansible-playbook "$p" --syntax-check -i inventory/hosts.yml; done

# Run the Ansible role regression harnesses (libvirt_stack families #2392; gdbstub_acl ufw
# prune #616; image admission + staged-volume confirmation #1629; remote module appliance #2128).
test-ansible:
    TIMEFORMAT='run-libvirt-stack-families.sh: %3R seconds'; time uv run --with 'ansible-core==2.22.1' ./deploy/ansible/tests/run-libvirt-stack-families.sh
    TIMEFORMAT='run-gdbstub-acl-prune.sh: %3R seconds'; time uv run --with 'ansible-core==2.22.1' ./deploy/ansible/tests/run-gdbstub-acl-prune.sh
    TIMEFORMAT='run-github-runner-preflight.sh: %3R seconds'; time uv run --with 'ansible-core==2.22.1' ./deploy/ansible/tests/run-github-runner-preflight.sh
    TIMEFORMAT='run-guest-base-image-admission.sh: %3R seconds'; time uv run --with 'ansible-core==2.22.1' ./deploy/ansible/tests/run-guest-base-image-admission.sh
    TIMEFORMAT='run-guest-image-console.py: %3R seconds'; time uv run --with 'ansible-core==2.22.1' python3 deploy/ansible/tests/run-guest-image-console.py
    TIMEFORMAT='run-remote-libvirt-facts-render.sh: %3R seconds'; time uv run --with 'ansible-core==2.22.1' ./deploy/ansible/tests/run-remote-libvirt-facts-render.sh
    TIMEFORMAT='run-remote-module-appliance.sh: %3R seconds'; time uv run --with 'ansible-core==2.22.1' ./deploy/ansible/tests/run-remote-module-appliance.sh
    TIMEFORMAT='run-external-boot-recovery-root.sh: %3R seconds'; time uv run --with 'ansible-core==2.22.1' ./deploy/ansible/tests/run-external-boot-recovery-root.sh
    TIMEFORMAT='run-local-worker-host.py: %3R seconds'; time uv run --with 'ansible-core==2.22.1' python3 deploy/ansible/tests/run-local-worker-host.py
    TIMEFORMAT='run-local-libvirt-host.py: %3R seconds'; time uv run --with 'ansible-core==2.22.1' python3 deploy/ansible/tests/run-local-libvirt-host.py
    TIMEFORMAT='run-remote-egress-preflight.py: %3R seconds'; time uv run --with 'ansible-core==2.22.1' python3 deploy/ansible/tests/run-remote-egress-preflight.py
    TIMEFORMAT='run-authority-tls-expiry.py: %3R seconds'; time uv run --with 'ansible-core==2.22.1' python3 deploy/ansible/tests/run-authority-tls-expiry.py
    TIMEFORMAT='run-authority-tls-renewal.py: %3R seconds'; time uv run --with 'ansible-core==2.22.1' python3 deploy/ansible/tests/run-authority-tls-renewal.py

# Seconds actionlint may run before lint-workflows fails it. A stall (0 CPU, blocked writing to a
# shellcheck pipe, #3583) otherwise hangs the pre-push gate with no output. No retry: a retry would
# hide the stall.
actionlint_timeout := "300"

# Lint and security-scan the GitHub Actions workflows.
# actionlint-py bundles a prebuilt actionlint and upstream ships no ppc64le binary, so its
# install fails there. On ppc64le use a PATH actionlint (build from Go source:
# `go install github.com/rhysd/actionlint/cmd/actionlint@v1.7.12`); elsewhere keep the
# pinned wrapper for a reproducible version.
lint-workflows:
    uv run --with 'zizmor==1.25.2' zizmor .github/workflows
    rc=0; \
    if [ "$(uname -m)" = "ppc64le" ]; then timeout {{actionlint_timeout}} actionlint || rc=$?; \
    else timeout {{actionlint_timeout}} uv run --with 'actionlint-py==1.7.12.24' actionlint || rc=$?; fi; \
    if [ "$rc" -eq 124 ]; then echo "lint-workflows: actionlint stalled past {{actionlint_timeout}}s; rerun it by hand and capture pstree -p and a SIGQUIT goroutine dump while it is stalled, see #3583" >&2; fi; \
    exit "$rc"

# Resolve relative markdown links in tracked *.md against the filesystem.
docs-links:
    ./scripts/check-doc-links.sh

# Fail when a concrete docs/<path> reference in code/recipes/markdown is missing.
docs-paths:
    ./scripts/check-doc-paths.sh

# Scan a pull-request or issue body file for credentials and pasted process environments,
# before `gh pr create --body-file` publishes it. The pr-body-scan workflow runs this same
# script against the live body, so local and CI share one definition. Needs gitleaks.
[positional-arguments]
check-pr-body +FILES:
    ./scripts/check-pr-body.sh "$@"

# Fail when a served doc (DOC_RESOURCES) cites another served doc by a relative link instead
# of its resource:// URI — a relative link is filesystem-valid but unfetchable over MCP.
served-doc-links:
    ./scripts/check-served-doc-links.sh

# Guard the ADR status lifecycle: valid status, no shipped-but-Proposed drift
# (docs/adr/README.md ratification rule); record shape/anti-erasure is the `records`
# workflow (ADR-0504). Stdlib-only (plain python3, no uv sync).
adr-status-check:
    python3 scripts/guards/check_adr_status.py

# Run the same decision-record shape/anti-erasure gate the `records` workflow runs in CI
# (ADR-0504), so an ADR number collision or malformed record is caught before pushing rather
# than only in CI. CI passes the PR's base commit; locally the default origin/main is the
# closest stand-in, same convention as `schema-guard`. Offline by design: it never fetches, and
# an unresolvable base fails here because check-records.sh treats an empty BASE_SHA outside CI as
# "validate shape only" and would pass, hiding an E-REWRITE.
# Provider contract changes must move the fault-inject reference fake or carry a
# `Fake-impact: none -- <reason>` trailer (AGENTS.md, "Backend contracts and the reference fake").
fake-guard base_ref="origin/main" *args:
    uv run python scripts/check_fake_moves_with_contract.py {{base_ref}} {{args}}

records base_ref="origin/main":
    base="$(git merge-base {{base_ref}} HEAD)" || { \
        echo "records: no merge-base between '{{base_ref}}' and HEAD — run 'git fetch origin main' or pass a reachable ref" >&2; exit 1; }; \
    BASE_SHA="$base" RECORD_PROFILES="adr debt" ./.github/scripts/check-records.sh

# Audit runtime dependencies for known vulnerabilities. The script retries only a run that
# produced no verdict (unreachable PyPI), never a run that found something — pip-audit exits 1
# for both, so retrying on exit status alone would re-run genuine advisories (ADR-0553, #1913).
audit:
    ./scripts/audit-deps.sh runtime

# Pull the images the db/store testcontainer fixtures start, ahead of the suite, with a bounded
# retry. CI runs this as its own step so an unreachable registry is one red step naming one
# image instead of thousands of downstream fixture errors (ADR-0553, #1913). Not part of `ci:`:
# a developer's daemon already holds these layers, and `just test` still pulls lazily without it.
pull-test-images:
    ./scripts/pull-test-images.sh

# Install Debian/Ubuntu system packages under a hard per-call timeout and a bounded retry
# (3 attempts, 5s/15s). CI's `Install libvirt build headers` step wedged for 13 and 33 minutes
# on two runs in one afternoon against a ~15s normal (#1978); the failure is a stall rather than
# a non-zero exit, so the timeout is the half that makes it fail and the retry is the half that
# keeps a slow-but-working mirror from going red (ADR-0566). Raise KDIVE_APT_TIMEOUT_S for a
# large package set, as live.yml does. Not part of `ci:` — this installs system packages, and
# the workflows invoke the script directly because they run before `just` is set up. The recipe
# is where the command text lives (AGENTS.md).
apt-install +PACKAGES:
    ./scripts/apt-install.sh {{PACKAGES}}

# Set the project version in pyproject.toml AND uv.lock together. `--no-sync` re-locks
# (updates uv.lock) WITHOUT rebuilding the virtual environment — so a version bump does not
# require libvirt-dev to compile libvirt-python; the editable install refreshes on the next
# `uv run`. Used at a Milestone start and for the post-release "begin <next>-dev" bump.
# Commit the result on a branch — never directly on main.
set-version VERSION:
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ ! "{{VERSION}}" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; then
      echo "VERSION must be MAJOR.MINOR.PATCH, got '{{VERSION}}'" >&2
      exit 1
    fi
    uv version --no-sync "{{VERSION}}"
    # Keep the Helm chart's appVersion locked to the pyproject version (spec A3 /
    # chart-version-check). Done here so a version bump never trips the CI guard.
    sed -i.bak -E 's/^appVersion:.*/appVersion: "{{VERSION}}"/' deploy/helm/kdive/Chart.yaml
    rm -f deploy/helm/kdive/Chart.yaml.bak
    echo "Set version to {{VERSION}} (pyproject.toml + uv.lock). Commit on a branch."

# Fail if uv.lock is out of date relative to pyproject.toml (a forgotten re-lock).
lock-check:
    uv lock --check

# Cut a release: verify state, then push the annotated tag only (never a commit to main).
# The version must already equal VERSION (it was bumped at Milestone start / post-release).
release VERSION:
    #!/usr/bin/env bash
    set -euo pipefail
    [[ "$(git branch --show-current)" == "main" ]] || { echo "not on main" >&2; exit 1; }
    [[ -z "$(git status --porcelain)" ]] || { echo "working tree not clean" >&2; exit 1; }
    git fetch --quiet origin main
    [[ "$(git rev-parse HEAD)" == "$(git rev-parse origin/main)" ]] || { echo "HEAD is not at origin/main (behind, ahead, or diverged) — sync first" >&2; exit 1; }
    # scripts/pyproject-version.sh reads a colour-free version regardless of the caller's
    # environment (#1883, #1886) — see its header for why.
    current="$({{justfile_directory()}}/scripts/pyproject-version.sh)"
    [[ "$current" == "{{VERSION}}" ]] || { echo "pyproject version $current != {{VERSION}}" >&2; exit 1; }
    git tag -a "v{{VERSION}}" -m "Release v{{VERSION}}"
    git push origin "v{{VERSION}}"
    echo "Pushed tag v{{VERSION}}. NEXT: open a 'chore(release): begin <next>-dev' PR"
    echo "(just set-version <next>, then git fetch --tags && just changelog) — see docs/development/releasing.md."

# Regenerate the agent-facing tool reference from the live registry (mutating).
docs:
    PYTHONPATH="{{WORKTREE_PYTHONPATH}}" uv run python -m scripts.generate.gen_tool_reference

# Verify the committed tool reference matches a fresh generation (CI gate).
docs-check:
    #!/usr/bin/env bash
    set -euo pipefail
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    PYTHONPATH="{{WORKTREE_PYTHONPATH}}" uv run python -c "from scripts.generate.gen_tool_reference import write_reference; from pathlib import Path; write_reference(Path('$tmp'))"
    # config.md is generated separately (just config-docs-check); exclude it from the
    # tool-reference directory diff so the two generators can share docs/guide/reference/.
    if ! diff -ru --exclude=config.md docs/guide/reference "$tmp"; then
        echo "tool reference is stale — run 'just docs' and commit" >&2
        exit 1
    fi

# Regenerate the committed config reference from the registry (mutating).
config-docs:
    PYTHONPATH="{{WORKTREE_PYTHONPATH}}" uv run python scripts/generate/gen_config_reference.py

# Verify the committed config reference matches a fresh generation (CI gate).
config-docs-check:
    #!/usr/bin/env bash
    set -euo pipefail
    tmp="$(mktemp)"
    trap 'rm -f "$tmp"' EXIT
    PYTHONPATH="{{WORKTREE_PYTHONPATH}}" uv run python -c "from pathlib import Path; from scripts.generate.gen_config_reference import write_reference; write_reference(Path('$tmp'))"
    if ! diff -u docs/guide/reference/config.md "$tmp"; then
        echo "config reference is stale — run 'just config-docs' and commit" >&2
        exit 1
    fi

# Regenerate the packaged MCP doc-resource snapshots from canonical docs/ (ADR-0151).
resources-docs:
    PYTHONPATH="{{WORKTREE_PYTHONPATH}}" uv run python scripts/generate/gen_doc_resources.py

# Verify the committed doc-resource snapshots match canonical docs/ (CI gate, ADR-0151).
resources-docs-check:
    PYTHONPATH="{{WORKTREE_PYTHONPATH}}" uv run python scripts/generate/gen_doc_resources.py --check

# Regenerate code-derived doc constants (tool count, upload ceiling) from source (ADR-0410).
doc-constants:
    PYTHONPATH="{{WORKTREE_PYTHONPATH}}" uv run python -m scripts.generate.gen_doc_constants

# Verify code-derived doc constants match their source of truth (CI gate, ADR-0410).
doc-constants-check:
    PYTHONPATH="{{WORKTREE_PYTHONPATH}}" uv run python -m scripts.generate.gen_doc_constants --check

# Regenerate the role->tool visibility matrix in docs/guide/safety-and-rbac.md (#347).
rbac-matrix:
    PYTHONPATH="{{WORKTREE_PYTHONPATH}}" uv run python scripts/generate/gen_rbac_tool_matrix.py

# Verify the committed role->tool visibility matrix is current (also gated by `just test`).
rbac-matrix-check:
    PYTHONPATH="{{WORKTREE_PYTHONPATH}}" uv run python scripts/generate/gen_rbac_tool_matrix.py --check

# Regenerate the committed kdivectl verb descriptors from the live tool schemas (mutating, #1447).
cli-verbs:
    PYTHONPATH="{{WORKTREE_PYTHONPATH}}" uv run python -m scripts.generate.gen_cli_verbs

# Verify the committed kdivectl verb descriptors match a fresh generation (CI gate, #1447).
cli-verbs-check:
    PYTHONPATH="{{WORKTREE_PYTHONPATH}}" uv run python -m scripts.generate.gen_cli_verbs --check

# Structural guard: no KDIVE_* env read outside kdive.config (ADR-0087). Stdlib-only.
config-guard:
    uv run python scripts/guards/config_env_guard.py

# Coverage guard: every KDIVE_* token is documented (registry or external_env.py). Stdlib-only.
env-docs-check:
    PYTHONPATH="{{WORKTREE_PYTHONPATH}}" uv run python scripts/guards/check_env_documented.py

# Fail when the pinned mcp library no longer advertises the protocol range src/kdive/mcp
# declares (ADR-0537). Offline by design — the upstream half runs on a weekly cron
# (mcp-spec-drift.yml), so no PR depends on github.com being reachable.
mcp-spec-check:
    PYTHONPATH="{{WORKTREE_PYTHONPATH}}" uv run python scripts/guards/check_mcp_spec_version.py

# Immutability guard: no modify/delete/rename of an existing src/kdive/db/schema/*.sql
# (only new migrations may be added). Applied migrations are byte-immutable (ADR-0015);
# a cosmetic edit breaks upgrades of any DB migrated by an earlier build (#1218). Diffs
# against the base ref, so a committed edit fails on a clean checkout too — diffing against
# HEAD passed every PR CI ever ran (#1723). CI passes the PR's base commit; locally the
# default origin/main is the closest stand-in. Offline by design (ADR-0505): it reads a local
# ref, so `git fetch origin main` first. Stdlib-only (git only).
schema-guard base_ref="origin/main":
    python3 scripts/guards/schema_immutable_guard.py {{base_ref}}

# Ordering guard: a migration this branch adds must be numbered strictly above the highest
# version already on origin/main. Pre-assigned numbers stop filename collisions but not
# out-of-order merges (#1553 landed 0085 after 0086), which apply cleanly on a fresh DB and
# out of order on an existing one (#1720). Offline by design (ADR-0505): it reads the local
# origin/main, so `git fetch origin main` first. Stdlib-only (git only).
migration-order-check:
    python3 scripts/guards/migration_ordering_guard.py

# Drift guard: the docker-compose image set matches the ADR-0356 arch-support matrix, and each
# handling token meets its ppc64le obligation (ADR-0356). Parses compose via yaml.safe_load.
container-arch-check:
    uv run python scripts/guards/check_container_arch_matrix.py

# Assert the Helm chart's appVersion tracks the pyproject version (spec A3). A drift
# would let a cut release point the chart's default image tag at a tag that was never
# published. Run in CI and `just ci`.
# Scope is deliberately appVersion ONLY. Chart.yaml `version` is the chart-package version
# on its own SemVer track and is NOT constrained here (ADR-0365) — coupling the two would
# turn every legitimate chart-only bump into a CI failure.
chart-version-check:
    #!/usr/bin/env bash
    set -euo pipefail
    # scripts/pyproject-version.sh reads a colour-free version regardless of the caller's
    # environment (#1883, #1886) — see its header for why.
    pyproject="$({{justfile_directory()}}/scripts/pyproject-version.sh)"
    chart="$(grep -E '^appVersion:' deploy/helm/kdive/Chart.yaml | sed -E 's/^appVersion:[[:space:]]*"?([^"]+)"?[[:space:]]*$/\1/')"
    if [[ "$chart" != "$pyproject" ]]; then
        echo "::error::Chart.yaml appVersion ($chart) != pyproject version ($pyproject)." >&2
        echo "Run 'just set-version $pyproject' or align Chart.yaml appVersion." >&2
        exit 1
    fi
    echo "appVersion == pyproject == $pyproject"

# Run the full local gate, including checks beyond the separate PR CI recipe list.
ci: lint type coverage-check lock-check lint-shell lint-ansible test-ansible lint-workflows docs-links docs-paths served-doc-links adr-status-check records fake-guard docs-check config-docs-check config-guard env-docs-check mcp-spec-check schema-guard migration-order-check container-arch-check resources-docs-check doc-constants-check chart-version-check cli-verbs-check test
