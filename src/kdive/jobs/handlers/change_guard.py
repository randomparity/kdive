"""Refuse a change that could not be recovered if its worker were lost during it (#3940)."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum

from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.providers.core.resolver import ProviderBinding
from kdive.providers.core.runtime import ChangeRecovery
from kdive.services.effects import EffectOperation, worker_has_boot_id


class FakeCase(StrEnum):
    """What must be proved on the fake before a real provider may run an operation."""

    WORKER_KILLED = "worker_killed"
    LATE_COMPLETION = "late_completion"
    CANCELED = "canceled"
    UNKNOWN_RESULT = "unknown_result"


# An entry needs its test in tests/integration/ownership/test_converted.py; a guard compares them.
PROVED_ON_FAKE: Mapping[EffectOperation, frozenset[FakeCase]] = {
    EffectOperation.PROVISION: frozenset(FakeCase),
    EffectOperation.TEARDOWN: frozenset(FakeCase),
}


async def require_recoverable(
    conn: AsyncConnection,
    binding: ProviderBinding,
    operation: EffectOperation,
    *,
    credential: SecretStr,
) -> ChangeRecovery:
    """Return how the change could be recovered, or refuse to make it.

    Raises:
        CategorizedError: ``CONFIGURATION_ERROR``, terminal. Nothing was changed.
    """
    if binding.kind is not ResourceKind.FAULT_INJECT:
        missing = frozenset(FakeCase) - PROVED_ON_FAKE.get(operation, frozenset())
        if missing:
            raise _refusal(
                binding,
                operation,
                "operation_not_proved_on_fake",
                f"it has not passed these cases on the fault-inject provider: {sorted(missing)}",
            )
    recovery = binding.runtime.change_recovery
    if recovery is None:
        raise _refusal(
            binding,
            operation,
            "provider_change_not_recoverable",
            "its provider runs on another host and cannot yet report whether an interrupted "
            "change has ended",
        )
    if binding.kind is ResourceKind.LOCAL_LIBVIRT and not await worker_has_boot_id(
        conn, credential=credential
    ):
        raise _refusal(
            binding,
            operation,
            "worker_boot_id_missing",
            "its worker has no recorded boot ID, so a reboot could not prove that an interrupted "
            "change has ended; run local-libvirt workers as host services",
        )
    return recovery


def _refusal(
    binding: ProviderBinding, operation: EffectOperation, reason: str, why: str
) -> CategorizedError:
    return CategorizedError(
        f"{operation.value} on {binding.kind.value} is refused: {why}",
        category=ErrorCategory.CONFIGURATION_ERROR,
        details={"reason": reason, "provider": binding.kind.value, "operation": operation.value},
        terminal=True,
    )
