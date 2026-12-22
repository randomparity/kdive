"""Local-libvirt external-boot authority adapter (ADR-0584, #2199).

The fake below stands in for ``LocalExternalBootIO`` so the real coordinator
``LocalLibvirtExternalBoot`` runs under test; only the host resources beneath it are
doubled.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import inspect
import logging
import os
import stat
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.external_boot_values import (
    AbsentComponentState,
    ComponentState,
    ExternalBootActivationBinding,
    ExternalBootPreparationObservation,
    KernelIdentity,
    OpaqueProviderRef,
    PresentComponentState,
    ProviderStateIdentity,
    RecoveryObjectObservation,
    RecoveryPoint,
    RunningKernelObservation,
)
from kdive.providers.external_boot_authority.journal import FileAuthorityJournal
from kdive.providers.external_boot_authority.protocol import (
    AuthenticatedPeer,
    AuthorityCommitContextV1,
    AuthorityConflictResolutionRequestV1,
    AuthorityInstallRefusalV1,
    AuthorityMutationRequestV1,
    AuthorityOperation,
    AuthorityPreparationMutationRequestV1,
    AuthorityRecoveryObservationContextV1,
    AuthorityServiceError,
    AuthorityTakeoverRequestV1,
    AuthorityTeardownMutationRequestV1,
    JournalPhase,
    JournalRecordV1,
    RecoveryObjectBindingV1,
    operation_is_permitted,
    record_digest,
)
from kdive.providers.external_boot_authority.service import (
    AuthorityMutationAdapter,
    ExternalBootAuthorityService,
    ProofBarrierAbort,
)
from kdive.providers.external_boot_authority.service_teardown import InterruptedPreparationCommit
from kdive.providers.external_boot_authority.stranded import (
    StrandedAuthorityFacts,
    StrandedTarget,
)
from kdive.providers.external_boot_authority.teardown import (
    AuthoritySystemTeardownFacts,
    AuthorityTeardownReservationV1,
)
from kdive.providers.local_libvirt import external_boot_authority as adapter_module
from kdive.providers.local_libvirt.external_boot_authority import (
    LocalExternalBootAuthorityAdapter,
)
from kdive.providers.local_libvirt.lifecycle.boot.external_boot import (
    GuestRecoveryWriter,
    LocalExternalBootIO,
    LocalExternalBootMaterializer,
    LocalLibvirtExternalBoot,
    LocalObservedState,
    RealLocalExternalBootIO,
)
from kdive.providers.local_libvirt.lifecycle.boot.guest_free_space import GuestFreeSpaceRefusal
from kdive.providers.local_libvirt.lifecycle.boot.recovery_store import (
    CleanupQuarantineReceiptV1,
    CleanupTombstoneV1,
    FinalizeCleanupProof,
    LocalPartialAbortReceiptV1,
    LocalRecoveryMetadataV1,
    LocalSystemTeardownAnchorV1,
    LocalSystemTeardownIntentV1,
    RecoveryIntentAbsentError,
    RecoveryMetadataStore,
    RecoveryPhase,
    recovery_point_digest,
)
from kdive.providers.local_libvirt.lifecycle.boot.session import (
    LocalExternalBootOperationLease,
    LocalExternalBootSessionFactory,
    LocalExternalBootTimingConfigurationError,
)
from kdive.providers.local_libvirt.lifecycle.boot.session_mechanisms import (
    LocalArtifactRoot,
    LocalOperationLane,
    LocalOperationLeaseScope,
)

# The authority service's own repository double. Reused rather than reimplemented here:
# a second implementation of `AuthorityRepository` in this package could drift from the
# contract the service is actually tested against, which is the thing these tests rely on.
from kdive.providers.shared.runtime_paths import domain_name_for, overlay_path
from tests.providers.external_boot_authority.service_support import _Repository
from tests.providers.local_libvirt.lifecycle.boot.session_support import Conn, Domain, Guest
from tests.providers.local_libvirt.lifecycle.boot.session_support import _xml as _session_xml
from tests.support.external_boot_plan import external_boot_materialization, external_boot_plan

pytestmark = pytest.mark.anyio

SYSTEM_ID = UUID("00000000-0000-0000-0000-000000000001")
RUN_ID = UUID("00000000-0000-0000-0000-000000000002")
ACTIVATION_ID = UUID("00000000-0000-0000-0000-000000000003")
AUTHORITY_ID = UUID("00000000-0000-0000-0000-00000000000a")
ATTEMPT_ID = UUID("00000000-0000-0000-0000-00000000000b")

PLAN_IDENTITY = "sha256:" + "6" * 64
SOURCE_IDENTITY = "sha256:" + "b" * 64
TARGET_IDENTITY = "sha256:" + "c" * 64
SOURCE_MODULES = AbsentComponentState()
TARGET_MODULES = PresentComponentState(manifest="sha256:" + "3" * 64)

_SOURCE_XML = "<domain type='kvm'><name>d</name><devices><disk src='/old'/></devices></domain>"

_BINDING = ExternalBootActivationBinding(
    system_id=str(SYSTEM_ID),
    run_id=str(RUN_ID),
    activation_id=str(ACTIVATION_ID),
)
_RECOVERY_REF = OpaqueProviderRef(ref=f"local-recovery-v1/{SYSTEM_ID}/{ACTIVATION_ID}")
_TEARDOWN_RESERVATION = AuthorityTeardownReservationV1(
    disposition="ready",
    store_identity=OpaqueProviderRef(ref="stores/private"),
    owner_key=OpaqueProviderRef(ref="owners/private"),
    reserved_bytes=4096,
)


def _teardown_facts(
    intent: LocalSystemTeardownIntentV1, *, recovery_absent: bool = True
) -> AuthoritySystemTeardownFacts:
    return AuthoritySystemTeardownFacts(
        intent_identity=intent.identity,
        domain_absent=True,
        overlay_absent=True,
        baseline_absent=True,
        recovery_absent=recovery_absent,
        quarantine_retained=not recovery_absent,
        completed_at=datetime(2026, 9, 6, tzinfo=UTC) if recovery_absent else None,
        reservation=intent.reservation,
    )


# Provider-native vocabulary that must never appear in the adapter module: generic libvirt
# power operations, domain-XML synthesis, and host-resource selectors.
_FORBIDDEN_NAMES = (
    "create",
    "destroy",
    "reset",
    "shutdown",
    "define_xml",
    "defineXML",
    "XMLDesc",
    "createXML",
    "render_target_xml",
    "target_xml",
    "source_xml",
    "open_artifact",
    "libvirt",
    "guestfs",
    "subprocess",
)


def _metadata(phase: RecoveryPhase = "pre-stop-intent") -> LocalRecoveryMetadataV1:
    return LocalRecoveryMetadataV1(
        binding=_BINDING,
        plan_identity=PLAN_IDENTITY,
        materialization_identity="sha256:" + "7" * 64,
        release="6.12.0",
        materialized_modules=OpaqueProviderRef(ref="artifacts/system/run/modules"),
        materialized_modules_sha256="sha256:" + "8" * 64,
        materialized_modules_bytes=123,
        source_xml_sha256="sha256:" + hashlib.sha256(_SOURCE_XML.encode()).hexdigest(),
        source_xml=_SOURCE_XML,
        source_definition="sha256:" + "a" * 64,
        source_boot=SOURCE_IDENTITY,
        target_boot=TARGET_IDENTITY,
        target_projection_sha256="sha256:" + "d" * 64,
        target_xml_sha256="sha256:"
        + hashlib.sha256(_SOURCE_XML.replace("/old", "/new").encode()).hexdigest(),
        target_xml=_SOURCE_XML.replace("/old", "/new"),
        expected_running=KernelIdentity(
            architecture="x86_64", release="6.12.0", gnu_build_id="01020304"
        ),
        source_state=ProviderStateIdentity(definition=SOURCE_IDENTITY, modules=SOURCE_MODULES),
        target_state=ProviderStateIdentity(definition=TARGET_IDENTITY, modules=TARGET_MODULES),
        prior_power="running",
        capture={"state": "absent"},
        phase=phase,
    )


class _FakeIO:
    """Stands in for ``LocalExternalBootIO``; the coordinator above it is the real one."""

    def __init__(
        self,
        metadata: LocalRecoveryMetadataV1 | None = None,
        *,
        observed: LocalObservedState | None = None,
        reopen_fault: bool = False,
        observe_fault: bool = False,
        define_target_faults: int = 0,
    ) -> None:
        self.define_target_faults = define_target_faults
        self.metadata = metadata if metadata is not None else _metadata()
        self.observed = (
            observed
            if observed is not None
            else LocalObservedState(
                definition=SOURCE_IDENTITY, modules=SOURCE_MODULES, active=False
            )
        )
        self.reopen_fault = reopen_fault
        self.observe_fault = observe_fault
        self.actions: list[str] = []
        self.tombstone = False
        self.tombstone_error: BaseException | None = None
        self.finalize_error: BaseException | None = None
        # `publish_tombstone` writes the tombstone and then unlinks `intent.json`. Modelling
        # both lets `finalize_tombstone` below refuse exactly where the real store refuses.
        self.intent_present = True
        self.finalized_proof: FinalizeCleanupProof | None = None
        self.cleanup_quarantine: CleanupQuarantineReceiptV1 | None = None
        # Raised by `reopen_binding` in place of returning the record. `FileNotFoundError` is
        # what the real store raises for every state in which the recovery record cannot be
        # rebuilt; `OSError` stands for a read that merely failed.
        self.reopen_error: BaseException | None = None
        self.partial_abort_result: Literal["removed", "absent", "not-partial"] = "not-partial"
        self.recovery_absent = False
        self.begun_teardown_intent: LocalSystemTeardownIntentV1 | None = None
        self.acknowledged: LocalObservedState | None = None
        self.discard_error: BaseException | None = None

    # -- LocalExternalBootIO -------------------------------------------------------
    def open(self, authority: OpaqueProviderRef, expected: object) -> _FakeContext:
        del expected
        self.actions.append(f"open:{authority.ref}")
        return _FakeContext(self)

    def open_pinned(self, authority: OpaqueProviderRef, expected: object) -> _FakeContext:
        del expected
        self.actions.append(f"open:{authority.ref}")
        return _FakeContext(self)

    def finalize_tombstone(self, recovery: RecoveryPoint, proof: FinalizeCleanupProof) -> None:
        del recovery
        if self.finalize_error is not None:
            raise self.finalize_error
        if self.tombstone and self.intent_present:
            self.intent_present = False
        self.tombstone = False
        self.cleanup_quarantine = None
        self.finalized_proof = proof
        self.recovery_absent = True
        self.actions.append("finalize")

    def record_cleanup_quarantine(
        self, recovery: RecoveryPoint, proof: FinalizeCleanupProof
    ) -> None:
        self.cleanup_quarantine = CleanupQuarantineReceiptV1(
            tombstone=CleanupTombstoneV1(
                binding=recovery.binding,
                recovery_point=recovery,
                point_digest=recovery_point_digest(recovery),
            ),
            proof=proof,
        )

    def read_cleanup_quarantine(
        self, binding: ExternalBootActivationBinding
    ) -> CleanupQuarantineReceiptV1 | None:
        del binding
        return self.cleanup_quarantine

    def adopt_cleanup_quarantine(self, receipt: CleanupQuarantineReceiptV1) -> None:
        self.cleanup_quarantine = receipt.model_copy(update={"managed": True})

    # -- LocalExternalBootOperation ------------------------------------------------
    def recovery_ref(self, binding: ExternalBootActivationBinding) -> OpaqueProviderRef:
        del binding
        return _RECOVERY_REF

    def reopen(self, recovery: RecoveryPoint) -> LocalRecoveryMetadataV1:
        del recovery
        return self.reopen_binding(_BINDING)

    def reopen_binding(self, binding: ExternalBootActivationBinding) -> LocalRecoveryMetadataV1:
        del binding
        self.actions.append("reopen")
        if self.reopen_error is not None:
            raise self.reopen_error
        if not self.intent_present:
            # `publish_tombstone` unlinked `intent.json`, so the real store can no longer
            # rebuild the record. Without this the double would exhibit "cleanup completed,
            # record still resolvable", which production cannot reach.
            raise RecoveryIntentAbsentError("intent.json")
        if self.reopen_fault:
            raise LookupError("libguestfs: /var/lib/kdive/secret.key unreadable")
        return self.metadata

    def reopen_cleanup_tombstone(
        self, binding: ExternalBootActivationBinding
    ) -> CleanupTombstoneV1:
        if self.tombstone_error is not None:
            raise self.tombstone_error
        if not self.tombstone:
            raise FileNotFoundError("tombstone.json")
        point = _point(self.metadata)
        return CleanupTombstoneV1(
            binding=binding,
            recovery_point=point,
            point_digest=recovery_point_digest(point),
        )

    def observe_state(self, metadata: LocalRecoveryMetadataV1) -> LocalObservedState:
        del metadata
        self.actions.append("observe-state")
        if self.observe_fault:
            raise LookupError("libvirt: qemu+ssh://operator@vmhost/system refused")
        return self.observed

    def activate_modules(self, metadata: LocalRecoveryMetadataV1) -> None:
        self.actions.append("activate-modules")
        self.record_phase(metadata, "module-restored")

    def define_target(self, metadata: LocalRecoveryMetadataV1) -> None:
        self.actions.append("define-target")
        if self.define_target_faults > 0:
            # Interrupt the operation after activate_modules committed the module tree but
            # before the target definition is acknowledged.
            self.define_target_faults -= 1
            raise LookupError("libvirt: define interrupted")
        self.record_phase(metadata, "target-defined")

    def observe_running(self, metadata: LocalRecoveryMetadataV1) -> RunningKernelObservation:
        self.actions.append("observe-running")
        return RunningKernelObservation(
            identity=metadata.expected_running,
            cmdline=b"root=UUID=x",
            expected_cmdline=b"root=UUID=x",
        )

    def recover_modules(
        self, metadata: LocalRecoveryMetadataV1, acknowledged: LocalObservedState | None = None
    ) -> None:
        self.acknowledged = acknowledged
        self.actions.append("recover-modules")
        self.record_phase(metadata, "module-restored")

    def define_source(
        self, metadata: LocalRecoveryMetadataV1, acknowledged: LocalObservedState | None = None
    ) -> None:
        del acknowledged
        self.actions.append("define-source")
        self.record_phase(metadata, "source-restored")

    def restore_power(self, metadata: LocalRecoveryMetadataV1) -> None:
        self.actions.append("restore-power")
        self.record_phase(metadata, "recovered")

    def record_phase(
        self, metadata: LocalRecoveryMetadataV1, phase: RecoveryPhase
    ) -> LocalRecoveryMetadataV1:
        self.actions.append(f"phase:{phase}")
        self.metadata = metadata.model_copy(update={"phase": phase})
        return self.metadata

    def cleanup_complete(self, recovery: RecoveryPoint) -> bool:
        del recovery
        return self.tombstone

    def cleanup(self, metadata: LocalRecoveryMetadataV1, point_digest: str) -> None:
        del metadata, point_digest
        self.actions.append("cleanup")
        self.tombstone = True
        self.intent_present = False

    def abort_preparation(
        self,
        binding: ExternalBootActivationBinding,
        plan_identity: str,
        source_identity: str,
        target_identity: str,
        authority: OpaqueProviderRef,
    ) -> Literal["removed", "absent", "not-partial"]:
        del binding, plan_identity, source_identity, target_identity, authority
        self.actions.append("abort-preparation")
        return self.partial_abort_result

    def recovery_is_absent(self, binding: ExternalBootActivationBinding) -> bool:
        del binding
        self.actions.append("recovery-absence")
        return self.recovery_absent

    def begin_system_teardown(
        self, intent: LocalSystemTeardownIntentV1, authority: OpaqueProviderRef
    ) -> AuthoritySystemTeardownFacts:
        del authority
        self.begun_teardown_intent = intent
        self.actions.append("begin-system-teardown")
        return _teardown_facts(intent, recovery_absent=self.recovery_absent)

    def teardown_system(
        self, intent: LocalSystemTeardownIntentV1, authority: OpaqueProviderRef
    ) -> AuthoritySystemTeardownFacts:
        del authority
        self.actions.append("teardown-system")
        return _teardown_facts(intent, recovery_absent=self.recovery_absent)

    def observe_system_teardown(
        self, intent: LocalSystemTeardownAnchorV1, authority: OpaqueProviderRef
    ) -> AuthoritySystemTeardownFacts:
        del authority
        self.actions.append("observe-system-teardown")
        return AuthoritySystemTeardownFacts(
            intent_identity=intent.identity,
            domain_absent=True,
            overlay_absent=True,
            baseline_absent=True,
            recovery_absent=self.recovery_absent,
            quarantine_retained=not self.recovery_absent,
            completed_at=(datetime(2026, 9, 6, tzinfo=UTC) if self.recovery_absent else None),
            reservation=_TEARDOWN_RESERVATION,
        )

    def system_teardown_recovery_point(
        self, intent: LocalSystemTeardownIntentV1, authority: OpaqueProviderRef
    ) -> RecoveryPoint | None:
        del intent, authority
        self.actions.append("system-teardown-recovery-point")
        if self.reopen_error is not None:
            return None
        return _point(self.metadata)

    def system_teardown_recovery_is_absent(
        self, intent: LocalSystemTeardownIntentV1, authority: OpaqueProviderRef
    ) -> bool:
        del intent, authority
        self.actions.append("system-teardown-recovery-absence")
        return self.recovery_absent

    def discard_system_teardown_recovery(
        self,
        intent: LocalSystemTeardownIntentV1,
        recovery: RecoveryPoint,
        proof: FinalizeCleanupProof,
        authority: OpaqueProviderRef,
    ) -> None:
        del intent
        self.actions.append("discard-system-teardown-recovery")
        if self.discard_error is not None:
            raise self.discard_error
        self.finalize_tombstone(recovery, proof)

    def abort_system_teardown_preparation(
        self,
        binding: ExternalBootActivationBinding,
        plan_identity: str,
        authority: OpaqueProviderRef,
        *,
        materialization_receipt: str | None = None,
    ) -> Literal["removed", "absent", "not-partial"]:
        del binding, plan_identity, authority, materialization_receipt
        self.actions.append("abort-system-teardown-preparation")
        if self.partial_abort_result in {"removed", "absent"}:
            self.recovery_absent = True
        return self.partial_abort_result

    def materialize(self, plan: object) -> object:
        raise AssertionError("the authority adapter must not materialize")

    def prepare(self, materialization: object, binding: object) -> object:
        raise AssertionError("the authority adapter must not prepare")


class _FakeContext:
    def __init__(self, io: _FakeIO) -> None:
        self._io = io

    def __enter__(self) -> _FakeIO:
        return self._io

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        del exc_type, exc, traceback


def _adapter(io: _FakeIO) -> LocalExternalBootAuthorityAdapter:
    ports = LocalLibvirtExternalBoot(cast(LocalExternalBootIO, io))
    return LocalExternalBootAuthorityAdapter(ports)


@pytest.mark.parametrize(
    ("partial", "initially_absent", "expects_abort"),
    [("removed", False, True), ("not-partial", True, False)],
)
@pytest.mark.anyio
async def test_system_teardown_persists_intent_before_pending_or_released_cleanup(
    partial: Literal["removed", "not-partial"],
    initially_absent: bool,
    expects_abort: bool,
) -> None:
    io = _FakeIO()
    io.reopen_error = FileNotFoundError("no recovery point")
    io.partial_abort_result = partial
    io.recovery_absent = initially_absent
    adapter = _adapter(io)
    request = _system_teardown_request()
    context = _context(AuthorityOperation.TEARDOWN)
    result = await adapter.execute_system_teardown(request, context, _TEARDOWN_RESERVATION)

    assert result.complete
    assert ("abort-system-teardown-preparation" in io.actions) is expects_abort
    if expects_abort:
        assert io.actions.index("begin-system-teardown") < io.actions.index(
            "abort-system-teardown-preparation"
        )
    assert io.actions[-1] == "teardown-system"
    assert io.begun_teardown_intent is not None
    assert io.begun_teardown_intent.reservation == _TEARDOWN_RESERVATION
    assert not hasattr(io.begun_teardown_intent, "expected_source_identity")
    assert not hasattr(io.begun_teardown_intent, "recovery_references")
    adapter.close()


@pytest.mark.anyio
async def test_system_teardown_retains_unclassified_recovery_without_host_mutation() -> None:
    io = _FakeIO()
    io.reopen_error = FileNotFoundError("no recovery point")
    io.partial_abort_result = "not-partial"
    io.recovery_absent = False
    adapter = _adapter(io)
    request = _system_teardown_request()
    context = _context(AuthorityOperation.TEARDOWN)

    result = await adapter.execute_system_teardown(request, context, _TEARDOWN_RESERVATION)

    assert result.quarantine_retained
    assert io.actions[0] == "begin-system-teardown"
    assert "teardown-system" not in io.actions
    adapter.close()


@pytest.mark.anyio
async def test_system_teardown_recovers_and_cleans_owned_point_before_host_mutation() -> None:
    io = _FakeIO(_metadata("recovered"))
    adapter = _adapter(io)
    request = _system_teardown_request()
    context = _context(AuthorityOperation.TEARDOWN)
    result = await adapter.execute_system_teardown(request, context, _TEARDOWN_RESERVATION)

    assert result.complete
    assert io.actions.index("begin-system-teardown") < io.actions.index("finalize")
    assert io.actions.index("finalize") < io.actions.index("teardown-system")
    adapter.close()


@pytest.mark.anyio
async def test_interrupted_prepare_refuses_published_point_before_host_cleanup() -> None:
    io = _FakeIO(_metadata("recovered"))
    adapter = _adapter(io)
    context = InterruptedPreparationCommit(
        **_context(AuthorityOperation.TEARDOWN).model_dump(by_alias=True),
        materialization_receipt="sha256:" + "3" * 64,
    )
    with pytest.raises(AuthorityServiceError) as refused:
        await adapter.execute_system_teardown(
            _system_teardown_request(), context, _TEARDOWN_RESERVATION
        )
    assert refused.value.category == "provider_conflict"
    assert "system-teardown-recovery-point" in io.actions
    assert "discard-system-teardown-recovery" not in io.actions
    assert "teardown-system" not in io.actions
    adapter.close()


@pytest.mark.anyio
async def test_system_teardown_finalizes_unfinalized_tombstone_without_recover() -> None:
    """#2898: cleanup published the tombstone, then the attempt died before finalization.

    The tombstone unlinked the intent, so recovering the point again could never succeed.
    """
    io = _FakeIO(_metadata("recovered"))
    io.tombstone = True
    io.intent_present = False
    adapter = _adapter(io)

    result = await adapter.execute_system_teardown(
        _system_teardown_request(), _context(AuthorityOperation.TEARDOWN), _TEARDOWN_RESERVATION
    )

    assert result.complete
    assert "reopen" not in io.actions
    assert "cleanup" not in io.actions
    assert io.actions.index("finalize") < io.actions.index("teardown-system")
    adapter.close()


@pytest.mark.anyio
async def test_system_teardown_settles_pre_stop_intent_activation() -> None:
    io = _FakeIO(_metadata("pre-stop-intent"))
    adapter = _adapter(io)
    request = _system_teardown_request()
    context = _context(AuthorityOperation.TEARDOWN)

    result = await adapter.execute_system_teardown(request, context, _TEARDOWN_RESERVATION)

    assert result.complete
    assert "recover-modules" not in io.actions
    assert io.actions.index("discard-system-teardown-recovery") < io.actions.index(
        "teardown-system"
    )
    adapter.close()


@pytest.mark.parametrize(
    "phase",
    ["pre-stop-intent", "target-defined", "new-live", "module-restored", "source-restored"],
)
@pytest.mark.anyio
async def test_system_teardown_discards_retained_recovery_without_recovering_it(
    phase: RecoveryPhase,
) -> None:
    """#3341: a conflicted activation cannot be recovered, and teardown destroys it anyway."""
    io = _FakeIO(_metadata(phase))
    adapter = _adapter(io)

    result = await adapter.execute_system_teardown(
        _system_teardown_request(), _context(AuthorityOperation.TEARDOWN), _TEARDOWN_RESERVATION
    )

    assert result.complete
    recovery_steps = {"recover-modules", "define-source", "restore-power", "phase:recovered"}
    assert not recovery_steps & set(io.actions)
    assert "cleanup" not in io.actions
    assert io.actions.index("discard-system-teardown-recovery") < io.actions.index(
        "teardown-system"
    )
    assert io.actions[-1] == "teardown-system"
    adapter.close()


