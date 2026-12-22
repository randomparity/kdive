# 0901 — Temporary verified Go bootstrap

## Status

Accepted (2026-12-22)

Operator Q-3957-BOOTSTRAP for issue #3957.

## Context

Debian 12's Go 1.19 cannot upgrade itself with `GOTOOLCHAIN=auto` to build the pinned
formatter. ADR0732 requires checkout-local shfmt v3.13.1 and preserves host formatter policy.
The operator approved a temporary verified bootstrap while excluding permanent Go replacement.

## Decision

Reuse compatible Go and already matching binaries first. If a native Go build needs a compiler
that can select the module's toolchain, temporarily use official Go1.27.5 on the installer's
existing Linux x86_64, aarch64 and ppc64le arms. Commit the official archive checksums, check
before extraction, and share this compiler only across required developer Go builds in that
setup invocation. Delete its temporary directory when that group exits normally or with an
error. Fail with a compatible-Go or download-access remedy when bootstrap cannot complete.

Keep system Go, profiles, tool destinations and pins, hook policy and declared platform policy.
Go1.21+ automatic toolchain selection is a reuse capability, not a new project toolchain floor.

## Consequences

Fresh Debian setup can build the existing pinned tools without replacing distro Go. Setup may
need an additional official archive download when the existing bootstrap cannot upgrade.
SIGKILL can leave temporary files; ordinary failure and success clean them. Existing Go module
network/cache behavior remains; this decision does not qualify a new host platform.

## Considered & rejected

- Replace system Go permanently. judgment: exceeds the operator-approved installation lifetime.
- Change the formatter pin. judgment: changes ADR0732 policy instead of repairing its bootstrap.
- Only report an old compiler. judgment: the operator selected automatic verified bootstrap.
- Always download Go. judgment: adds network work when matching tools or compatible Go suffice.
