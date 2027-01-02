# runs toolset

A Run records a kernel build and its install/boot steps within an Investigation. It can
start without a System, so you can build and upload before consuming a provisioned target.
Read each tool's schema for exact parameters, roles, and returned fields.

## Create or reuse a build

1. `runs.create` creates a Run bound to a System, or unbound with a `target_kind` and build
   profile. For a new build, build externally, upload through `artifacts.create_run_upload`,
   then call `runs.complete_build`. Follow resource://kdive/docs/operating/external-build-upload.md.
2. Alternatively, pass a compatible `build_ref` from the same Investigation to `runs.create`
   to reuse validated build artifacts. Reuse does not extend their retention deadline; follow
   the returned expiry/recovery guidance if the build has expired.
3. If the Run is unbound, use `runs.bind` to attach a READY System before installation.

## Install and boot

In 0.6.0 external boot is switched off for ppc64le Systems and remote-libvirt hosts: on a host
configured for it, install and boot of such a System are refused (`capability_unsupported`) and do
not fall back to the ordinary boot. New activations are refused on ppc64le; recovery stays
available. 0.6.0 also refuses `runs.install` and `runs.boot` of a remote-libvirt System
(`provider_change_not_recoverable`), except for a System that the provider-host authority owns.

`runs.install` installs the built kernel and modules; `runs.boot` boots the installed Run.
Poll their returned jobs with `jobs.wait`. A Run's top-level `succeeded` means its **build**
completed, not that the guest booted. Inspect `runs.get` for `data.steps`, `data.boot_readiness`,
and console references. A failed boot can reset its step to `pending`; inspect the failed
job and readiness result instead of waiting forever for a successful step.

An install holds its System until KDIVE knows that the provider has finished, also after a cancel or
a worker's death. `data.recovery` of the job shows what is missing. If the result of an install
cannot be found out, its job and its Run fail, and KDIVE does not repeat it. The guest may hold parts
of the kernel. Call `systems.reprovision` to replace the guest, then create a new Run, which can reuse
the build through `build_ref`. `systems.teardown` removes the System instead.

A canceled install or boot does not start again by itself, and its Run keeps its state. The guest may
hold parts of the kernel after a canceled install. Once `systems.get` no longer shows
`data.recovery`, call `runs.install` or `runs.boot` again, without the `idempotency_key` of the first
call: the same job then starts from the beginning. If the result of the canceled call cannot be found
out, call `systems.reprovision` first. This does not hold for a boot through a provider-host
authority: it stays canceled, and `runs.boot` returns the canceled job.

A boot holds its System in the same way until its result is saved. Meanwhile `runs.install` and a
forced `runs.boot` of the Run return `step_in_progress` with the `job_id` to wait for, and
`systems.reprovision` returns `conflict`: wait for the boot job, then call it again. If the job has
ended but its call has not, they name `systems.get`, which shows what is missing. `systems.teardown`
is accepted. It starts after the current boot attempt, and a boot that failed is not tried again
then: its job fails with `system_not_ready`. A guest that never becomes ready ends the boot only at
the time limit of the boot (15 minutes by default with KVM); `jobs.cancel` does not end it sooner.

If the result of a boot cannot be found out, only its job fails and KDIVE does not repeat it. The Run
keeps its state: after `systems.reprovision`, install and boot it again. A boot fails with
`unexpected_kernel` if the provider can tell that the guest runs another kernel than the one that the
Run installed. local-libvirt checks which kernel file the VM was started with. It does not read the
identity of the kernel from inside the guest. It checks nothing if the guest is off at the end of the
boot. remote-libvirt checks nothing. If a snapshot restore brought back an earlier kernel, another
boot fails the same way: call `systems.reprovision`, then install and boot.

local-libvirt refuses an install, before it changes the guest, if the VM of the System cannot be
looked up, is not proved to be the System's (`domain_ownership_unproved`), or writes to another file
than its root disk after a disk-only snapshot (`root_disk_moved`). Only the job fails, and a kernel
that was installed before stays recorded; after `root_disk_moved` it can still be booted. To install
again after `root_disk_moved`, delete every disk-only snapshot with `systems.delete_snapshot`, which
gives the System its root disk back; restoring a snapshot does not help. libvirt cannot delete a
disk-only snapshot that was taken after a memory snapshot; then call `systems.reprovision`. Memory
snapshots, the default, do not move the root disk.