@pytest.mark.anyio
async def test_system_teardown_discard_refusal_leaves_the_host_untouched() -> None:
    io = _FakeIO(_metadata("target-defined"))
    io.discard_error = ValueError("foreign definition")
    adapter = _adapter(io)

    with pytest.raises(ValueError, match="foreign definition"):
        await adapter.execute_system_teardown(
            _system_teardown_request(),
            _context(AuthorityOperation.TEARDOWN),
            _TEARDOWN_RESERVATION,
        )

    assert "teardown-system" not in io.actions
    adapter.close()


async def test_fresh_system_teardown_reaches_no_power_seam() -> None:
    io = _FakeIO()
    io.recovery_absent = True
    adapter = _adapter(io)

    result = await adapter.execute_system_teardown(
        _system_teardown_request(), _context(AuthorityOperation.TEARDOWN), _TEARDOWN_RESERVATION
    )

    assert result.complete
    assert io.actions == [
        "begin-system-teardown",
        "system-teardown-recovery-absence",
        "teardown-system",
    ]
    adapter.close()


async def test_system_teardown_cancellation_waits_for_host_completion_and_releases_lease() -> None:
    scope = LocalOperationLeaseScope()
    entered = threading.Event()
    release = threading.Event()
    release_expired = threading.Event()

    class BlockingTeardownIO(_FakeIO):
        def teardown_system(
            self, intent: LocalSystemTeardownIntentV1, authority: OpaqueProviderRef
        ) -> AuthoritySystemTeardownFacts:
            assert scope.resolve(authority).binding == intent.binding
            entered.set()
            if not release.wait(timeout=5):
                release_expired.set()
            return super().teardown_system(intent, authority)

    io = BlockingTeardownIO()
    io.reopen_error = FileNotFoundError("no recovery point")
    io.recovery_absent = True
    ports = LocalLibvirtExternalBoot(cast(LocalExternalBootIO, io))
    adapter = LocalExternalBootAuthorityAdapter(ports, scope)
    request = _system_teardown_request()
    context = _context(AuthorityOperation.TEARDOWN)
    authority = adapter_module._authority_ref(request)
    task = asyncio.create_task(
        adapter.execute_system_teardown(request, context, _TEARDOWN_RESERVATION)
    )
    try:
        assert await asyncio.to_thread(entered.wait, 2), "provider operation did not start"

        task.cancel()
        await asyncio.sleep(0)
        try:
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(RuntimeError, match="not active"):
            scope.resolve(authority)
        assert "teardown-system" in io.actions
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        adapter.close()
    assert not release_expired.is_set(), "provider operation release expired"


