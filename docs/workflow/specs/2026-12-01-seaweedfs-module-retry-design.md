# Retry interrupted SeaweedFS module downloads

## Contract

[#3665](https://github.com/randomparity/kdive/issues/3665) records an HTTP/2
stream error while fetching a module ZIP during `go build`. The archive had
already passed its checksum. The unchanged CI job passed on its second run.

Resolve the `weed` dependency graph with `go list -deps` in the pinned Go
builder, using the same target OS, architecture and CGO setting as compilation.
This downloads the modules needed for that target. `go mod download` would
also fetch explicit requirements outside that graph. Use the module cache
within the build to retain completed downloads between attempts.

Allow three resolution attempts with delays of two and four seconds. Retry
when Go reports only transient HTTPS stream errors, ignoring its download
progress messages. Preserve diagnostic output and the resolution exit code.
The archive download and checksum precede resolution. Build `weed` once,
with build-time networking disabled, after resolution succeeds.

The existing Compose proof and the publication workflow consume this
Dockerfile. [ADR-0647](../../adr/0647-supported-s3-backend-and-compose-data-transition.md)
still governs the pinned source image. Cache redesign, image selection changes,
dependency upgrades, storage migration and S3 behavior are outside scope.

## Failure model

The Go builder runs with BusyBox tools on its native architecture and resolves
modules for the declared target. The reported peer reset and other known
transient stream resets can recover within the attempt budget. A persistent
reset, mixed or unrecognized error, source or module checksum failure, package
load failure, or compiler error fails the build. The existing CI job and
Compose proof retain their wall-clock limits. The same module and source
verification applies to every attempt.

## Threat model

Network peers can interrupt a transfer or return invalid data. The pinned
archive SHA-256 and Go's module checksum checks validate the inputs. Go
diagnostics feed only the bounded retry decision and build log. Compilation
uses the resolved inputs with no outbound network access.

## Verification

Inject the reported error during module resolution and verify recovery,
exhaustion, and a checksum error accompanying a retryable error. Run the
existing Compose persistence proof against a locally built amd64 source image.
