# postmortem toolset

Use `vmcore.fetch` to capture a core, then `postmortem.crash` to analyze it. Both take a
**Run ID** and require contributor access. The crash state belongs to the Run's bound
System; there is no requirement for a Run state named "crashed". Read each tool's schema
for parameters and returned fields.

In 0.6.0 `host_dump` and `fadump` are switched off for ppc64le guests and remote-libvirt hosts
(`capability_unsupported`).

## Capture the core

1. Check the bound System with `systems.get`: `vmcore.fetch` requires **CRASHED**. A console
   signature or a successful watch job does not establish that state. If state and evidence
   disagree, preserve the console and follow the returned recovery guidance; do not force
   another crash just to change state. See resource://kdive/docs/guide/toolsets/control.md.
2. Choose a core method from `data.supported_capture_methods` in the `systems.get` result
   from step 1, keeping only `kdump`, `fadump`, and `host_dump`. The list is narrowed to the
   System's architecture, and `vmcore.fetch` refuses a method outside it with
   `capability_unsupported` (for example `fadump` on x86_64). It shows compatibility only,
   not capture readiness. If none of the three remains (including `[]`), no core method is
   available for this System. If the field is absent, support is unknown (provider
   unregistered or profile unreadable): use the provider-wide set from `resources.describe`
   if it reports one, and treat `vmcore.fetch` admission as authoritative. Omitting
   `method` uses the System profile's choice only if it resolves to a supported core method;
   otherwise supply one explicitly. Console and gdbstub methods do not produce a vmcore.
   Kdump/fadump need prepared guest crash-capture support. Admission rejects known-negative
   kernel/rootfs evidence, but an unverified or absent signal can pass and does not prove
   capture readiness. External-boot admission also checks the owning Run and activation state.
3. Call `vmcore.fetch` and poll its job with `jobs.wait` until terminal. Require success
   before analysis. Repeating the same Run/method reuses its capture job; a new idempotency key
   does not force recapture. Only a failed or canceled job is started again. Follow its failure
   guidance first instead of repeatedly submitting it or changing methods to bypass the failure.

A capture publishes a core only if it can belong to the Run. `vmcore_older_than_crash` means that
the newest complete core on the guest was written before the forced crash, or that no such crash is
recorded: the dump of this crash was probably not saved. If a crash is recorded and the clocks
agree, provision a new System and reproduce the crash. KDIVE compares the time of the file in the
guest with the time of the request, so a guest clock that was changed can cause a wrong answer.
`vmcore_other_kernel` means that the crashed kernel, whose build ID the message gives, is not the
build of this Run: call `vmcore.fetch` for the Run on the same System whose kernel crashed. KDIVE
cannot check this for a Run without a recorded build ID, and it checks neither the age nor the
kernel of a remote-libvirt kdump core. A `host_dump` of a guest that has restarted since the crash
holds the memory of the new start, not of the crash, and KDIVE does not check this. A refusal does
not change the guest disk.

A local-libvirt kdump capture reads the guest disk only when the guest is off. Each attempt waits
up to 120 seconds for the guest to turn itself off after its dump. If it is still on,
`kdump_guest_still_running`, KDIVE leaves it on; the job tries three times, and you can call
`vmcore.fetch` again later. A guest that never turns itself off gives no core. This happens if the
dump hangs, or if its `final_action` is not `poweroff`.

KDIVE gives no new way into a `crashed` System: `systems.ssh_info`, `systems.authorize_ssh_key`,
`control.power` and SysRq need a `ready` one. A finished core can be read only once the guest is
off, and turning the guest off during a dump loses the core. Two ways remain:

- If you authorized an SSH key before the crash and noted the port from `systems.ssh_info`, run
  `ssh -i <key> -p <port> root@127.0.0.1 poweroff` on the worker host. A successful login shows that
  the guest has restarted, so its dump has ended. This way was not tested. This does not hold for
  fadump, whose dump runs in the booted system: use the operator way.
- Otherwise, or if the login fails, ask the host operator. Before turning the guest off, the operator reads the console log
  of that System on the worker host, `<System ID>.log` in the KDIVE console directory
  (`/var/lib/kdive/console` by default), to see that the dump has ended or hangs. The operator also
  checks that the domain `kdive-<System ID>` is the System's
  ([how to compare](../../operating/runbooks/held-host-slot.md#a-domain-that-is-not-proved-to-be-the-systems)).
  Then the operator runs `virsh --connect <URI> shutdown kdive-<System ID>`, where `<URI>` is the
  libvirt URI of the worker (`KDIVE_LIBVIRT_URI`).

Then call `vmcore.fetch` again.

Local kdump capture returns no core from Debian and Ubuntu images in this release. Their
kdump-tools saves the dump as `dump.<time>`, a name that KDIVE does not read, and restarts the
guest. The dump stays on the guest disk.

A fresh capture publishes a **redacted artifact ID** in the completed job's `refs.result`;
`runs.get` also exposes it as `refs.vmcore` for non-failed Runs. For a failed Run, use the
completed capture job's reference. These are artifact IDs, not the Run ID passed to analysis
tools. Read this redacted log evidence with `artifacts.get`: local-libvirt extracts dmesg
text, not a sanitized binary core. A replay can lack the reference if the redacted sibling
was removed while the raw core remains; a missing redacted reference alone does not establish
that the raw capture is absent. Analysis tools can resolve the raw core directly by Run ID.

For external analysis, `artifacts.fetch_raw(run_id, asset="vmcore")` returns a presigned URL
to the sensitive raw core and requires contributor access. It does not return inline bytes.
The analysis tools resolve the raw core from the Run themselves. See
resource://kdive/docs/guide/toolsets/artifacts.md for artifact reads and downloads.

## Analyze the core

`postmortem.crash` needs the Run's captured core, a recorded build ID, and recorded matching
`vmlinux` debug information. The provider checks the core's build ID against the Run's build
before invoking crash(8). Analysis executes in the MCP server process, whose environment
needs the crash utility and provider analysis dependencies. Installing tools only in the
guest or worker does not supply these server dependencies.

Omit `commands` to run the standard `log`, `bt` batch. This tool returns its report directly;
it does not return a job to poll. Inspect `data.transcript` and `data.truncated`. The redacted
transcript can contain per-command errors even when the tool succeeds. Use a smaller,
targeted command batch if output is truncated. Custom commands must pass the allowlist and
shell/control-character checks described by the tool schema.

If required inputs are missing, inspect `data.reason`: `no_vmcore`, `no_debuginfo`, or
`no_build` identifies the gap. For a Run declared as an early-boot `console_crash` with no
core, `postmortem.crash` returns `expected_console_crash` and directs you to console evidence
through `runs.get`. It does not promise that every panic produces a dump.

For drgn analysis of the same captured core, use `introspect.from_vmcore` with the **Run ID**;
that path requires viewer access. See resource://kdive/docs/guide/toolsets/introspect.md.