@pytest.mark.anyio
async def test_system_teardown_rejects_nonmatching_mutation_context_before_provider_call() -> None:
    io = _FakeIO()
    adapter = _adapter(io)
    request = _system_teardown_request()
    context = _context(AuthorityOperation.TEARDOWN, operation_identity="other-operation")

    with pytest.raises(AuthorityServiceError, match="provider_conflict"):
        await adapter.execute_system_teardown(request, context, _TEARDOWN_RESERVATION)

    assert io.actions == []
    adapter.close()


@pytest.mark.anyio
async def test_system_teardown_rejects_malformed_reservation_before_provider_call() -> None:
    io = _FakeIO()
    adapter = _adapter(io)
    malformed = AuthorityTeardownReservationV1.model_construct(
        disposition="ready",
        store_identity=OpaqueProviderRef(ref="stores/private"),
        owner_key=OpaqueProviderRef(ref="owners/private"),
        reserved_bytes=0,
    )

    with pytest.raises(AuthorityServiceError, match="provider_conflict"):
        await adapter.execute_system_teardown(
            _system_teardown_request(),
            _context(AuthorityOperation.TEARDOWN),
            malformed,
        )

    assert io.actions == []
    adapter.close()


@pytest.mark.anyio
async def test_system_teardown_revalidates_provider_facts_before_destruction() -> None:
    class MalformedFactsIO(_FakeIO):
        def begin_system_teardown(
            self, intent: LocalSystemTeardownIntentV1, authority: OpaqueProviderRef
        ) -> AuthoritySystemTeardownFacts:
            valid = super().begin_system_teardown(intent, authority)
            return valid.model_copy(update={"reservation": None})

    io = MalformedFactsIO()
    adapter = _adapter(io)

    with pytest.raises(AuthorityServiceError, match="provider_conflict"):
        await adapter.execute_system_teardown(
            _system_teardown_request(),
            _context(AuthorityOperation.TEARDOWN),
            _TEARDOWN_RESERVATION,
        )

    assert io.actions == ["begin-system-teardown"]
    adapter.close()


@pytest.mark.anyio
async def test_system_teardown_observation_calls_only_read_only_provider_seam() -> None:
    io = _FakeIO()
    io.recovery_absent = True
    adapter = _adapter(io)
    request = _system_teardown_request()
    context = _context(AuthorityOperation.TEARDOWN)

    result = await adapter.observe_system_teardown(request, context)

    assert result.complete
    assert io.actions == ["observe-system-teardown"]
    adapter.close()


@pytest.mark.anyio
async def test_cancellation_waits_for_scoped_provider_completion() -> None:
    scope = LocalOperationLeaseScope()
    adapter = LocalExternalBootAuthorityAdapter(
        LocalLibvirtExternalBoot(cast(LocalExternalBootIO, _FakeIO())), scope
    )
    entered = threading.Event()
    release = threading.Event()
    release_expired = threading.Event()
    request = _request()
    authority = adapter_module._authority_ref(request)

    def operation() -> None:
        assert scope.resolve(authority).binding == _BINDING
        entered.set()
        if not release.wait(timeout=5):
            release_expired.set()

    task = asyncio.create_task(adapter._offload(request, operation))
    try:
        assert await asyncio.to_thread(entered.wait, 2), "provider operation did not start"
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(RuntimeError, match="not active"):
            scope.resolve(authority)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        adapter.close()
    assert not release_expired.is_set(), "provider operation release expired"


@pytest.mark.anyio
async def test_repeated_cancellation_waits_for_scoped_provider_completion() -> None:
    scope = LocalOperationLeaseScope()
    adapter = LocalExternalBootAuthorityAdapter(
        LocalLibvirtExternalBoot(cast(LocalExternalBootIO, _FakeIO())), scope
    )
    entered = threading.Event()
    release = threading.Event()
    release_expired = threading.Event()
    request = _request()

    def operation() -> None:
        entered.set()
        if not release.wait(timeout=5):
            release_expired.set()

    task = asyncio.create_task(adapter._offload(request, operation))
    try:
        assert await asyncio.to_thread(entered.wait, 2), "provider operation did not start"
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelling() == 2
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        adapter.close()
    assert not release_expired.is_set(), "provider operation release expired"


@pytest.mark.anyio
async def test_close_does_not_wait_for_running_provider_call() -> None:
    adapter = _adapter(_FakeIO())
    entered = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    release_expired = threading.Event()

    def close() -> None:
        adapter.close()
        closed.set()

    def operation() -> None:
        entered.set()
        if not release.wait(timeout=5):
            release_expired.set()

    task = asyncio.create_task(adapter._offload(_request(), operation))
    closer = threading.Thread(target=close)
    try:
        assert await asyncio.to_thread(entered.wait, 2), "provider operation did not start"
        closer.start()
        assert await asyncio.to_thread(closed.wait, 2), "shutdown waited for live provider IO"
        assert not task.done()
        with pytest.raises(RuntimeError, match="capacity is unavailable"):
            await adapter._offload(_request(), lambda: None)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        if closer.ident is not None:
            await asyncio.to_thread(closer.join, 2)
            assert not closer.is_alive(), "adapter closer did not finish"
        adapter.close()
    await task
    assert not release_expired.is_set(), "provider operation release expired"


def test_event_loop_shutdown_waits_for_scoped_provider_completion() -> None:
    scope = LocalOperationLeaseScope()
    adapter = LocalExternalBootAuthorityAdapter(
        LocalLibvirtExternalBoot(cast(LocalExternalBootIO, _FakeIO())), scope
    )
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    release_expired = threading.Event()
    shutdown_cancelled = threading.Event()
    shutdown_peers: list[asyncio.Task[None]] = []
    request = _request()
    completed_before_shutdown: list[bool] = []
    completed_at_scope_exit: list[bool] = []

    def blocked() -> None:
        entered.set()
        if not release.wait(timeout=5):
            release_expired.set()
        finished.set()

    async def release_on_shutdown(ready: asyncio.Event) -> None:
        ready.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            shutdown_cancelled.set()
            await asyncio.sleep(0.05)
            raise
        finally:
            completed_before_shutdown.append(finished.is_set())
            release.set()

    async def owning_scope() -> None:
        try:
            await adapter._offload(request, blocked)
        finally:
            completed_at_scope_exit.append(finished.is_set())

    async def abandon_task() -> None:
        task = asyncio.create_task(owning_scope())
        try:
            assert await asyncio.to_thread(entered.wait, 2), "provider operation did not start"
            ready = asyncio.Event()
            shutdown_peers.append(asyncio.create_task(release_on_shutdown(ready)))
            try:
                await asyncio.wait_for(ready.wait(), timeout=2)
            except TimeoutError:
                pytest.fail("shutdown release peer did not become ready within two seconds")
        except BaseException:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            raise

    try:
        asyncio.run(abandon_task())
        assert shutdown_cancelled.is_set()
        assert len(shutdown_peers) == 1 and shutdown_peers[0].cancelled()
        assert completed_before_shutdown == [False]
        assert completed_at_scope_exit == [True]
        assert finished.is_set()
        assert not release_expired.is_set(), "provider operation release expired"
    finally:
        release.set()
        adapter.close()


def _request(
    *,
    purpose: str = "activate",
    operation: AuthorityOperation = AuthorityOperation.ACTIVATE,
    generation: int = 7,
    expected_source: str = SOURCE_IDENTITY,
    intended_target: str = TARGET_IDENTITY,
    plan_identity: str = PLAN_IDENTITY,
    recovery_objects: tuple[RecoveryObjectBindingV1, ...] = (),
) -> AuthorityMutationRequestV1:
    return AuthorityMutationRequestV1(
        authority_id=AUTHORITY_ID,
        generation=generation,
        system_id=SYSTEM_ID,
        activation_id=ACTIVATION_ID,
        run_id=RUN_ID,
        plan_identity=plan_identity,
        purpose=cast(Literal["activate"], purpose),
        operation=operation,
        provider_kind="local-libvirt",
        authority_instance="local-authority",
        operation_identity="op-1",
        operation_digest="sha256:" + "9" * 64,
        attempt_id=ATTEMPT_ID,
        expected_source_identity=expected_source,
        intended_target_identity=intended_target,
        recovery_objects=recovery_objects,
    )


def _system_teardown_request(*, generation: int = 7) -> AuthorityTeardownMutationRequestV1:
    return AuthorityTeardownMutationRequestV1(
        authority_id=AUTHORITY_ID,
        generation=generation,
        system_id=SYSTEM_ID,
        activation_id=ACTIVATION_ID,
        run_id=RUN_ID,
        plan_identity=PLAN_IDENTITY,
        purpose="teardown",
        operation=AuthorityOperation.TEARDOWN,
        provider_kind="local-libvirt",
        authority_instance="local-authority",
        operation_identity="op-1",
        operation_digest="sha256:" + "9" * 64,
        attempt_id=ATTEMPT_ID,
    )


def _context(
    operation: AuthorityOperation = AuthorityOperation.ACTIVATE,
    *,
    sequence: int = 4,
    generation: int = 7,
    operation_identity: str = "op-1",
) -> AuthorityCommitContextV1:
    """The context the service builds from the record it anchored for this request.

    Built through ``for_record`` rather than by hand, so a test can never present the adapter
    a context the service could not have produced.
    """
    record = JournalRecordV1(
        authority_id=AUTHORITY_ID,
        generation=generation,
        system_id=SYSTEM_ID,
        activation_id=ACTIVATION_ID,
        run_id=RUN_ID,
        plan_identity=PLAN_IDENTITY,
        purpose=cast(Literal["activate"], _PURPOSE_FOR[operation]),
        operation=operation,
        provider_kind="local-libvirt",
        authority_instance="local-authority",
        operation_identity=operation_identity,
        operation_digest="sha256:" + "9" * 64,
        sequence=sequence,
        previous_digest="sha256:" + "0" * 64,
        phase=JournalPhase.MUTATION_STARTED,
        attempt_id=ATTEMPT_ID,
        expected_source_identity=SOURCE_IDENTITY,
        intended_target_identity=TARGET_IDENTITY,
        recovery_objects=(),
    )
    return AuthorityCommitContextV1.for_record(record)


def _recovery_context(
    phase: JournalPhase = JournalPhase.MUTATION_STARTED,
) -> AuthorityRecoveryObservationContextV1:
    record = JournalRecordV1(
        authority_id=AUTHORITY_ID,
        generation=7,
        system_id=SYSTEM_ID,
        activation_id=ACTIVATION_ID,
        run_id=RUN_ID,
        plan_identity=PLAN_IDENTITY,
        purpose="teardown",
        operation=AuthorityOperation.TEARDOWN,
        provider_kind="local-libvirt",
        authority_instance="local-authority",
        operation_identity="op-1",
        operation_digest="sha256:" + "9" * 64,
        sequence=4,
        previous_digest="sha256:" + "0" * 64,
        phase=phase,
        attempt_id=ATTEMPT_ID,
        expected_source_identity=SOURCE_IDENTITY,
        intended_target_identity=TARGET_IDENTITY,
        recovery_objects=(_owned_object(),),
    )
    return AuthorityRecoveryObservationContextV1.for_record(record)


