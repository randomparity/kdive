# Temporary Go bootstrap for developer setup

## Problem

Issue #3957 reports Debian 12 Go 1.19 rejecting shfmt v3.13.1's Go 1.25 module.
`GOTOOLCHAIN=auto` cannot upgrade an older Go lacking toolchain selection.
ADR0732's formatter location and pin remain authoritative.

## Scope

The frozen charter is [WORK:SCOPE](https://github.com/randomparity/kdive/issues/3957#issuecomment-7937905372).
Extend the existing developer installer owner, without changing its entry point.
The decision is [ADR0901](../../adr/0901-temporary-go-bootstrap.md).

## Success

- Reuse an exact checkout shfmt and metadata-confirmed matching sibling Go binaries
  without compiler downloads. Version and metadata probes force `GOTOOLCHAIN=local`.
- When a build is required, reuse an existing Go with automatic toolchain selection (Go 1.21+).
  Missing, unparseable or older Go uses a temporary official native Go1.27.5 archive,
  verified against its committed SHA256 before extraction or execution.
- One temporary compiler serves needed shfmt, actionlint, Helm and gitleaks builds during
  this setup invocation. Cleanup happens on successful completion and failed commands.
- Preserve system Go, caller environment, shell profiles, shared formatter and checkout-local
  shfmt v3.13.1. Do not change hook policy, tool pins or project platform declarations.
- Download, checksum, extraction and compiler failures return nonzero with an operation and
  remedy: provide reachable official downloads or compatible Go and rerun `just setup`.
- Exercise the implementation in fresh isolated Debian 12 with its distro Go, checking
  installed formatter version, sibling builds, retained system Go and temporary cleanup.

## Design

Keep compiler selection private to the existing installer library. A subshell around the Go
build group owns a lazily allocated temporary directory and EXIT cleanup. Compiler preparation
runs only immediately before a necessary install. Existing installed-tool probes remain first, with local-only toolchain selection.
If metadata cannot be read, prepare a compiler and recheck before rebuilding. Missing Go at
installer entry still follows the existing distro package policy and final Go postflight;
the temporary compiler is additional to that policy, not its replacement.
The shfmt helper becomes a normal function so compiler state survives through sibling builds;
its error returns to the scoped build group. Callers outside that group retain ordinary Go
when testing an already compatible toolchain; there is no persistent compiler configuration.

Map Linux x86_64/aarch64/ppc64le to official amd64/arm64/ppc64le archives; an unknown native
architecture fails before download with an explicit compatible-Go remedy. These are existing
installer architectures, not a new qualification claim. The pinned release was checked at
[official downloads](https://go.dev/dl/?mode=json) on 2026-12-22.

## Failure model

- Actors and deployments: developers running explicit Linux `just setup`, including fresh
  Debian 12; macOS contributors verify through the documented Linux container gate.
- Invariants and assets: existing tool installations and formatter policy; native compiler
  correctness; verified archive bytes; bounded temporary compiler lifetime.
- Accepted failure classes: offline networks or unavailable official archives stop setup
  with a remedy; interruption by SIGKILL may retain OS temporary files (no cleanup trap runs).
- Covered elsewhere: toolchain floors/permanent installation by maintainer/operator;
  formatter and hooks by developer-tools owner; downstream provisioning by fixture owner;
  broader host setup by host/provider owners.

## Boundary controls

Official download bytes cross into a temporary directory and then an executable toolchain.
HTTPS transport retains existing bounded curl flags; committed SHA256 gates extraction.
Only fixed official release names and the existing normalized host architecture select URLs.
A temporary GOROOT is scoped to the build group; the caller's environment is restored on exit.
Existing package and tool destinations remain governed by developer setup. This design does
not add a package source, daemon, CLI option, configuration key or persistent Go install.

## Validation

Focused subprocess tests fake external executables, not selection/control logic. Cover reuse,
missing/old/unparseable/current Go, architecture mappings, lazy sibling-only build, download /
checksum / extraction / build errors, and cleanup. Preserve existing formatter isolation tests.
An isolated fresh Debian 12 proof exercises the real archive, checksum, Go and module builds.
Use repository lint/type/shell/doc gates, Linux ordinary suite and mandatory pre-push CI.
