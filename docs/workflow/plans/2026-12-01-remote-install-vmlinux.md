# Deliver DWARF vmlinux through the standard remote installer

Goal: boot an uploaded kernel with the matching guest-visible symbols and resolve its release.
The worker obtains versioned object metadata and signs the GET. Each baked install helper
delegates destination checks and publication to one guest implementation.
Expected implementation size: 230–410 changed lines (M) — worker, image helpers, cell updates and behavioral tests.

## Global constraints

Python 3.14. Use the existing Bash, curl, GNU tools and Python 3 in managed Linux images.
Keep the guest-agent program allowlist and the public MCP request unchanged.

## Worker capabilities

In `src/kdive/providers/remote_libvirt/lifecycle/install.py`, add the existing store
`head(key, *, version_id=None)` operation to the private store port. Use the head's
`size_bytes` and `version_id` for the optional helper argv. Give an old helper's
known unknown-option message a rebuild remedy. In
`src/kdive/providers/remote_libvirt/guest/artifact_channel.py`, accept a sequence of
capability URLs and register each in the existing scoped operation. Update the single
caller in `src/kdive/providers/remote_libvirt/retrieve/kdump_capture.py` and its
live counterpart in `tests/integration/test_in_target_seam_live.py`. Redact raised
guest-agent exception text and details before leaving the call's capability scope.
Exercise the version-pinned/legacy/no-ref paths, old images and both redactions in
`tests/providers/remote_libvirt/lifecycle/test_install.py` and the artifact-channel tests.
First run the new tests against the original code to confirm the expected failures.

## Guest file and image

Under `deploy/remote-libvirt-guest-helpers/`, extend the three `kdive-install-kernel`
variants. Pass the resolved release and both optional values to a fixed private staging
helper after the kernel bundle's release is known. Have image assembly install the
staging helper with the kernel helper, including custom helper lists. Document the
rebuild procedure in the helpers README. In `tests/deploy/`, execute the real
stager against disposable directories and exercise the three callers. Check exact
capacity boundary, refused capacity, fresh and replaced contents, network failure,
size mismatch, disk error, partial cleanup and image-role inclusion.

## Live assertions and gates

Remove #3124's preemptive blocked outcome in `tests/integration/live_stack/capture_cells.py`
and symptom waiver in `debug_cells.py`. Update their unit tests and the remote live
runbook. Run the focused provider, guest and cell tests, `just lint`, `just type`,
`just test-linux` and the full pre-push gate. On an isolated rebuilt standard remote
guest, verify upload, install, boot and the release returned by `introspect.script`.
On POWER use a private standard remote inventory with authority disabled, a reachable TLS
provider and object store, the Fedora disk image with a working bootloader and guest
agent, and matching native kernel, modules and DWARF. Through the normal MCP sequence,
request remote capacity, provision a ppc64le disk-image System, open a Run, upload and
complete its build, install, boot, attach drgn-live, call introspect.script and release.
Verify the file was absent on the base and matches the uploaded SHA-256 on the System.
Require the release from init_uts_ns to equal the fixture release. Record the tested revision,
architecture, image family and actual result. Keep completion pending without the proof.