_PURPOSE_FOR: dict[AuthorityOperation, str] = {
    AuthorityOperation.MATERIALIZE: "activate",
    AuthorityOperation.PREPARE: "activate",
    AuthorityOperation.ACTIVATE: "activate",
    AuthorityOperation.DEADLINE: "activate",
    AuthorityOperation.FAIL: "activate",
    AuthorityOperation.RECOVER: "recover",
    AuthorityOperation.RECOVERY_ATTEMPT: "recover",
    AuthorityOperation.RESOLVE_CONFLICT: "resolve-conflict",
    AuthorityOperation.RELEASE: "release",
    AuthorityOperation.CLEANUP: "release",
    AuthorityOperation.TEARDOWN: "teardown",
}

_ORDINARY_OPERATIONS = tuple(
    operation
    for operation in AuthorityOperation
    if operation not in {AuthorityOperation.MATERIALIZE, AuthorityOperation.PREPARE}
)


def _point(metadata: LocalRecoveryMetadataV1) -> RecoveryPoint:
    """The recovery point the coordinator rebuilds from the durable record."""
    return RecoveryPoint(
        binding=metadata.binding,
        plan_identity=metadata.plan_identity,
        materialization_identity=metadata.materialization_identity,
        recovery_ref=_RECOVERY_REF,
        source_state=metadata.source_state,
        target_state=metadata.target_state,
    )


def _owned_object() -> RecoveryObjectBindingV1:
    return RecoveryObjectBindingV1(
        system_id=SYSTEM_ID, activation_id=ACTIVATION_ID, reference=_RECOVERY_REF.ref
    )


def _foreign_object() -> RecoveryObjectBindingV1:
    return RecoveryObjectBindingV1(
        system_id=SYSTEM_ID,
        activation_id=ACTIVATION_ID,
        reference="local-recovery-v1/other/unproven",
    )


def _observed(
    definition: str | None, modules: ComponentState | None, active: bool | None = False
) -> LocalObservedState:
    return LocalObservedState(definition=definition, modules=modules, active=active)


# --------------------------------------------------------------------------------------
# AC 1 - the adapter satisfies the authority seam
# --------------------------------------------------------------------------------------


def test_adapter_satisfies_the_authority_mutation_adapter_protocol() -> None:
    instance: AuthorityMutationAdapter = _adapter(_FakeIO())

    assert instance is not None


# --------------------------------------------------------------------------------------
# AC 2 - commit-point legality, checked before any provider call
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "purpose", ["activate", "recover", "resolve-conflict", "release", "teardown"]
)
@pytest.mark.parametrize("operation", _ORDINARY_OPERATIONS)
async def test_commit_refuses_every_illegal_purpose_operation_pair(
    purpose: str, operation: AuthorityOperation
) -> None:
    if operation_is_permitted(purpose, operation):
        pytest.skip("legal pair is covered by the accepted-commit-point tests")
    io = _FakeIO()
    legal = next(
        candidate
        for candidate in _ORDINARY_OPERATIONS
        if operation_is_permitted(purpose, candidate)
    )
    request = _request(purpose=purpose, operation=legal)

    with pytest.raises(AuthorityServiceError) as caught:
        await _adapter(io).commit(request, _context(operation))

    assert caught.value.category == "provider_conflict"
    assert io.actions == []


async def test_a_commit_point_that_is_not_an_operation_cannot_reach_the_adapter() -> None:
    """The ground this used to cover moved down a layer when the seam stopped taking a str.

    It used to pass ``"rm -rf /"`` as the commit point and assert the adapter refused it.
    ``AuthorityCommitContextV1.commit_point`` is an ``AuthorityOperation``, so a closed model
    cannot carry a non-member and the adapter can no longer be handed one. The check is now
    at construction, which is where it belongs, and it still fails closed.
    """
    values = _context().model_dump(mode="json", by_alias=True)

    with pytest.raises(ValidationError):
        AuthorityCommitContextV1.model_validate(values | {"commit_point": "rm -rf /"})


class _PreparationPorts:
    def __init__(self, receipt: ExternalBootPreparationObservation) -> None:
        self.receipt = receipt
        self.executions = 0

    def execute_preparation(self, request: object) -> ExternalBootPreparationObservation:
        self.executions += 1
        return self.receipt

    def observe_preparation(self, request: object) -> ExternalBootPreparationObservation:
        return self.receipt


def _preparation_request() -> AuthorityPreparationMutationRequestV1:
    plan = external_boot_plan(SYSTEM_ID, RUN_ID)
    return AuthorityPreparationMutationRequestV1(
        authority_id=AUTHORITY_ID,
        generation=7,
        system_id=SYSTEM_ID,
        activation_id=ACTIVATION_ID,
        run_id=RUN_ID,
        plan_identity=plan.identity,
        purpose="activate",
        operation="materialize",
        provider_kind="local-libvirt",
        authority_instance="local-authority",
        operation_identity="prep-op",
        operation_digest="sha256:" + "9" * 64,
        attempt_id=ATTEMPT_ID,
        expected_source_identity=SOURCE_IDENTITY,
        intended_target_identity=TARGET_IDENTITY,
        recovery_objects=(),
        plan=plan,
    )


async def test_missing_preparation_receipt_is_observed_as_absent() -> None:
    request = _preparation_request()
    receipt = ExternalBootPreparationObservation(
        state="absent",
        binding=_BINDING,
        plan_identity=request.plan_identity,
        authority=OpaqueProviderRef(ref=f"authority/{AUTHORITY_ID}/7/{ATTEMPT_ID}"),
        operation_identity=request.operation_identity,
    )
    ports = _PreparationPorts(receipt)
    adapter = LocalExternalBootAuthorityAdapter(cast(LocalLibvirtExternalBoot, ports))
    observed = await adapter.observe(request)
    assert (observed.category, observed.composite_state) == ("absent", receipt.identity)
    assert ports.executions == 0


async def test_preparation_commit_returns_journal_bound_durable_receipt() -> None:
    request = _preparation_request()
    receipt = ExternalBootPreparationObservation(
        state="materialized",
        binding=_BINDING,
        plan_identity=request.plan_identity,
        authority=OpaqueProviderRef(ref=f"authority/{AUTHORITY_ID}/7/{ATTEMPT_ID}"),
        operation_identity=request.operation_identity,
        materialization=external_boot_materialization(request.plan),
    )
    ports = _PreparationPorts(receipt)
    adapter = LocalExternalBootAuthorityAdapter(cast(LocalLibvirtExternalBoot, ports))
    record = JournalRecordV1(
        **request.model_dump(mode="python", by_alias=True, exclude={"plan"}),
        sequence=4,
        previous_digest="sha256:" + "0" * 64,
        phase=JournalPhase.MUTATION_STARTED,
    )

    observed = await adapter.commit(request, AuthorityCommitContextV1.for_record(record))

    assert ports.executions == 1
    assert (observed.category, observed.composite_state) == ("target", receipt.identity)
    assert await adapter.preparation_receipt(request) == receipt


# --------------------------------------------------------------------------------------
# AC 3 - only named local commit points; no generic power call, no XML synthesis
# --------------------------------------------------------------------------------------


def test_adapter_module_names_no_generic_power_operation_or_domain_xml() -> None:
    source = Path(inspect.getfile(adapter_module)).read_text()
    tree = ast.parse(source)

    # Closing the owned ThreadPoolExecutor is not a provider power operation.
    attributes = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and ast.unparse(node) != "self._executor.shutdown"
    }
    called = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }

    reachable = attributes | called | imported
    for forbidden in _FORBIDDEN_NAMES:
        assert forbidden not in reachable, forbidden


async def test_accepted_commit_points_drive_named_local_primitives() -> None:
    io = _FakeIO(_metadata("pre-stop-intent"))

    await _adapter(io).commit(_request(), _context(AuthorityOperation.ACTIVATE))

    assert "activate-modules" in io.actions
    assert "define-target" in io.actions


async def test_unrelated_local_configuration_error_maps_provider_conflict(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class MismatchedHostIO(_FakeIO):
        def activate_modules(self, metadata: LocalRecoveryMetadataV1) -> None:
            del metadata
            raise CategorizedError(
                "local external-boot authority boot window differs; align server and host settings",
                category=ErrorCategory.CONFIGURATION_ERROR,
                terminal=True,
            )

    io = MismatchedHostIO(_metadata("pre-stop-intent"))
    with pytest.raises(AuthorityServiceError) as caught:
        await _adapter(io).commit(_request(), _context(AuthorityOperation.ACTIVATE))

    assert caught.value.category == "provider_conflict"
    assert "align server and host settings" in caplog.text
    assert "define-target" not in io.actions


def _refusal_details(**sizes: int) -> dict[str, object]:
    return {
        "target": "system",
        "directory": "/usr/lib/debug",
        "vmlinux_bytes": 3,
        "free_bytes": 1,
        "headroom_bytes": 2,
        **sizes,
    }


async def test_guest_free_space_refusal_maps_to_install_failure_with_its_sizes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class FullGuestIO(_FakeIO):
        def activate_modules(self, metadata: LocalRecoveryMetadataV1) -> None:
            del metadata
            raise GuestFreeSpaceRefusal(
                "the guest filesystem is full",
                category=ErrorCategory.INSTALL_FAILURE,
                details=_refusal_details(),
            )

    io = FullGuestIO(_metadata("pre-stop-intent"))
    with pytest.raises(AuthorityServiceError) as caught:
        await _adapter(io).commit(_request(), _context(AuthorityOperation.ACTIVATE))

    assert caught.value.category == "install_failure"
    assert caught.value.install_refusal == AuthorityInstallRefusalV1(
        vmlinux_bytes=3, free_bytes=1, headroom_bytes=2
    )
    assert "the guest filesystem is full" in caplog.text
    assert "define-target" not in io.actions


async def test_guest_free_space_refusal_with_unbounded_sizes_stays_provider_conflict() -> None:
    class ImplausibleGuestIO(_FakeIO):
        def activate_modules(self, metadata: LocalRecoveryMetadataV1) -> None:
            del metadata
            raise GuestFreeSpaceRefusal(
                "the guest filesystem is full",
                category=ErrorCategory.INSTALL_FAILURE,
                details=_refusal_details(free_bytes=2**64, vmlinux_bytes=2**63),
            )

    with pytest.raises(AuthorityServiceError) as caught:
        await _adapter(ImplausibleGuestIO(_metadata("pre-stop-intent"))).commit(
            _request(), _context(AuthorityOperation.ACTIVATE)
        )

    assert caught.value.category == "provider_conflict"
    assert caught.value.install_refusal is None


async def test_sizeless_install_failure_stays_provider_conflict() -> None:
    """The refusal for untrustworthy guest statistics names no sizes, so it stays generic."""

    class UntrustworthyGuestIO(_FakeIO):
        def activate_modules(self, metadata: LocalRecoveryMetadataV1) -> None:
            del metadata
            raise CategorizedError(
                "the guest filesystem statistics cannot be trusted",
                category=ErrorCategory.INSTALL_FAILURE,
                details={"target": "system", "directory": "/usr/lib/debug"},
            )

    with pytest.raises(AuthorityServiceError) as caught:
        await _adapter(UntrustworthyGuestIO(_metadata("pre-stop-intent"))).commit(
            _request(), _context(AuthorityOperation.ACTIVATE)
        )

    assert caught.value.category == "provider_conflict"


async def test_local_timing_refusal_maps_to_service_configuration_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class MismatchedHostIO(_FakeIO):
        def activate_modules(self, metadata: LocalRecoveryMetadataV1) -> None:
            del metadata
            raise LocalExternalBootTimingConfigurationError("host-only timing diagnostic")

    io = MismatchedHostIO(_metadata("pre-stop-intent"))
    with pytest.raises(AuthorityServiceError) as caught:
        await _adapter(io).commit(_request(), _context(AuthorityOperation.ACTIVATE))

    assert caught.value.category == "configuration_error"
    assert "host-only timing diagnostic" in caplog.text
    assert "define-target" not in io.actions


async def test_recover_drives_the_named_recovery_primitives() -> None:
    io = _FakeIO(_metadata("target-defined"))
    request = _request(purpose="recover", operation=AuthorityOperation.RECOVER)

    await _adapter(io).commit(request, _context(AuthorityOperation.RECOVER))

    assert "recover-modules" in io.actions
    assert "define-source" in io.actions
    assert "restore-power" in io.actions


def _resolution_request(composite: str) -> AuthorityConflictResolutionRequestV1:
    base = _request(purpose="resolve-conflict", operation=AuthorityOperation.RESOLVE_CONFLICT)
    return AuthorityConflictResolutionRequestV1.model_validate(
        {**base.model_dump(mode="python", by_alias=True), "expected_observed_composite": composite}
    )


async def test_resolve_conflict_restores_from_the_acknowledged_observation() -> None:
    third = _observed("sha256:" + "7" * 64, SOURCE_MODULES)
    io = _FakeIO(_metadata("target-defined"), observed=third)
    adapter = _adapter(io)
    acknowledged = (
        await adapter.observe(_resolution_request("sha256:" + "0" * 64))
    ).composite_state
    request = _resolution_request(acknowledged)

    await adapter.commit(request, _context(AuthorityOperation.RESOLVE_CONFLICT))

    assert io.acknowledged == third
    assert "define-source" in io.actions
    assert "restore-power" in io.actions


@pytest.mark.parametrize(
    "observed",
    [_observed(None, SOURCE_MODULES), _observed(SOURCE_IDENTITY, None)],
    ids=["unreadable-definition", "unreadable-modules"],
)
async def test_resolve_conflict_refuses_an_unreadable_state(observed: LocalObservedState) -> None:
    io = _FakeIO(_metadata("target-defined"), observed=observed)
    adapter = _adapter(io)
    composite = (await adapter.observe(_resolution_request("sha256:" + "0" * 64))).composite_state

    with pytest.raises(AuthorityServiceError) as caught:
        await adapter.commit(
            _resolution_request(composite), _context(AuthorityOperation.RESOLVE_CONFLICT)
        )

    assert caught.value.category == "provider_conflict"
    assert "recover-modules" not in io.actions


async def test_resolve_conflict_refuses_a_state_other_than_the_acknowledged_one() -> None:
    io = _FakeIO(
        _metadata("target-defined"), observed=_observed("sha256:" + "7" * 64, SOURCE_MODULES)
    )

    with pytest.raises(AuthorityServiceError) as caught:
        await _adapter(io).commit(
            _resolution_request("sha256:" + "0" * 64),
            _context(AuthorityOperation.RESOLVE_CONFLICT),
        )

    assert caught.value.category == "provider_conflict"
    assert not {"recover-modules", "define-source", "restore-power"} & set(io.actions)


async def test_bookkeeping_operations_mutate_nothing() -> None:
    io = _FakeIO(_metadata("target-defined"))
    request = _request(purpose="recover", operation=AuthorityOperation.DEADLINE)

    await _adapter(io).commit(request, _context(AuthorityOperation.DEADLINE))

    mutating = {"activate-modules", "define-target", "recover-modules", "cleanup"}
    assert mutating.isdisjoint(io.actions)


# --------------------------------------------------------------------------------------
# AC 4 - categories derived from a real read of source and target state
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("definition", "modules", "expected"),
    [
        (SOURCE_IDENTITY, SOURCE_MODULES, "source"),
        (TARGET_IDENTITY, TARGET_MODULES, "target"),
        (TARGET_IDENTITY, SOURCE_MODULES, "mixed"),
        (SOURCE_IDENTITY, TARGET_MODULES, "mixed"),
        (None, SOURCE_MODULES, "unreadable"),
        (SOURCE_IDENTITY, None, "unreadable"),
        ("sha256:" + "f" * 64, SOURCE_MODULES, "conflict"),
        (SOURCE_IDENTITY, PresentComponentState(manifest="sha256:" + "e" * 64), "conflict"),
    ],
)
async def test_observe_classifies_every_source_target_category(
    definition: str | None, modules: ComponentState | None, expected: str
) -> None:
    io = _FakeIO(observed=_observed(definition, modules))

    observation = await _adapter(io).observe(_request())

    assert observation.category == expected
    assert "observe-state" in io.actions


