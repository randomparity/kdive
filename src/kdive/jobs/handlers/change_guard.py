"""Refuse a change that could not be recovered if its worker were lost during it (#3940)."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum

from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.domain.catalog.resources import ResourceKind
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.operations.jobs import JobKind
from kdive.providers.core.resolver import ProviderBinding
from kdive.providers.core.runtime import ChangeRecovery
from kdive.services.effects import worker_has_boot_id


class FakeCase(StrEnum):
    """What must be proved on the fake before a real provider may run an operation."""

    WORKER_KILLED = "worker_killed"
    LATE_COMPLETION = "late_completion"
    CANCELED = "canceled"
    UNKNOWN_RESULT = "unknown_result"


# An entry needs its test in tests/integration/ownership/test_converted*.py; a guard checks.
# A reprovision proves each case for both of its calls.
PROVED_ON_FAKE: Mapping[JobKind, frozenset[FakeCase]] = {
    JobKind.PROVISION: frozenset(FakeCase),
    JobKind.TEARDOWN: frozenset(FakeCase),
    JobKind.REPROVISION: frozenset(FakeCase),
    JobKind.AUTHORIZE_SSH_KEY: frozenset(FakeCase),
    JobKind.INSTALL: frozenset(FakeCase),
    JobKind.BOOT: frozenset(FakeCase),
    JobKind.POWER: frozenset(FakeCase),  # each case for each action except resume
    JobKind.FORCE_CRASH: frozenset(FakeCase),
    JobKind.DIAGNOSTIC_SYSRQ: frozenset(FakeCase),
    JobKind.CAPTURE_VMCORE: frozenset(FakeCase),
}


def require_proved(kind: ResourceKind, operation: JobKind) -> None:
    """Refuse ``operation`` on a real provider until it has passed every case on the fake.

    Raises:
        CategorizedError: ``CONFIGURATION_ERROR``, terminal. Nothing was changed.
    """
    if kind is ResourceKind.FAULT_INJECT:
        return
    missing = frozenset(FakeCase) - PROVED_ON_FAKE.get(operation, frozenset())
    if missing:
        raise _refusal(
            kind,
            operation,
            "operation_not_proved_on_fake",
            f"it has not passed these cases on the fault-inject provider: {sorted(missing)}",
        )


async def require_recoverable(
    conn: AsyncConnection,
    binding: ProviderBinding,
    operation: JobKind,
    *,
    credential: SecretStr,
) -> ChangeRecovery:
    """Return how the change could be recovered, or refuse to make it.

    Raises:
        CategorizedError: ``CONFIGURATION_ERROR``, terminal. Nothing was changed.
    """
    require_proved(binding.kind, operation)
    recovery = binding.runtime.change_recovery
    if recovery is None:
        raise provider_cannot_recover(binding.kind, operation)
    if binding.kind is ResourceKind.LOCAL_LIBVIRT and not await worker_has_boot_id(
        conn, credential=credential
    ):
        raise _refusal(
            binding.kind,
            operation,
            "worker_boot_id_missing",
            "its worker has no recorded boot ID, so a reboot could not prove that an interrupted "
            "change has ended; run local-libvirt workers as host services. This attempt did not "
            "touch the guest",
        )
    return recovery


def provider_cannot_recover(kind: ResourceKind, operation: JobKind) -> CategorizedError:
    """The refusal for a provider whose runtime has no ``change_recovery``."""
    return _refusal(
        kind,
        operation,
        "provider_change_not_recoverable",
        "its provider runs on another host and cannot yet report whether an interrupted "
        "change has ended",
    )


def crash_not_observable(kind: ResourceKind) -> CategorizedError:
    """The refusal for a provider whose runtime has no ``guest_crash``."""
    return _refusal(
        kind,
        JobKind.FORCE_CRASH,
        "crash_not_observable",
        "its provider cannot yet report whether the guest crashed",
    )


def _refusal(kind: ResourceKind, operation: JobKind, reason: str, why: str) -> CategorizedError:
    return CategorizedError(
        f"{operation.value} on {kind.value} is refused: {why}",
        category=ErrorCategory.CONFIGURATION_ERROR,
        details={"reason": reason, "provider": kind.value, "operation": operation.value},
        terminal=True,
    )
