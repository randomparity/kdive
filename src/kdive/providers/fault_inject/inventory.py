"""The mock infra-inventory seam (ADR-0072).

The fault-inject provider owns no real infrastructure, so it tracks the synthetic domains it
provisions in an in-process :class:`FaultInjectInventory`. The :class:`FaultInjectReaper` lists that
inventory for the leaked-domain sweep.

The inventory is shared by reference: the provisioner records a domain on its host, teardown/control
forgets it, and the reaper reads the same map — so a domain that outlives its System row is a
*leaked* domain the reaper reports.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Collection
from dataclasses import replace
from uuid import NAMESPACE_URL, UUID, uuid5

from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.fault_inject.guest import BootScript, FakeGuest
from kdive.providers.infra.reaping import HostDomains, HostIdProblem, OwnedDomain
from kdive.providers.ports.guest_crash import CrashAnswer, guest_not_running
from kdive.providers.ports.lifecycle import (
    UnchangedGuestError,
    domain_ownership_refusal,
    root_disk_moved_refusal,
)
from kdive.providers.ports.running_kernel import RunningKernel


def synthetic_host_id(host: str) -> UUID:
    """The ID of a synthetic host; each has its own (ADR-0903)."""
    return uuid5(NAMESPACE_URL, f"fault-inject://{host}")


class FaultInjectInventory:
    """In-process registry of the synthetic domains the mock provider owns."""

    def __init__(self) -> None:
        self._domains: dict[str, UUID] = {}
        self._host_of: dict[str, str] = {}
        self._host_ids: dict[str, UUID | HostIdProblem] = {}
        self._orphaned: set[str] = set()
        self._draws: dict[str, int] = {}
        # A forgotten domain keeps its entry, so that its boot generation never repeats.
        self._guests: dict[str, FakeGuest] = {}
        self._lock = threading.Lock()

    def place(self, domain_name: str, host: str) -> None:
        """Say on which host a domain is; the leaked-domain sweep sees only placed domains."""
        with self._lock:
            self._host_of[domain_name] = host

    def record(self, system_id: UUID, domain_name: str) -> None:
        with self._lock:
            self._domains[domain_name] = system_id
            self._draws.pop(domain_name, None)
            old = self._guests.get(domain_name, FakeGuest())
            generation = old.generation + 1
            self._guests[domain_name] = FakeGuest(
                generation=generation, power=generation, crashes=old.crashes
            )

    def require_owned(self, domain_name: str) -> None:
        """Refuse a domain under the name of a System that belongs to another one (#3947).

        A recorded name of another form names no System, so it is not refused.
        """
        owner = self.system_id_of(domain_name)
        if owner is None or not domain_name.startswith("fault-inject-"):
            return
        if domain_name != f"fault-inject-{owner}":
            raise domain_ownership_refusal(domain_name)

    def move_root_disk(self, domain_name: str) -> None:
        """Move the root disk to another file, as a disk-only snapshot does."""
        self.change_guest(domain_name, lambda guest: replace(guest, root_moved=True))

    def require_installable(self, domain_name: str) -> None:
        """Refuse what an install may not write to (#3948)."""
        try:
            self.require_owned(domain_name)
            if self.guest(domain_name).root_moved:
                raise root_disk_moved_refusal(domain_name)
        except CategorizedError as refused:
            raise UnchangedGuestError.of(refused) from refused

    def forget(self, domain_name: str) -> None:
        with self._lock:
            self._domains.pop(domain_name, None)
            self._draws.pop(domain_name, None)
            self._orphaned.discard(domain_name)
            if (old := self._guests.get(domain_name)) is not None:
                self._guests[domain_name] = FakeGuest(
                    generation=old.generation, power=None, gone=True, crashes=old.crashes
                )

    def guest(self, domain_name: str) -> FakeGuest:
        """Return the domain's guest, or a new one for a domain that this inventory never saw.

        Each worker process has its own inventory, so another process may have made the domain.
        A domain torn down here stays gone here, even if another process makes it again.
        """
        with self._lock:
            return self._guests.get(domain_name, FakeGuest())

    def change_guest(self, domain_name: str, change: Callable[[FakeGuest], FakeGuest]) -> None:
        with self._lock:
            self._guests[domain_name] = change(self._guests.get(domain_name, FakeGuest()))

    def running_kernel(self, system_id: UUID, run_id: UUID) -> RunningKernel:
        """Answer ``RunningKernelPort``; unknown without an install seen here or without power."""
        with self._lock:
            guests = [
                self._guests[name]
                for name, owner in self._domains.items()
                if owner == system_id and name in self._guests
            ]
        if len(guests) != 1 or guests[0].installed is None or guests[0].power is None:
            return RunningKernel.UNKNOWN
        running = guests[0].running
        own = running is not None and running.run_id == run_id
        return RunningKernel.EXPECTED if own else RunningKernel.OTHER

    def mark(self, domain_name: str) -> str:
        """Answer ``GuestCrashPort``. A mark is the generation of the guest and its crashes."""
        self.require_owned(domain_name)
        guest = self.guest(domain_name)
        if guest.gone:
            raise CategorizedError(
                f"fault-inject domain {domain_name!r} is gone",
                category=ErrorCategory.CONTROL_FAILURE,
            )
        if guest.power is None or guest.stopped:
            raise guest_not_running(domain_name)
        return f"{guest.generation}:{guest.crashes}"

    def crashed_since(self, domain_name: str, mark: str) -> CrashAnswer:
        """Answer ``GuestCrashPort``, unknown if the guest is gone or its script says so."""
        self.require_owned(domain_name)
        guest = self.guest(domain_name)
        generation, crashes = map(int, mark.split(":"))
        if guest.gone or guest.generation < generation or not guest.booted.crash_visible:
            return CrashAnswer.UNKNOWN
        return CrashAnswer.CRASHED if guest.crashes > crashes else CrashAnswer.NOT_SEEN

    def script_boot(self, domain_name: str, script: BootScript) -> None:
        """Say what the domain's later boots do."""
        self.change_guest(domain_name, lambda guest: replace(guest, script=script))

    def restart(self, domain_name: str) -> None:
        """Boot the domain again, as a reset or a crash does. A guest that is off turns on."""
        self.change_guest(domain_name, FakeGuest.started)

    def next_draw(self, domain_name: str) -> tuple[UUID, int] | None:
        """Claim the domain's next 1-based draw ordinal, or ``None`` for an unknown domain.

        The ordinal is the ``attempt`` of a per-call fault draw (ADR-0072, ADR-0074). It lives with
        the domain, so every binding of one System shares it and a (re)provision or teardown
        restarts it.
        """
        with self._lock:
            system_id = self._domains.get(domain_name)
            if system_id is None:
                return None
            ordinal = self._draws.get(domain_name, 0) + 1
            self._draws[domain_name] = ordinal
            return system_id, ordinal

    def flag_orphan(self, domain_name: str) -> None:
        """Mark a domain as intentionally orphaned by a mid-op cancel (idempotent).

        The ``ORPHAN_FLAGGED`` cancel policy (``cancel_policy.py``) leaves the domain in the
        inventory rather than rolling it back; the flag records that the residue was left
        *deliberately* by a cancel, so an operator can tell it apart from best-effort tolerated
        residue. The entry itself is what the leaked-domain sweep finds. A domain already forgotten
        has no entry to find, so no flag is stored.
        """
        with self._lock:
            if domain_name in self._domains:
                self._orphaned.add(domain_name)

    def is_orphaned(self, domain_name: str) -> bool:
        with self._lock:
            return domain_name in self._orphaned

    def system_id_of(self, domain_name: str) -> UUID | None:
        with self._lock:
            return self._domains.get(domain_name)

    def owned_domains(self) -> list[OwnedDomain]:
        with self._lock:
            return [OwnedDomain(name, system_id) for name, system_id in self._domains.items()]

    def set_host_id(self, host: str, host_id: UUID | HostIdProblem) -> None:
        """Give a host another ID, or a problem, instead of the ID made from its name."""
        with self._lock:
            self._host_ids[host] = host_id

    def hosts(self, registered: Collection[str] = ()) -> list[HostDomains]:
        """Return each registered host and each that ever had a domain, with its domains now."""
        owned = self.owned_domains()
        with self._lock:
            names = dict.fromkeys((*self._host_of.values(), *registered))
            found: dict[str, list[OwnedDomain]] = {host: [] for host in names}
            ids = {host: self._host_ids.get(host, synthetic_host_id(host)) for host in names}
            for domain in owned:
                if (host := self._host_of.get(domain.name)) is not None:
                    found[host].append(domain)
        return [
            HostDomains(
                ResourceKind.FAULT_INJECT, tuple(domains), resource_name=host, host_id=ids[host]
            )
            for host, domains in found.items()
        ]


class FaultInjectReaper:
    """The reconciler ``InfraReaper`` port backed by a :class:`FaultInjectInventory`."""

    def __init__(self, inventory: FaultInjectInventory) -> None:
        self._inventory = inventory

    async def list_owned(
        self, registered: Collection[tuple[ResourceKind, str]] = ()
    ) -> list[HostDomains]:
        return self._inventory.hosts(
            [name for kind, name in registered if kind is ResourceKind.FAULT_INJECT]
        )