async def test_running_read_uses_matching_recovery_point_without_mutation() -> None:
    io = _FakeIO(metadata=_metadata("target-defined"))
    adapter = _adapter(io)
    try:
        observed = await adapter.observe_running(_request())
        assert observed.cmdline == b"root=UUID=x"
        assert "observe-running" in io.actions
        assert all(
            action in {"observe-running", "reopen"} or action.startswith("open:")
            for action in io.actions
        )
    finally:
        adapter.close()


async def test_running_read_refuses_mismatched_source_before_guest_access() -> None:
    io = _FakeIO()
    adapter = _adapter(io)
    try:
        with pytest.raises(AuthorityServiceError, match="provider_conflict"):
            await adapter.observe_running(_request(expected_source="sha256:" + "f" * 64))
        assert "observe-running" not in io.actions
    finally:
        adapter.close()


async def test_composite_state_moves_when_either_observed_identity_moves() -> None:
    baseline = await _adapter(_FakeIO(observed=_observed(SOURCE_IDENTITY, SOURCE_MODULES))).observe(
        _request()
    )
    moved_definition = await _adapter(
        _FakeIO(observed=_observed(TARGET_IDENTITY, SOURCE_MODULES))
    ).observe(_request())
    moved_modules = await _adapter(
        _FakeIO(observed=_observed(SOURCE_IDENTITY, TARGET_MODULES))
    ).observe(_request())

    digests = {
        baseline.composite_state,
        moved_definition.composite_state,
        moved_modules.composite_state,
    }
    assert len(digests) == 3


async def test_unreadable_provider_read_is_a_category_not_an_exception() -> None:
    io = _FakeIO(observe_fault=True)

    observation = await _adapter(io).observe(_request())

    assert observation.category == "unreadable"


# --------------------------------------------------------------------------------------
# AC 5 - exact identity comparison, never a silent overwrite
# --------------------------------------------------------------------------------------


async def test_commit_refuses_a_mismatched_expected_source_identity() -> None:
    io = _FakeIO()
    request = _request(expected_source="sha256:" + "f" * 64)

    with pytest.raises(AuthorityServiceError) as caught:
        await _adapter(io).commit(request, _context(AuthorityOperation.ACTIVATE))

    assert caught.value.category == "provider_conflict"
    assert "activate-modules" not in io.actions


async def test_commit_refuses_a_mismatched_intended_target_identity() -> None:
    io = _FakeIO()
    request = _request(intended_target="sha256:" + "f" * 64)

    with pytest.raises(AuthorityServiceError) as caught:
        await _adapter(io).commit(request, _context(AuthorityOperation.ACTIVATE))

    assert caught.value.category == "provider_conflict"
    assert "activate-modules" not in io.actions


async def test_observe_reports_conflict_for_a_mismatched_identity() -> None:
    io = _FakeIO()

    observation = await _adapter(io).observe(_request(expected_source="sha256:" + "f" * 64))

    assert observation.category == "conflict"


async def test_commit_refuses_a_mismatched_plan_identity() -> None:
    io = _FakeIO()

    with pytest.raises(AuthorityServiceError):
        await _adapter(io).commit(
            _request(plan_identity="sha256:" + "f" * 64), _context(AuthorityOperation.ACTIVATE)
        )

    assert "activate-modules" not in io.actions


# --------------------------------------------------------------------------------------
# AC 6 - stable recovery-object ownership and quarantine
# --------------------------------------------------------------------------------------


async def test_owned_recovery_objects_keep_ownership_across_observe_and_commit() -> None:
    io = _FakeIO()
    request = _request(recovery_objects=(_owned_object(),))

    observed = await _adapter(io).observe(request)
    committed = await _adapter(io).commit(request, _context(AuthorityOperation.ACTIVATE))

    assert observed.category == "source"
    assert committed.category in {"source", "target", "mixed"}


async def test_unproven_recovery_object_is_quarantined_not_reused_or_deleted() -> None:
    io = _FakeIO()
    request = _request(recovery_objects=(_foreign_object(),))

    observation = await _adapter(io).observe(request)
    with pytest.raises(AuthorityServiceError) as caught:
        await _adapter(io).commit(request, _context(AuthorityOperation.ACTIVATE))

    assert observation.category == "conflict"
    assert caught.value.category == "provider_conflict"
    assert "activate-modules" not in io.actions
    assert "cleanup" not in io.actions
    assert "finalize" not in io.actions


# --------------------------------------------------------------------------------------
# AC 7 - no protocol-reachable URI, path, command, XML, or credential
# --------------------------------------------------------------------------------------


def test_construction_takes_only_the_coordinator_and_local_lease_scope() -> None:
    parameters = list(inspect.signature(LocalExternalBootAuthorityAdapter.__init__).parameters)

    assert parameters == ["self", "ports", "lease_scope"]


def test_no_request_field_can_select_a_host_resource() -> None:
    hostile = _request(
        expected_source="../../etc/shadow",
        intended_target="qemu+ssh://operator@vmhost/system",
    )

    assert hostile.expected_source_identity == "../../etc/shadow"
    assert hostile.intended_target_identity == "qemu+ssh://operator@vmhost/system"
    # Identities are only ever compared, never opened, joined, or executed. The single
    # provider reference the adapter derives is closed against traversal and transport.
    with pytest.raises(ValueError, match="opaque"):
        OpaqueProviderRef(ref="../../etc/shadow")
    with pytest.raises(ValueError, match="opaque"):
        OpaqueProviderRef(ref="qemu+ssh://operator@vmhost/system")


async def test_hostile_identity_input_is_refused_without_touching_the_provider() -> None:
    io = _FakeIO()
    hostile = _request(expected_source="/etc/shadow")

    with pytest.raises(AuthorityServiceError):
        await _adapter(io).commit(hostile, _context(AuthorityOperation.ACTIVATE))

    assert "activate-modules" not in io.actions


# --------------------------------------------------------------------------------------
# AC 8 - bounded categories carrying no provider output
# --------------------------------------------------------------------------------------


async def test_provider_failure_becomes_a_bounded_category_without_provider_output() -> None:
    io = _FakeIO(reopen_fault=True)

    with pytest.raises(AuthorityServiceError) as caught:
        await _adapter(io).commit(_request(), _context(AuthorityOperation.ACTIVATE))

    assert caught.value.category == "provider_conflict"
    rendered = f"{caught.value!r} {caught.value.args}"
    for leaked in ("libguestfs", "libvirt", "/var/lib/kdive", "secret.key", "qemu+ssh"):
        assert leaked not in rendered, leaked


async def test_unreadable_observation_carries_no_provider_output() -> None:
    io = _FakeIO(observe_fault=True)

    observation = await _adapter(io).observe(_request())

    rendered = observation.model_dump_json()
    for leaked in ("libvirt", "operator", "vmhost", "qemu+ssh"):
        assert leaked not in rendered, leaked


async def test_every_error_category_is_one_of_the_four_bounded_values() -> None:
    io = _FakeIO(reopen_fault=True)
    bounded = {"unauthenticated", "superseded", "journal_conflict", "provider_conflict"}

    with pytest.raises(AuthorityServiceError) as caught:
        await _adapter(io).commit(_request(), _context(AuthorityOperation.ACTIVATE))

    assert caught.value.category in bounded


# --------------------------------------------------------------------------------------
# AC 9 - stale generation and partial commit
# --------------------------------------------------------------------------------------


async def test_a_generation_behind_the_admitted_watermark_is_superseded() -> None:
    io = _FakeIO()
    instance = _adapter(io)
    await instance.commit(_request(generation=9), _context(AuthorityOperation.ACTIVATE))
    io.actions.clear()

    with pytest.raises(AuthorityServiceError) as caught:
        await instance.commit(_request(generation=8), _context(AuthorityOperation.ACTIVATE))

    assert caught.value.category == "superseded"
    assert io.actions == []


async def test_a_commit_interrupted_after_the_mutation_does_not_double_apply() -> None:
    """Interrupt between the two commit points of one activation, then retry.

    ``activate_modules`` has published the module tree and advanced the durable phase, but
    ``define_target`` fails before the operation is acknowledged. The retry must complete
    the activation without republishing the module tree.
    """
    io = _FakeIO(_metadata("pre-stop-intent"), define_target_faults=1)
    instance = _adapter(io)

    with pytest.raises(AuthorityServiceError) as caught:
        await instance.commit(_request(), _context(AuthorityOperation.ACTIVATE))
    interrupted = list(io.actions)
    io.actions.clear()
    await instance.commit(_request(), _context(AuthorityOperation.ACTIVATE))

    assert caught.value.category == "provider_conflict"
    assert interrupted.count("activate-modules") == 1
    assert io.metadata.phase == "target-defined"
    # The module tree is published once across both attempts, not once per attempt.
    assert "activate-modules" not in io.actions
    assert io.actions.count("define-target") == 1