Limits of local-libvirt:

- If a worker dies during an install or a boot, the System stays held until its host reboots. Then
  reprovision it or tear it down.
- A boot that is not ready in time is tried again, and each try restarts the guest. An operator of a
  slow guest raises `KDIVE_LIBVIRT_BOOT_WINDOW_S`.
- Ready means that the guest printed its ready message. It does not prove that SSH works or that
  every module is present.
- KDIVE does not compare installed files with the checksums of the build.
- A killed install can leave temporary files in the staging, scratch or temporary directory.
  Teardown removes the staging ones; an operator removes the others.
- Do not start an install while a snapshot or a restore is running.
- After a restore, boot the Run again before you rely on its results.
- Before a boot of a running guest, KDIVE checks the ownership of its running definition, not of the
  stored one that the power cycle starts.
- Teardown and reprovision leave the file of a disk-only snapshot on the host; an operator removes
  it.

An install counts only for the guest that it was made in, and only until another Run installs its
kernel in the same System. After that `runs.boot` is refused, and a boot that was already queued
fails. `runs.get` still shows the old `data.steps`, and adds `data.steps_outdated` with `reason`,
`detail` and `next_actions`:

| `reason` | What happened | Next call |
|---|---|---|
| `guest_replaced` | The System was reprovisioned | `runs.install` |
| `guest_not_ready` | The guest is being created or replaced | `systems.get`, then `runs.install` once the System is ready |
| `system_gone` | The System failed or was torn down | `runs.create`, with a `build_ref` to reuse the build |
| `other_run_installed` | Another Run installed its kernel later | `runs.install` |
| `install_failed` | A later install failed and may have left parts of its kernel | `runs.install` |
| `install_unfinished` | A later install has not finished | `systems.get`, then `runs.install` |
| `change_result_unknown` | Nobody can tell what the last install, boot, power action or SysRq command did | `systems.reprovision` or `systems.teardown` |
| `debugger_result_unknown` | Nobody can tell what a debugger call did to the guest, or the server was lost while gdb was attached | `runs.boot` with `force=true`, `control.power` with `off`, `systems.reprovision` or `systems.teardown` |
| `system_crashed` | The System was asked to crash | `systems.get`, then `systems.teardown`, or `systems.reprovision` while it is still crashing |
| `install_not_recorded` | An older KDIVE version made the install | `runs.install` |

`runs.install` is refused with `guest_not_ready`, `system_gone` or `system_crashed` too, and then
changes nothing.

Boot the Run again after the new install. `debug.start_session` is refused with the same reasons,
also while the guest still runs the older kernel. So finish debugging a Run before you install
another one in the same System. It is also refused, with `booted_again`, if the Run was booted again
while the session was being opened. Then call it once more. While that boot still runs, a new call is
refused with `boot_first`, and a call that was already opening its session with `system_held`: wait
for the boot job.

Change boot arguments through `runs.install` (`cmdline`/`crashkernel`), then boot again;
`runs.boot` does not take a command line. Inspect `data.replayed` to distinguish an existing
boot job from a fresh attempt. Follow the schema's restage/force rules before requesting one.

## Inspect and finish

- `runs.get` reads one Run's build provenance, step results, and console references.
- `runs.list` lists visible Runs with filters and cursor pagination.
- `runs.set` records or clears an editable `outcome_note`, including on terminal Runs.
- `runs.cancel` cancels a non-terminal Run; it does not tear down the System. Restricting
  external-boot activations must be resolved through the returned recovery action first.
- `runs.release_external_boot` enqueues release of an active external boot owned by this Run.
  It refuses while a job or debug session holds the System. Poll the returned job; repeated
  identical requests recover that job. Recovery-conflict/failed states need the recovery
  guidance in `runs.get` and resource://kdive/docs/guide/toolsets/systems.md.

System teardown and allocation release are separate steps; see
resource://kdive/docs/guide/toolsets/systems.md.
