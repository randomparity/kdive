# Host slot held after its lease ended

A host slot and its PCIe devices stay in use until the System that used them is confirmed gone, even
after the Allocation was released or expired
([ADR-0676](../../adr/0676-at-capacity-denial-host-wide-breakdown.md), #3941). Normally the
reconciler tears the System down and the slot returns within a few passes. Use this runbook when it
does not, or when an upgrade shows slots in use that used to be counted as free.

## Symptom

`allocations.request` is denied with `at_capacity`, and `in_use_held_only` is above zero. In
`resources.availability`, `in_use` is higher than the number of live Allocations on the host.

## Find the System

As platform auditor, run `inventory.list` with the host's `resource_id`. Look for a System that is
not `torn_down` and whose Allocation is `released`, `expired` or `failed`. A `failed` System holds
the slot only if its guest may still exist; the listing does not show which, and repeating its
teardown is safe.

`systems.get` returns `data.recovery` if a change to the System is unfinished. It names what is
still missing.

## Clear it

1. If `data.recovery` is present, do what it says first. The slot stays held until that change is
   settled, and nothing else can change the System.
2. Run `systems.teardown <system-id>`, which needs the project `admin` role. A platform operator
   outside the project can use `kdivectl ops force-teardown` instead.
3. Wait for the job. If it fails, correct the cause that it reports and run the teardown again. A
   `failed` System stays `failed`, with its failure category, but no longer holds the slot.

A System in `tearing_down` with external-boot history has [its own
runbook](stuck-tearing-down-system.md).

## Remote-libvirt

Remote-libvirt refuses teardown until #3934. A remote System whose lease ended keeps its slot until
that is available. Keep the host cordoned, or raise its capacity with `ops.set_host_capacity` only
after confirming on the host that the guest is gone.

## After an upgrade

Systems from before provider changes were recorded are judged by their old records. A `failed`
System that was once ready and has no successful teardown job holds its slot until you tear it down.
One that failed before it was ever ready does not, even if part of its guest is left.