async def test_a_completed_commit_replayed_does_not_repeat_either_commit_point() -> None:
    io = _FakeIO(_metadata("pre-stop-intent"))
    instance = _adapter(io)

    await instance.commit(_request(), _context(AuthorityOperation.ACTIVATE))
    io.actions.clear()
    await instance.commit(_request(), _context(AuthorityOperation.ACTIVATE))

    assert "activate-modules" not in io.actions
    assert "define-target" not in io.actions
    assert (await instance.observe(_request())).category == "source"


async def test_commit_refuses_a_commit_point_that_is_not_the_journalled_operation() -> None:
    """A legal-for-purpose commit point that disagrees with the request is refused.

    Otherwise the journal record — ADR-0584's evidence of what mutation may have
    happened — would name an operation the adapter classifies as non-mutating while a
    full provider recovery ran.
    """
    io = _FakeIO(_metadata("target-defined"))
    request = _request(purpose="recover", operation=AuthorityOperation.DEADLINE)

    with pytest.raises(AuthorityServiceError) as caught:
        await _adapter(io).commit(request, _context(AuthorityOperation.RECOVER))

    assert caught.value.category == "provider_conflict"
    assert io.actions == []


@pytest.mark.parametrize("operation", [AuthorityOperation.CLEANUP, AuthorityOperation.TEARDOWN])
async def test_a_deleting_commit_point_must_name_the_object_it_destroys(
    operation: AuthorityOperation,
) -> None:
    """An empty recovery-object set is not a proof of ownership.

    ADR-0584 permits deleting a recovery object only when the stable binding is proven, so
    an operation that destroys recovery evidence has to name what it destroys.
    """
    purpose = "release" if operation is AuthorityOperation.CLEANUP else "teardown"
    io = _FakeIO(_metadata("recovered"))
    unnamed = _request(purpose=purpose, operation=operation)

    with pytest.raises(AuthorityServiceError) as caught:
        await _adapter(io).commit(unnamed, _context(operation))

    assert caught.value.category == "provider_conflict"
    assert "cleanup" not in io.actions


@pytest.mark.parametrize("operation", [AuthorityOperation.CLEANUP, AuthorityOperation.TEARDOWN])
async def test_a_deleting_commit_point_drives_cleanup_when_ownership_is_named(
    operation: AuthorityOperation,
) -> None:
    purpose = "release" if operation is AuthorityOperation.CLEANUP else "teardown"
    io = _FakeIO(_metadata("recovered"))
    named = _request(purpose=purpose, operation=operation, recovery_objects=(_owned_object(),))

    await _adapter(io).commit(named, _context(operation))

    assert "cleanup" in io.actions
    assert io.tombstone is True


@pytest.mark.parametrize("partial", ["removed", "absent"])
async def test_teardown_aborts_partial_and_hands_terminal_absence_to_recovery(
    partial: Literal["removed", "absent"],
) -> None:
    io = _FakeIO()
    io.reopen_error = FileNotFoundError("intent.json")
    io.partial_abort_result = partial
    io.recovery_absent = True
    request = _request(
        purpose="teardown",
        operation=AuthorityOperation.TEARDOWN,
        recovery_objects=(_owned_object(),),
    )
    adapter = _adapter(io)

    committed = await adapter.commit(request, _context(AuthorityOperation.TEARDOWN))
    recovered = await adapter.observe_recovery(request, _recovery_context())

    assert committed.category == "absent"
    assert recovered == committed
    assert io.actions.count("abort-preparation") == 1
    assert io.actions.count("recovery-absence") == 2


async def test_restarted_recovery_proves_all_exact_storage_absent() -> None:
    io = _FakeIO()
    io.reopen_error = FileNotFoundError("intent.json")
    io.recovery_absent = True
    request = _request(
        purpose="teardown",
        operation=AuthorityOperation.TEARDOWN,
        recovery_objects=(_owned_object(),),
    )

    observed = await _adapter(io).observe_recovery(
        request, _recovery_context(JournalPhase.PROVIDER_RETURNED)
    )

    assert observed.category == "absent"
    assert "recovery-absence" in io.actions


async def test_restarted_recovery_refuses_present_activation_residue() -> None:
    io = _FakeIO()
    io.reopen_error = FileNotFoundError("intent.json")
    io.recovery_absent = False
    request = _request(
        purpose="teardown",
        operation=AuthorityOperation.TEARDOWN,
        recovery_objects=(_owned_object(),),
    )

    with pytest.raises(AuthorityServiceError) as caught:
        await _adapter(io).observe_recovery(request, _recovery_context())

    assert caught.value.category == "provider_conflict"


async def test_partial_abort_does_not_cache_absence_while_activation_residue_exists() -> None:
    io = _FakeIO()
    io.reopen_error = FileNotFoundError("intent.json")
    io.partial_abort_result = "removed"
    io.recovery_absent = False
    request = _request(
        purpose="teardown",
        operation=AuthorityOperation.TEARDOWN,
        recovery_objects=(_owned_object(),),
    )
    adapter = _adapter(io)

    with pytest.raises(AuthorityServiceError) as caught:
        await adapter.commit(request, _context(AuthorityOperation.TEARDOWN))

    assert caught.value.category == "provider_conflict"
    assert io.actions.count("recovery-absence") == 1


async def test_restarted_recovery_classifies_tombstone_before_absence_probe() -> None:
    io = _FakeIO(_metadata("recovered"))
    io.tombstone = True
    io.intent_present = False
    io.recovery_absent = False
    request = _request(
        purpose="teardown",
        operation=AuthorityOperation.TEARDOWN,
        recovery_objects=(_owned_object(),),
    )

    observed = await _adapter(io).observe_recovery(request, _recovery_context())

    assert observed.category == "absent"
    assert "recovery-absence" not in io.actions


def _error_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


async def test_absent_intent_after_accounted_cleanup_logs_no_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    io = _FakeIO(_metadata("recovered"))
    io.tombstone = True
    io.intent_present = False
    request = _request(
        purpose="teardown",
        operation=AuthorityOperation.TEARDOWN,
        recovery_objects=(_owned_object(),),
    )

    with caplog.at_level(logging.DEBUG):
        observed = await _adapter(io).observe_recovery(request, _recovery_context())

    assert observed.category == "absent"
    assert _error_records(caplog) == []


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ValueError("recovery intent is not canonical JSON"), id="malformed"),
        pytest.param(PermissionError("intent.json"), id="permission"),
        pytest.param(FileNotFoundError("preparation.json"), id="other-file-absent"),
    ],
)
async def test_unreadable_intent_after_cleanup_still_logs_error(
    caplog: pytest.LogCaptureFixture, error: BaseException
) -> None:
    io = _FakeIO(_metadata("recovered"))
    io.tombstone = True
    io.reopen_error = error
    request = _request(
        purpose="teardown",
        operation=AuthorityOperation.TEARDOWN,
        recovery_objects=(_owned_object(),),
    )

    with caplog.at_level(logging.DEBUG):
        observed = await _adapter(io).observe_recovery(request, _recovery_context())

    assert observed.category == "absent"
    messages = [record.getMessage() for record in _error_records(caplog)]
    assert "external-boot recovery point is unresolvable" in messages
    assert "external-boot provider state is unreadable" in messages


async def test_absent_intent_without_cleanup_evidence_still_logs_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    io = _FakeIO(_metadata("recovered"))
    io.intent_present = False
    io.recovery_absent = True
    request = _request(
        purpose="teardown",
        operation=AuthorityOperation.TEARDOWN,
        recovery_objects=(_owned_object(),),
    )

    with caplog.at_level(logging.DEBUG):
        await _adapter(io).observe_recovery(request, _recovery_context())

    messages = [record.getMessage() for record in _error_records(caplog)]
    assert "external-boot recovery point is unresolvable" in messages
    assert "external-boot provider state is unreadable" in messages


def test_only_the_intent_read_carries_the_typed_absence(tmp_path: Path) -> None:
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(RecoveryIntentAbsentError):
            RecoveryMetadataStore._read(fd)
        with pytest.raises(FileNotFoundError) as caught:
            RecoveryMetadataStore._read_preparation(fd)
        assert not isinstance(caught.value, RecoveryIntentAbsentError)
    finally:
        os.close(fd)


async def test_release_without_cleanup_mutates_nothing() -> None:
    io = _FakeIO(_metadata("recovered"))
    request = _request(purpose="release", operation=AuthorityOperation.RELEASE)

    await _adapter(io).commit(request, _context(AuthorityOperation.RELEASE))

    assert "cleanup" not in io.actions
    assert io.tombstone is False


async def test_the_admitted_watermark_is_bounded_across_many_activations() -> None:
    """The in-process watermark must not grow without limit.

    Evicting the oldest lane can only make this check under-reject, which the service's
    own journal watermark still catches; retaining every lane forever cannot be undone.
    """
    instance = _adapter(_FakeIO())
    overflow = adapter_module._MAX_ADMITTED_LANES + 25
    for _ in range(overflow):
        lane = _request().model_copy(update={"system_id": uuid4(), "activation_id": uuid4()})
        instance._require_admissible_generation(lane)

    assert len(instance._admitted) == adapter_module._MAX_ADMITTED_LANES


async def test_composite_state_is_bound_to_the_activation_it_observed() -> None:
    """Identical observed content on two activations must not mint the same token.

    ``recover_from_conflict`` refuses a recovery unless the acknowledged composite state
    equals the recorded conflict evidence, so the digest proves a *particular* activation
    was observed. Observed content alone cannot carry that: a plain source domain's boot
    identity derives only from the ``<os>`` kernel, initrd and cmdline, all absent and
    therefore constant fleet-wide.
    """
    observed = _observed(SOURCE_IDENTITY, SOURCE_MODULES)
    mine = _request()
    theirs = mine.model_copy(
        update={"system_id": uuid4(), "activation_id": uuid4(), "run_id": uuid4()}
    )

    digest = LocalExternalBootAuthorityAdapter._composite_state
    assert digest(mine, observed) != digest(theirs, observed)


async def test_an_unreadable_observation_is_still_bound_to_its_activation() -> None:
    """The all-None path carries no content, so binding is the only distinguisher."""
    blank = _observed(None, None, None)
    mine = _request()
    theirs = mine.model_copy(
        update={"system_id": uuid4(), "activation_id": uuid4(), "run_id": uuid4()}
    )

    digest = LocalExternalBootAuthorityAdapter._composite_state
    assert digest(mine, blank) != digest(theirs, blank)


async def test_composite_state_still_moves_with_the_plan_it_was_observed_under() -> None:
    observed = _observed(SOURCE_IDENTITY, SOURCE_MODULES)
    mine = _request()
    replanned = mine.model_copy(update={"plan_identity": "sha256:" + "f" * 64})

    digest = LocalExternalBootAuthorityAdapter._composite_state
    assert digest(mine, observed) != digest(replanned, observed)


async def test_the_recovery_record_must_match_the_whole_requested_binding() -> None:
    """A Run mismatch is refused at the seam that made the claim, not two layers below."""
    foreign_run = _metadata().model_copy(
        update={
            "binding": _BINDING.model_copy(
                update={"run_id": "00000000-0000-0000-0000-0000000000ee"}
            )
        }
    )
    io = _FakeIO(foreign_run)

    with pytest.raises(AuthorityServiceError) as caught:
        await _adapter(io).commit(_request(), _context(AuthorityOperation.ACTIVATE))

    assert caught.value.category == "provider_conflict"
    assert "activate-modules" not in io.actions


# --------------------------------------------------------------------------------------
# #2207 - the cleanup commit point finalizes the tombstone against the anchored record
# --------------------------------------------------------------------------------------


def _cleanup_takeover() -> AuthorityTakeoverRequestV1:
    return AuthorityTakeoverRequestV1(
        authority_id=AUTHORITY_ID,
        generation=7,
        system_id=SYSTEM_ID,
        activation_id=ACTIVATION_ID,
        run_id=RUN_ID,
        plan_identity=PLAN_IDENTITY,
        purpose="release",
        operation=AuthorityOperation.CLEANUP,
        provider_kind="local-libvirt",
        authority_instance="local-authority",
        operation_identity="cleanup-1",
        operation_digest="sha256:" + "9" * 64,
    )


type _CleanupLane = tuple[
    ExternalBootAuthorityService,
    _Repository,
    AuthenticatedPeer,
    AuthorityTakeoverRequestV1,
]


