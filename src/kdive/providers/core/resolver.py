"""Per-kind provider runtime registry (ADR-0071).

The resolver maps a ``ResourceKind`` to the ``ProviderRuntime`` that serves it.
Post-System worker ops resolve their runtime from the System's Resource kind
(``job -> system -> allocation -> resource.kind``); an unregistered kind fails
closed with ``configuration_error`` rather than falling through to a default.
Concrete runtimes are still constructed only in :mod:`kdive.providers.assembly.composition`.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.core.availability import Feature, narrow, switched_off
from kdive.providers.core.invocation import ProviderInvocation
from kdive.providers.core.runtime import ProviderRuntime

_log = logging.getLogger(__name__)

_KIND_FOR_SYSTEM: LiteralString = (
    "SELECT r.kind AS kind, r.name AS name, r.capabilities AS capabilities, "
    "s.provisioning_profile->>'arch' AS arch FROM systems s "
    "JOIN allocations a ON a.id = s.allocation_id "
    "JOIN resources r ON r.id = a.resource_id "
    "WHERE s.id = %s"
)
_KIND_FOR_RUN: LiteralString = (
    "SELECT r.kind AS kind, r.name AS name, r.capabilities AS capabilities, "
    "s.provisioning_profile->>'arch' AS arch FROM runs rn "
    "JOIN systems s ON s.id = rn.system_id "
    "JOIN allocations a ON a.id = s.allocation_id "
    "JOIN resources r ON r.id = a.resource_id "
    "WHERE rn.id = %s"
)
_KIND_FOR_ALLOCATION: LiteralString = (
    "SELECT r.kind AS kind, r.name AS name, r.capabilities AS capabilities, "
    "NULL AS arch FROM allocations a "
    "JOIN resources r ON r.id = a.resource_id "
    "WHERE a.id = %s"
)
_KIND_FOR_SESSION: LiteralString = (
    "SELECT res.kind AS kind, res.name AS name, res.capabilities AS capabilities, "
    "s.provisioning_profile->>'arch' AS arch FROM debug_sessions ds "
    "JOIN runs rn ON rn.id = ds.run_id "
    "JOIN systems s ON s.id = rn.system_id "
    "JOIN allocations a ON a.id = s.allocation_id "
    "JOIN resources res ON res.id = a.resource_id "
    "WHERE ds.id = %s"
)


@dataclass(frozen=True, slots=True)
class ProviderBinding:
    """A resolved provider runtime paired with the Resource identity that selected it."""

    kind: ResourceKind
    runtime: ProviderRuntime
    resource_name: str | None = None
    switched_off: frozenset[Feature] = frozenset()

    def require_on(self, feature: Feature) -> None:
        """Refuse a switched-off ``feature`` before any effect (ADR-0883).

        Raises:
            CategorizedError: ``CONFIGURATION_ERROR``, terminal for a job.
        """
        if feature in self.switched_off:
            raise CategorizedError(
                f"{feature.value} is switched off for this System",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={
                    "reason": "capability_unsupported",
                    "capability": feature.value,
                    "provider": self.kind.value,
                },
                terminal=True,
            )

    @property
    def cache_key(self) -> tuple[ResourceKind, str | None]:
        """Stable key for caches whose runtime may be resource-specific."""
        return (self.kind, self.resource_name)


class ProviderResolver:
    """A static ``ResourceKind -> ProviderRuntime`` registry.

    Built per deployment by
    :meth:`kdive.providers.assembly.composition.ProviderComposition.build_provider_resolver`.
    Selection is exhaustive and fail-closed: an unregistered kind raises
    ``configuration_error`` at resolution. The map may be empty (a deployment that disables
    every provider, ADR-0131); resolution then fails closed for every kind and discovery
    registration is a no-op.
    """

    def __init__(self, runtimes: Mapping[ResourceKind, ProviderRuntime]) -> None:
        self._runtimes: dict[ResourceKind, ProviderRuntime] = dict(runtimes)
        if not self._runtimes:
            # An empty resolver is a valid (ADR-0131) but degenerate state: every provider is
            # disabled, so every resolution fails closed. Warn at the single construction
            # chokepoint so the server and worker tiers (whose readiness probes do not inspect
            # provider composition) surface a zero-provider deployment at startup, not only on
            # the first request that finds no Resource.
            _log.warning(
                "ProviderResolver built with no registered runtimes: every provider is "
                "disabled, so all resource resolution will fail with configuration_error"
            )

    def resolve(self, kind: ResourceKind) -> ProviderRuntime:
        """Return the runtime registered for ``kind`` or fail closed."""
        runtime = self._runtimes.get(kind)
        if runtime is None:
            raise CategorizedError(
                f"no provider runtime is registered for resource kind {kind.value!r}",
                category=ErrorCategory.CONFIGURATION_ERROR,
                details={
                    "kind": kind.value,
                    # "available" is allowlisted in safe_error_details' _ENUMERATION_KEYS so the
                    # composed-kinds list survives redaction into the delivered envelope; mirrors
                    # assert_kind_composed (ADR-0269) so both fail-closed paths agree (#885).
                    "available": sorted(k.value for k in self._runtimes),
                },
            )
        return runtime

    def registered_kinds(self) -> frozenset[ResourceKind]:
        return frozenset(self._runtimes)

    def runtimes(self) -> tuple[ProviderRuntime, ...]:
        return tuple(self._runtimes.values())

    async def register_all_discovery(self, pool: AsyncConnectionPool) -> None:
        """Run every composed runtime's discovery registrar.

        Discovery keys on the map entry's own kind, not on a Resource that does
        not yet exist (ADR-0071), so it fans out over the composed runtimes.
        One runtime's registration failure must not starve the others (a
        worker-only host has no local libvirtd, but its remote-libvirt resource
        still has to register), so each registrar is isolated: the first
        failure is re-raised only after every runtime has been attempted.

        Logs the composed kinds at ``INFO`` (ADR-0131): a deployment that disables
        every provider now constructs an empty resolver instead of crashing, so the
        zero-provider case must be visible in the log rather than surfacing only when
        the first ``allocations.request`` finds no Resource.
        """
        kinds = sorted(kind.value for kind in self._runtimes)
        _log.info("registering discovery for %d provider runtime(s): %s", len(kinds), kinds)
        first_failure: Exception | None = None
        for kind, runtime in self._runtimes.items():
            try:
                await runtime.register_discovery(pool)
            except Exception as exc:  # noqa: BLE001 - isolate per-runtime registration faults
                _log.warning("discovery registration failed for kind %r: %s", kind.value, exc)
                if first_failure is None:
                    first_failure = exc
        if first_failure is not None:
            raise first_failure

    async def binding_for_system(
        self, conn: AsyncConnection, system_id: UUID, *, invocation: ProviderInvocation
    ) -> ProviderBinding:
        """Resolve the System's provider kind and bound runtime (ADR-0191 F)."""
        return await self._binding(
            conn, _KIND_FOR_SYSTEM, system_id, "system", invocation=invocation
        )

    async def binding_for_run(
        self, conn: AsyncConnection, run_id: UUID, *, invocation: ProviderInvocation
    ) -> ProviderBinding:
        """Resolve the Run's provider kind and bound runtime (ADR-0191 F)."""
        return await self._binding(conn, _KIND_FOR_RUN, run_id, "run", invocation=invocation)

    async def runtime_for_system(
        self, conn: AsyncConnection, system_id: UUID, *, invocation: ProviderInvocation
    ) -> ProviderRuntime:
        return (await self.binding_for_system(conn, system_id, invocation=invocation)).runtime

    async def runtime_for_run(
        self, conn: AsyncConnection, run_id: UUID, *, invocation: ProviderInvocation
    ) -> ProviderRuntime:
        return (await self.binding_for_run(conn, run_id, invocation=invocation)).runtime

    async def runtime_for_allocation(
        self, conn: AsyncConnection, allocation_id: UUID, *, invocation: ProviderInvocation
    ) -> ProviderRuntime:
        binding = await self._binding(
            conn, _KIND_FOR_ALLOCATION, allocation_id, "allocation", invocation=invocation
        )
        return binding.runtime

    async def runtime_for_session(
        self, conn: AsyncConnection, session_id: UUID, *, invocation: ProviderInvocation
    ) -> ProviderRuntime:
        return (await self.binding_for_session(conn, session_id, invocation=invocation)).runtime

    async def binding_for_session(
        self, conn: AsyncConnection, session_id: UUID, *, invocation: ProviderInvocation
    ) -> ProviderBinding:
        return await self._binding(
            conn, _KIND_FOR_SESSION, session_id, "session", invocation=invocation
        )

    async def _binding(
        self,
        conn: AsyncConnection,
        sql: LiteralString,
        object_id: UUID,
        object_kind: str,
        *,
        invocation: ProviderInvocation,
    ) -> ProviderBinding:
        """Bind the runtime of the object's Resource, narrowed to what 0.6.0 ships.

        The name threads per-op identity (#395); the row's capabilities let a provider configured
        on the row (fault-inject, ADR-0074) bind from it. ``arch`` is the guest architecture,
        absent where no System exists yet.
        """
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, (object_id,))
            row = await cur.fetchone()
        if row is None:
            raise CategorizedError(
                f"{object_kind} {object_id} was not found",
                category=ErrorCategory.NOT_FOUND,
                details={"object_kind": object_kind, "object_id": str(object_id)},
            )
        kind, name = ResourceKind(row["kind"]), row["name"]
        runtime = self.resolve(kind).for_resource(
            name, row["capabilities"] or {}, invocation=invocation
        )
        off = switched_off(kind, row["arch"])
        return ProviderBinding(
            kind=kind, runtime=narrow(runtime, off), resource_name=name, switched_off=off
        )
