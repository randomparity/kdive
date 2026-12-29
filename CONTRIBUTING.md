# Contributing to KDIVE

Thanks for your interest in KDIVE. This guide covers the development loop, the
branch and commit conventions, and the pull-request gate. By participating you
agree to abide by the [Code of Conduct](CODE_OF_CONDUCT.md).

## Development setup

KDIVE is Python 3.14, managed with [`uv`](https://docs.astral.sh/uv/). The
`justfile` is the single source of truth for build, lint, type, and test
commands — run the same recipes locally that CI runs.

Development targets Linux. Bootstrap with Git, Bash >= 4.4, [uv](https://docs.astral.sh/uv/),
and `just`, with uv's tool directory on `PATH`. On POWER, installing the bootstrap runners
may itself need Rust; see the [cross-platform guide](docs/development/cross-platform.md).

```bash
uv tool install rust-just
just setup
```

`just setup` installs the native libraries, developer CLIs, Docker/Compose, locked Python
environment, Ansible collections, and commit/push hooks, then runs the commit hooks.
System packages require root or sudo; user tools go into `uv tool dir --bin`. Setup fails
if an installation fails or Docker is inaccessible to the current session. It names the
remaining action (for example, a new login after granting Docker access); rerun setup after
that action. Full setup needs Linux, including when developing from a macOS workstation.

`just check-deps` retains the lighter dependency report for repository users. Live VM host
provisioning and guest images remain separate operator setup. See
[installation](docs/operating/install.md#from-source) for details.

## Skipping reformat commits in `git blame`

The repo root keeps a [`.git-blame-ignore-revs`](.git-blame-ignore-revs) file
naming mechanical formatter-output commits — currently the ruff 0.16 formatter
adoption ([ADR-0569](docs/adr/0569-adopt-the-ruff-016-formatter-output-in-one-dedicated-reformat.md)).
Point `git blame` at it once per clone so those mechanical diffs don't bury the
real author of each line:

```bash
git config blame.ignoreRevsFile .git-blame-ignore-revs
```

This is a local setting and is deliberately not committed; GitHub's blame view
applies `.git-blame-ignore-revs` automatically.

## The development loop

| task        | runs                                                       |
|-------------|------------------------------------------------------------|
| `just lint` | `ruff check` + `ruff format --check`                       |
| `just format` | `ruff check --fix` + `ruff format` (mutating)            |
| `just type` | `ty check` over the whole tree (src + tests)               |
| `just test` | the suite, excluding the gated `live_vm`/`live_stack` tests |
| `just ci`   | the full PR gate                                           |

Run a single test:

```bash
uv run python -m pytest tests/mcp/lifecycle/test_allocations_tools.py::test_request_under_cap_grants -q
```

This allocation test needs Docker for disposable Postgres; it skips when Docker is unavailable.
Use `just test-changed` while iterating, `just test-lf` to rerun failures, and
`just test-verbose <test-path>` when a failure needs full context. See the
[live-testing runbook](docs/operating/runbooks/live-testing.md) for the infrastructure tiers.

Run `just ci` before you push — it runs the same recipes CI runs, so a green
local `just ci` is the baseline for a reviewable PR.

## Branch workflow

- **Never commit to `main`.** `main` is protected and changes land only through
  pull requests.
- Cut a feature branch, do the work there, and open a PR against `main`.
- Keep the branch focused on one logical change.

## Commit messages

Use [Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/):

- A type prefix (`feat`, `fix`, `docs`, `refactor`, `test`, `chore`, …).
- An imperative subject line of 72 characters or fewer (`add`, not `added`).
- One logical change per commit.

## No squash for code PRs

Code PRs are merged with rebase or merge commits — never squash. The small,
logically scoped commits exist so `git bisect` can later pin a regression to a
minimal change; squashing collapses that history into one large changeset.
Squashing is acceptable only for collapsing review iterations on non-code
artifacts (a doc or ADR that went through several review passes).

## Pull-request gate

PR CI runs the configured `just` recipes against GitHub's pull-request merge result;
local `just ci` checks your checkout. Before merging, require both green checks and a
conflict-free PR against `main`.

The required `lint · type · test` check aggregates four independent jobs: lint/type/guards,
pytest (three shards), Ansible lint and role tests, and the Compose volume-persistence proof. All four must
succeed; a failed, canceled, or skipped job cannot produce a passing aggregate. Open the
underlying job for its failure details. The pytest job retains JUnit timings and failures as
the `pytest-junit-<shard>-<run attempt>` artifact for 14 days and lists its 50 slowest test phases in
the log. Ansible logs each harness's elapsed time; the Compose proof logs startup and shutdown
times. `just test-shard mcp-db` runs `tests/mcp` and `tests/db`; `just test-shard stack-scripts`
runs `tests/integration/live_stack` and `tests/scripts`; `just test-shard other` runs the
remainder, automatically including new test paths. All use the same marker exclusion and xdist
settings as `just test`. CI runs every shard even when one fails, and all must pass. The weekly
[Test ordering](.github/workflows/test-ordering.yml) run uses the same shards.
Local `just test` and `just ci` retain the complete ordinary suite.

If a published feature branch conflicts, merge current `main` into it, resolve the conflicts,
run the relevant checks and `just ci` before pushing, then wait for fresh PR checks. Rebase
only unpublished commits; do not rewrite pushed history.

## Architecture decisions and releases

- Architecture decisions are recorded as ADRs under `docs/adr/`. An ADR opens as
  **Proposed** and becomes **Accepted** when the PR implementing its decision
  merges — flip its `Status` in that same PR (there is no index to update: the directory
  listing is the index, ADR-0504). Don't change an
  accepted decision in place — write a new ADR that supersedes it. See
  [`docs/adr/README.md`](docs/adr/README.md) for the full lifecycle (including the
  partial-supersession amendment convention).
- Read [`docs/design/top-level-design.md`](docs/design/top-level-design.md) for
  the authoritative architecture, summarized in [ARCHITECTURE.md](ARCHITECTURE.md).
- The release process is documented in
  [`docs/development/releasing.md`](docs/development/releasing.md).

## Documentation changes

Use the [documentation index](docs/README.md) to find the guide that owns a topic. Update that
guide when behavior changes, and link to it from other pages instead of copying its procedure.
Keep exact tool parameters in the generated reference and architecture rationale in ADRs.
During a cleanup, start each document with a proposed removal. Retain it only when it has a
named audience, a distinct purpose, and claims verified against current source or recorded
historical evidence. Merge useful content into the owning guide when that removes overlap;
then remove the duplicate and repair its incoming references. A document's age or lack of
incoming links alone does not establish that its content is obsolete.

Completed task plans are working material; transfer still-useful knowledge to the owning guide
before removing them. Preserve decision records and unique verification evidence. Historical
records earn their place by explaining a decision or preserving evidence, and must be clearly
separated from instructions for the current release.

Edit generated documentation at its source: tool wrapper docstrings and parameter descriptions,
the configuration registry, or the canonical Markdown named in
[`DOC_RESOURCES`](src/kdive/mcp/resources/registrar.py). Run the corresponding `just docs`,
`just config-docs`, or `just resources-docs` recipe, then its `-check` counterpart.
For prose changes run `just docs-links` and `just docs-paths`;
served documents also need `just served-doc-links` and `just resources-docs-check`.
Ruff formats Python inside Markdown fences outside `docs/adr`, but the pre-commit formatter
selects Python files. Check Markdown explicitly with
`uv run ruff format --check <changed-markdown-paths>` and run `just lint` after editing fences.
Documented installation and recovery commands need verification on their supported host;
record the environment and any untested path rather than treating a link check as a live proof.