def _cleanup_service(io: _FakeIO, tmp_path: Path) -> _CleanupLane:
    """The real authority service over the real adapter, on a `release` lane.

    Only the host IO beneath the coordinator is doubled, and only the repository and journal
    beneath the service. The commit path under test is production code end to end.
    """
    peer = AuthenticatedPeer(uuid4())
    takeover = _cleanup_takeover()
    repository = _Repository(peer, takeover)
    service = ExternalBootAuthorityService(
        repository=repository,
        journal_factory=lambda system_id: FileAuthorityJournal(tmp_path, f"{system_id}.journal"),
        adapter=_adapter(io),
    )
    return service, repository, peer, takeover


def _cleanup_mutation(operation_identity: str = "cleanup-1") -> AuthorityMutationRequestV1:
    return _request(
        purpose="release",
        operation=AuthorityOperation.CLEANUP,
        recovery_objects=(_owned_object(),),
    ).model_copy(update={"operation_identity": operation_identity, "attempt_id": uuid4()})


async def test_a_cleanup_commit_finalizes_the_tombstone_against_the_anchored_record(
    tmp_path: Path,
) -> None:
    """`finalize_cleanup_tombstone` gets a production caller, driven through the service.

    Calling `instance.commit` directly would bypass the service and prove nothing about the
    wiring, so this drives `execute_mutation` and compares the proof against the record the
    service actually wrote to the journal.
    """
    io = _FakeIO(_metadata("recovered"))
    service, repository, peer, takeover = _cleanup_service(io, tmp_path)
    await service.acknowledge_takeover(peer, takeover)
    repository.current = True

    mutation = _cleanup_mutation()
    await service.execute_mutation(peer, mutation)

    assert io.actions.count("cleanup") == 1
    assert io.actions.count("finalize") == 1
    started = [
        record
        for record in repository.records
        if record.phase is JournalPhase.MUTATION_STARTED
        and record.operation_identity == mutation.operation_identity
    ][-1]
    proof = io.finalized_proof
    assert proof is not None
    assert proof.journal_sequence == started.sequence
    assert proof.journal_digest == record_digest(started)
    assert proof.operation_id == started.operation_identity
    assert proof.attempt_id == str(started.attempt_id)
    assert proof.phase == "mutation-started"
    assert proof.binding == _BINDING
    assert proof.point_digest == recovery_point_digest(_point(io.metadata))

    # The tombstone remains observable until the authority has anchored the terminal receipt;
    # only then may finalization remove the recovery directory.
    terminal = repository.records[-1]
    assert terminal.phase is JournalPhase.TERMINAL
    assert terminal.outcome == "absent"
    assert terminal.observation is not None
    assert terminal.observation.category == "absent"


async def test_cleanup_finalization_failure_publishes_reopened_private_receipt(
    tmp_path: Path,
) -> None:
    io = _FakeIO(_metadata("recovered"))
    io.finalize_error = OSError("private receipt finalization interrupted")
    service, repository, peer, takeover = _cleanup_service(io, tmp_path)
    await service.acknowledge_takeover(peer, takeover)
    repository.current = True
    mutation = _cleanup_mutation()

    with pytest.raises(AuthorityServiceError, match="provider_conflict"):
        await service.execute_mutation(peer, mutation)

    assert io.cleanup_quarantine is not None
    assert io.cleanup_quarantine.proof.operation_id == mutation.operation_identity
    assert io.cleanup_quarantine.proof.attempt_id == str(mutation.attempt_id)
    assert repository.records[-1].phase is JournalPhase.TERMINAL
    assert len(repository.published_cleanup_quarantines) == 1
    published_peer, _, terminal, observations = repository.published_cleanup_quarantines[0]
    assert published_peer == peer
    assert isinstance(terminal, JournalRecordV1)
    assert isinstance(observations, tuple)
    assert terminal.phase is JournalPhase.TERMINAL
    assert len(observations) == 1
    assert isinstance(observations[0], RecoveryObjectObservation)
    assert observations[0].binding.operation_identity == mutation.operation_identity


async def test_cleanup_inventory_follows_the_adopted_proof_on_a_retry() -> None:
    """A retry that adopted the earlier cleanup inventories the receipt it left (#3471)."""
    io = _FakeIO(_metadata("recovered"))
    io.finalize_error = OSError("private receipt finalization interrupted")
    adapter = _adapter(io)
    ran = _cleanup_mutation("cleanup-1")
    await adapter.commit(ran, _context(AuthorityOperation.CLEANUP, operation_identity="cleanup-1"))
    retry = _cleanup_mutation("cleanup-2")

    (observed,) = await adapter.cleanup_quarantine_inventory(
        retry, _context(AuthorityOperation.CLEANUP, operation_identity="cleanup-1")
    )

    assert observed.binding.operation_identity == "cleanup-1"
    with pytest.raises(AuthorityServiceError, match="provider_conflict"):
        await adapter.cleanup_quarantine_inventory(
            retry, _context(AuthorityOperation.CLEANUP, operation_identity="cleanup-2")
        )
    other_attempt = _context(AuthorityOperation.CLEANUP, operation_identity="cleanup-1")
    with pytest.raises(AuthorityServiceError, match="provider_conflict"):
        await adapter.cleanup_quarantine_inventory(
            retry, other_attempt.model_copy(update={"attempt_id": uuid4()})
        )


class _FinalizeFault:
    """Aborts the next `before-finalize` checkpoint, as an operator abort does."""

    def __init__(self) -> None:
        self.armed = False

    async def checkpoint(
        self, system_id: UUID, run_id: UUID, operation: AuthorityOperation, checkpoint: str
    ) -> None:
        del system_id, run_id, operation
        if checkpoint == "before-finalize" and self.armed:
            self.armed = False
            raise ProofBarrierAbort("aborted")


@pytest.mark.parametrize("interrupted_retries", [0, 1])
async def test_an_adopted_release_cleanup_finalizes_once_and_leaves_no_pending_point(
    tmp_path: Path, interrupted_retries: int
) -> None:
    """The pending point is keyed by the identity that ran, so an adopted retry pops it (#3490)."""
    io = _FakeIO(_metadata("recovered"))
    peer = AuthenticatedPeer(uuid4())
    root = _cleanup_takeover().model_copy(update={"operation": AuthorityOperation.RELEASE})
    repository = _Repository(peer, root)
    adapter = _adapter(io)
    fault = _FinalizeFault()
    service = ExternalBootAuthorityService(
        repository=repository,
        journal_factory=lambda system_id: FileAuthorityJournal(tmp_path, f"{system_id}.journal"),
        adapter=adapter,
        proof_checkpoint=fault,
    )
    await service.acknowledge_takeover(peer, root)
    repository.current = True
    first = _cleanup_mutation("release-cleanup-1")
    fault.armed = True
    with pytest.raises(AuthorityServiceError, match="provider_conflict"):
        await service.execute_mutation(peer, first)
    assert len(adapter._pending_cleanup_finalization) == 1

    last_generation = root.generation + 1 + interrupted_retries
    for generation in range(root.generation + 1, last_generation + 1):
        successor = root.model_copy(
            update={
                "authority_id": uuid4(),
                "generation": generation,
                "operation_identity": f"takeover-{generation}",
            }
        )
        repository.allocating_request = successor
        repository.current = False
        await service.acknowledge_takeover(peer, successor)
        repository.request = successor
        repository.current = True
        retry = first.model_copy(
            update={
                "authority_id": successor.authority_id,
                "generation": generation,
                "attempt_id": uuid4(),
                "operation_identity": f"release-cleanup-{generation}",
            }
        )
        fault.armed = generation < last_generation
        if fault.armed:
            with pytest.raises(AuthorityServiceError, match="provider_conflict"):
                await service.execute_mutation(peer, retry)
        else:
            await service.execute_mutation(peer, retry)

    assert io.actions.count("cleanup") == 1
    assert io.actions.count("finalize") == 1
    assert io.finalized_proof is not None
    assert io.finalized_proof.operation_id == first.operation_identity
    assert adapter._pending_cleanup_finalization == {}


def _adapter_with_unresolvable_point(
    monkeypatch: pytest.MonkeyPatch, pending_identity: str
) -> tuple[_FakeIO, LocalExternalBootAuthorityAdapter]:
    """An adapter that resolves no durable point, holding one remembered point.

    `_resolve_point` is stubbed rather than faulted through the IO double, because the
    cleanup that follows a successful lookup reopens the same record.
    """
    io = _FakeIO(_metadata("recovered"))
    adapter = _adapter(io)
    monkeypatch.setattr(adapter, "_resolve_point", lambda *_args, **_kwargs: None)
    adapter._remember_cleanup_point(pending_identity, _point(io.metadata))
    return io, adapter


async def test_a_deleting_commit_uses_the_point_remembered_under_its_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No durable receipt: `_commit` takes the point keyed by the context's identity (#3516).

    The request carries a different identity, as an adopted retry's does, so keying the
    lookup by the request would find nothing.
    """
    io, adapter = _adapter_with_unresolvable_point(monkeypatch, "cleanup-1")

    await adapter.commit(
        _cleanup_mutation("cleanup-2"),
        _context(AuthorityOperation.CLEANUP, operation_identity="cleanup-1"),
    )

    assert io.actions.count("cleanup") == 1


async def test_a_deleting_commit_ignores_a_point_remembered_under_another_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A point remembered under the request's identity is not the context's (#3516)."""
    io, adapter = _adapter_with_unresolvable_point(monkeypatch, "cleanup-2")

    with pytest.raises(AuthorityServiceError, match="provider_conflict"):
        await adapter.commit(
            _cleanup_mutation("cleanup-2"),
            _context(AuthorityOperation.CLEANUP, operation_identity="cleanup-1"),
        )

    assert "cleanup" not in io.actions


def test_pending_cleanup_points_are_bounded() -> None:
    adapter = _adapter(_FakeIO(_metadata("recovered")))
    point = _point(_metadata("recovered"))
    for index in range(adapter_module._MAX_ADMITTED_LANES + 5):
        adapter._remember_cleanup_point(f"cleanup-{index}", point)

    assert len(adapter._pending_cleanup_finalization) == adapter_module._MAX_ADMITTED_LANES
    assert "cleanup-0" not in adapter._pending_cleanup_finalization


async def test_a_teardown_commit_finalizes_the_tombstone(tmp_path: Path) -> None:
    io = _FakeIO(_metadata("recovered"))
    peer = AuthenticatedPeer(uuid4())
    takeover = _cleanup_takeover().model_copy(
        update={"purpose": "teardown", "operation": AuthorityOperation.TEARDOWN}
    )
    repository = _Repository(peer, takeover)
    service = ExternalBootAuthorityService(
        repository=repository,
        journal_factory=lambda system_id: FileAuthorityJournal(tmp_path, f"{system_id}.journal"),
        adapter=_adapter(io),
    )
    await service.acknowledge_takeover(peer, takeover)
    repository.current = True

    await service.execute_mutation(
        peer,
        _request(
            purpose="teardown",
            operation=AuthorityOperation.TEARDOWN,
            recovery_objects=(_owned_object(),),
        ),
    )

    assert io.actions.count("cleanup") == 1
    assert io.actions.count("finalize") == 1


@pytest.mark.parametrize(
    "unresolvable",
    [
        # Every state in which the recovery record cannot be rebuilt raises the same error
        # from the same place. The point of the parametrisation is that none is special:
        # tombstone live, fully finalized, never prepared and prepare-interrupted are
        # indistinguishable here, so none may be treated as a completed cleanup.
        pytest.param(FileNotFoundError("intent.json"), id="record-absent"),
        pytest.param(FileNotFoundError("recovery directory"), id="directory-absent"),
        pytest.param(OSError("device busy"), id="unreadable"),
    ],
)
async def test_a_cleanup_commit_refuses_every_unresolvable_recovery_point(
    tmp_path: Path, unresolvable: BaseException
) -> None:
    """Absence never identifies its own cause, so it is never a success answer.

    The fault this catches is adding back any absence-derived success branch: whichever state
    it keyed on would return an observation here instead of raising, and the recovery-object
    deletion gate would be skipped for a peer-chosen binding.
    """
    io = _FakeIO(_metadata("recovered"))
    io.reopen_error = unresolvable
    service, repository, peer, takeover = _cleanup_service(io, tmp_path)
    await service.acknowledge_takeover(peer, takeover)
    repository.current = True

    with pytest.raises(AuthorityServiceError) as caught:
        await service.execute_mutation(peer, _cleanup_mutation())

    assert caught.value.category == "provider_conflict"
    assert "cleanup" not in io.actions
    assert "finalize" not in io.actions


async def test_cleanup_restart_reconstructs_exact_durable_tombstone(tmp_path: Path) -> None:
    io = _FakeIO(_metadata("recovered"))
    io.tombstone = True
    io.intent_present = False
    service, repository, peer, takeover = _cleanup_service(io, tmp_path)
    await service.acknowledge_takeover(peer, takeover)
    repository.current = True

    observation = await service.execute_mutation(peer, _cleanup_mutation())

    assert observation.category == "absent"
    assert "cleanup" not in io.actions
    assert io.actions.count("finalize") == 1
    assert repository.records[-1].phase is JournalPhase.TERMINAL
    assert repository.records[-1].outcome == "absent"


async def test_teardown_restart_reconstructs_exact_durable_tombstone(tmp_path: Path) -> None:
    io = _FakeIO(_metadata("recovered"))
    io.tombstone = True
    io.intent_present = False
    peer = AuthenticatedPeer(uuid4())
    takeover = _cleanup_takeover().model_copy(
        update={"purpose": "teardown", "operation": AuthorityOperation.TEARDOWN}
    )
    repository = _Repository(peer, takeover)
    service = ExternalBootAuthorityService(
        repository=repository,
        journal_factory=lambda system_id: FileAuthorityJournal(tmp_path, f"{system_id}.journal"),
        adapter=_adapter(io),
    )
    await service.acknowledge_takeover(peer, takeover)
    repository.current = True
    mutation = _request(
        purpose="teardown",
        operation=AuthorityOperation.TEARDOWN,
        recovery_objects=(_owned_object(),),
    )

    observation = await service.execute_mutation(peer, mutation)

    assert observation.category == "absent"
    assert "cleanup" not in io.actions
    assert io.actions.count("finalize") == 1


@pytest.mark.parametrize("operation", [AuthorityOperation.CLEANUP, AuthorityOperation.TEARDOWN])
async def test_deleting_operation_terminal_replay_is_idempotent(
    tmp_path: Path,
    operation: AuthorityOperation,
) -> None:
    purpose = "release" if operation is AuthorityOperation.CLEANUP else "teardown"
    io = _FakeIO(_metadata("recovered"))
    peer = AuthenticatedPeer(uuid4())
    takeover = _cleanup_takeover().model_copy(update={"purpose": purpose, "operation": operation})
    repository = _Repository(peer, takeover)
    service = ExternalBootAuthorityService(
        repository=repository,
        journal_factory=lambda system_id: FileAuthorityJournal(tmp_path, f"{system_id}.journal"),
        adapter=_adapter(io),
    )
    await service.acknowledge_takeover(peer, takeover)
    repository.current = True
    mutation = _request(
        purpose=purpose,
        operation=operation,
        recovery_objects=(_owned_object(),),
    )

    first = await service.execute_mutation(peer, mutation)
    second = await service.execute_mutation(peer, mutation)

    assert second == first
    assert io.actions.count("cleanup") == 1
    assert io.actions.count("finalize") == 1


async def test_restart_finalization_refuses_a_malformed_cleanup_receipt(tmp_path: Path) -> None:
    io = _FakeIO(_metadata("recovered"))
    io.tombstone = True
    io.intent_present = False
    io.tombstone_error = ValueError("malformed cleanup receipt")
    service, repository, peer, takeover = _cleanup_service(io, tmp_path)
    await service.acknowledge_takeover(peer, takeover)
    repository.current = True

    with pytest.raises(AuthorityServiceError) as caught:
        await service.execute_mutation(peer, _cleanup_mutation())

    assert caught.value.category == "provider_conflict"
    assert "cleanup" not in io.actions
    assert "finalize" not in io.actions


async def test_durable_receipt_reconstruction_is_required_after_restart(tmp_path: Path) -> None:
    io = _FakeIO(_metadata("recovered"))
    io.tombstone = True
    io.intent_present = False
    io.tombstone_error = FileNotFoundError("receipt path disabled by controlled fault")
    service, repository, peer, takeover = _cleanup_service(io, tmp_path)
    await service.acknowledge_takeover(peer, takeover)
    repository.current = True

    with pytest.raises(AuthorityServiceError) as caught:
        await service.execute_mutation(peer, _cleanup_mutation())

    assert caught.value.category == "provider_conflict"
    assert io.tombstone is True
    assert "cleanup" not in io.actions
    assert "finalize" not in io.actions


async def test_a_cleanup_commit_finishes_an_interrupted_tombstone_without_recleaning(
    tmp_path: Path,
) -> None:
    """Positive-evidence idempotency, on the durable tombstone rather than on an absence.

    The state is the crash window inside `publish_tombstone`: the tombstone is written and
    `intent.json` is not yet unlinked, so the record is still resolvable. Two things must
    hold, and both are production behaviour rather than fake behaviour.

    No second provider mutation: the coordinator's `cleanup_complete` early return fires.
    Removing that early return makes a second `cleanup` action appear.

    Finalization is required after the terminal record is anchored. The real store validates
    and removes only matching producer residue before removing the tombstone.
    """
    io = _FakeIO(_metadata("recovered"))
    io.tombstone = True  # a cleanup that published its tombstone and did not finalize
    io.intent_present = True  # ...and was interrupted before unlinking the record
    service, repository, peer, takeover = _cleanup_service(io, tmp_path)
    await service.acknowledge_takeover(peer, takeover)
    repository.current = True

    await service.execute_mutation(peer, _cleanup_mutation())

    assert "cleanup" not in io.actions
    assert io.actions.count("finalize") == 1


def _real_teardown_adapter(root: Path) -> LocalExternalBootAuthorityAdapter:
    """The production adapter stack over a real recovery root; only libvirt is faked."""
    events: list[str] = []
    domain = Domain(events, _session_xml(overlay=overlay_path(SYSTEM_ID), system_id=SYSTEM_ID))
    factory = LocalExternalBootSessionFactory(
        connect=lambda: Conn(events, domain),
        pin_lease=LocalOperationLane().pin,
        open_artifact_root=LocalArtifactRoot(root).open,
        open_guest=lambda: Guest(events),
        worker_pid=4242,
        open_overlay=lambda _path: os.open(os.devnull, os.O_RDONLY),
        fstat_overlay=lambda _fd: (8, 9, stat.S_IFREG | 0o600),
        close_overlay_descriptor=os.close,
    )
    scope = LocalOperationLeaseScope()
    io = RealLocalExternalBootIO(
        root,
        cast(LocalExternalBootMaterializer, object()),
        cast(GuestRecoveryWriter, object()),
        scope.resolve,
        factory,
        32 * 1024**3,
    )
    return LocalExternalBootAuthorityAdapter(LocalLibvirtExternalBoot(io), scope)


def _private_directory(path: Path) -> Path:
    path.mkdir(mode=0o700)
    path.chmod(0o700)
    return path


@pytest.mark.parametrize("start", ["nothing", "abort-receipt", "empty-complete", "empty-parents"])
async def test_non_system_partial_abort_absence_holds_through_commit_and_observation(
    tmp_path: Path, start: str
) -> None:
    """#2926: proving absence must not re-create the activation storage it checks for.

    Every activation port opens a session; a session that created `<system>/<run>/<activation>`
    made exact absence false, so this TEARDOWN ended in `provider_conflict`.
    """
    root = _private_directory(tmp_path / "recovery")
    request = _request(
        purpose="teardown",
        operation=AuthorityOperation.TEARDOWN,
        recovery_objects=(_owned_object(),),
    )
    recovery_name = f"{SYSTEM_ID}.{ACTIVATION_ID}"
    if start == "abort-receipt":
        receipt = LocalPartialAbortReceiptV1(
            binding=_BINDING,
            plan_identity=PLAN_IDENTITY,
            authority=adapter_module._authority_ref(request),
        )
        path = root / f".{recovery_name}.abort.json"
        path.write_bytes(receipt.model_dump_json(by_alias=True).encode())
        path.chmod(0o600)
    elif start == "empty-complete":
        # #2927: finalization interrupted before its rmdir leaves this.
        _private_directory(root / recovery_name)
    elif start == "empty-parents":
        # Left by a session opened before #2926.
        for part in (
            str(SYSTEM_ID),
            f"{SYSTEM_ID}/{RUN_ID}",
            f"{SYSTEM_ID}/{RUN_ID}/{ACTIVATION_ID}",
        ):
            _private_directory(root / part)
    adapter = _real_teardown_adapter(root)

    committed = await adapter.commit(request, _context(AuthorityOperation.TEARDOWN))
    pending = await adapter.observe_recovery(request, _recovery_context())
    fresh = _real_teardown_adapter(root)
    observed = await fresh.observe_recovery(request, _recovery_context())

    assert [committed.category, pending.category, observed.category] == ["absent"] * 3
    assert list(root.iterdir()) == []
    adapter.close()
    fresh.close()


async def test_non_system_partial_abort_keeps_activation_residue_quarantined(
    tmp_path: Path,
) -> None:
    root = _private_directory(tmp_path / "recovery")
    activation = root
    for part in (SYSTEM_ID, RUN_ID, ACTIVATION_ID):
        activation = _private_directory(activation / str(part))
    (activation / "kernel").write_bytes(b"unauthenticated")
    request = _request(
        purpose="teardown",
        operation=AuthorityOperation.TEARDOWN,
        recovery_objects=(_owned_object(),),
    )
    adapter = _real_teardown_adapter(root)

    with pytest.raises(AuthorityServiceError, match="provider_conflict"):
        await adapter.commit(request, _context(AuthorityOperation.TEARDOWN))

    assert (activation / "kernel").read_bytes() == b"unauthenticated"
    adapter.close()


class _StrandedFactory:
    def __init__(self, *, defined: bool = False, fault: Exception | None = None) -> None:
        self.defined = defined
        self.fault = fault
        self.asked: list[str] = []

    def domain_is_defined(self, domain_name: str) -> bool:
        self.asked.append(domain_name)
        if self.fault is not None:
            raise self.fault
        return self.defined


def _stranded_io(root: Path, factory: _StrandedFactory) -> RealLocalExternalBootIO:
    return RealLocalExternalBootIO(
        root,
        cast(LocalExternalBootMaterializer, object()),
        cast(GuestRecoveryWriter, object()),
        lambda _authority: cast(LocalExternalBootOperationLease, object()),
        cast(LocalExternalBootSessionFactory, factory),
        1024,
    )


def _stranded_observation(
    root: Path, factory: _StrandedFactory
) -> tuple[StrandedAuthorityFacts, StrandedTarget, UUID]:
    activation_id = uuid4()
    target = StrandedTarget(uuid4(), uuid4(), "kdive-stranded", (), None, None)
    adapter = LocalExternalBootAuthorityAdapter(
        LocalLibvirtExternalBoot(_stranded_io(root, factory))
    )
    try:
        facts = asyncio.run(adapter.observe_stranded_absence(activation_id, target))
    finally:
        adapter.close()
    return facts, target, activation_id


def _private_root(tmp_path: Path) -> Path:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    return root


def test_stranded_observation_of_nothing_is_absent(tmp_path: Path) -> None:
    facts, _target, _activation = _stranded_observation(_private_root(tmp_path), _StrandedFactory())

    assert (facts.domain_absent, facts.store_absent) == (True, True)


def test_stranded_observation_reports_a_defined_domain(tmp_path: Path) -> None:
    facts, _target, _activation = _stranded_observation(
        _private_root(tmp_path), _StrandedFactory(defined=True)
    )

    assert facts.domain_absent is False


def test_stranded_observation_reports_a_held_activation_directory(tmp_path: Path) -> None:
    root = _private_root(tmp_path)
    activation_id = uuid4()
    target = StrandedTarget(uuid4(), uuid4(), "kdive-stranded", (), None, None)
    (root / str(target.system_id) / str(target.run_id) / str(activation_id)).mkdir(
        mode=0o700, parents=True
    )
    (root / str(target.system_id)).chmod(0o700)
    (root / str(target.system_id) / str(target.run_id)).chmod(0o700)
    adapter = LocalExternalBootAuthorityAdapter(
        LocalLibvirtExternalBoot(_stranded_io(root, _StrandedFactory()))
    )
    try:
        facts = asyncio.run(adapter.observe_stranded_absence(activation_id, target))
    finally:
        adapter.close()

    assert facts.store_absent is False
    assert facts.recovery_ref


def test_a_libvirt_fault_never_reads_as_absent(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="daemon unreachable"):
        _stranded_observation(
            _private_root(tmp_path), _StrandedFactory(fault=RuntimeError("daemon unreachable"))
        )


def test_a_rewritten_domain_name_cannot_hide_the_derived_domain(tmp_path: Path) -> None:
    class DerivedNameOnly(_StrandedFactory):
        def domain_is_defined(self, domain_name: str) -> bool:
            super().domain_is_defined(domain_name)
            return domain_name != "kdive-stranded"

    factory = DerivedNameOnly()

    facts, target, _activation = _stranded_observation(_private_root(tmp_path), factory)

    assert facts.domain_absent is False
    assert domain_name_for(target.system_id) in factory.asked
