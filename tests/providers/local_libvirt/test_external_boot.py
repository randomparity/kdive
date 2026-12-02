"""Local-libvirt external-boot recovery state-machine tests (ADR-0586)."""

from __future__ import annotations

import base64
import errno
import fcntl
import hashlib
import io
import itertools
import json
import os
import stat
import tarfile
import threading
from collections.abc import Callable, Generator, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Literal, cast
from uuid import UUID

import pytest
from pydantic import BaseModel, Field, ValidationError

from kdive.domain.errors import ErrorCategory
from kdive.domain.external_boot_timing import LocalExternalBootTimingV1
from kdive.domain.external_boot_values import (
    AbsentComponentState,
    ActivationOwnership,
    ComponentState,
    DebuginfoSource,
    ExternalBootActivationBinding,
    ExternalBootMaterialization,
    ExternalBootPlan,
    ExternalBootPreparationObservation,
    ExternalBootPreparationRequest,
    KernelIdentity,
    MaterializedArtifacts,
    OpaqueProviderRef,
    PresentComponentState,
    ProviderStateIdentity,
    RecoveryObjectBinding,
    RecoveryObjectObservation,
    RecoveryPoint,
    RunningKernelObservation,
)
from kdive.providers.external_boot_authority.teardown import (
    AuthorityTeardownReservationV1,
    ProviderRecoveryRefusal,
    SystemTeardownSupersededError,
)
from kdive.providers.local_libvirt.lifecycle.boot import _artifact_staging as staging_module
from kdive.providers.local_libvirt.lifecycle.boot import external_boot as external_boot_module
from kdive.providers.local_libvirt.lifecycle.boot import recovery as recovery_validation
from kdive.providers.local_libvirt.lifecycle.boot import recovery_store as recovery_store_module
from kdive.providers.local_libvirt.lifecycle.boot.external_boot import (
    LibguestfsAuthenticatedGuestTree,
    LocalExternalBootMaterializer,
    LocalLibvirtExternalBoot,
    LocalObservedState,
    ModuleLayout,
    PublicationPhase,
    RealLocalExternalBootIO,
    advance_absence_publication,
    advance_module_publication,
)
from kdive.providers.local_libvirt.lifecycle.boot.guest_free_space import (
    VMLINUX_HEADROOM_BYTES,
    GuestFreeSpaceRefusal,
)
from kdive.providers.local_libvirt.lifecycle.boot.kernel_bundle import convert_kernel_bundle_modules
from kdive.providers.local_libvirt.lifecycle.boot.readiness import ProbeFailure, ReadinessResult
from kdive.providers.local_libvirt.lifecycle.boot.recovery import (
    AbsentModuleCapture,
    AuthenticatedGuestTree,
    GuestRecoveryWriter,
    KernelBundleSource,
    ModuleArchiveCapture,
    RealGuestRecoveryWriter,
    RecoveryArchiveSink,
    RecoveryArchiveSource,
)
from kdive.providers.local_libvirt.lifecycle.boot.recovery_store import (
    CleanupQuarantineReceiptV1,
    CleanupTombstoneV1,
    FinalizeCleanupProof,
    LocalPreStopIntentV1,
    LocalRecoveryMetadataV1,
    LocalSystemTeardownAnchorV1,
    LocalSystemTeardownIntentV1,
    LocalSystemTeardownRecordV1,
    RecoveryMetadataStore,
    RecoveryPhase,
    SystemTeardownPhase,
    TargetProjectionStore,
    TargetProjectionV1,
    recovery_directory_name,
    recovery_point_digest,
)
from kdive.providers.local_libvirt.lifecycle.boot.selinux_policy import ModuleLabelPolicy
from kdive.providers.local_libvirt.lifecycle.boot.session import (
    ExpectedOperationOwnership,
    InactiveGuestDirectoryEntry,
    LocalExternalBootOperationLease,
    LocalExternalBootSessionFactory,
    LocalSystemTeardownInspection,
    OverlayIdentity,
    PersistentDomainInspection,
)
from kdive.providers.local_libvirt.lifecycle.boot.session_mechanisms import (
    LocalArtifactRoot,
    LocalOperationLane,
    LocalOperationLeaseScope,
)
from kdive.providers.shared.external_boot_bounds import materialization_reservation_bytes
from kdive.providers.shared.libvirt_external_boot import render_target_xml
from kdive.providers.shared.runtime_paths import overlay_path
from kdive.store.objectstore import ObjectStore
from tests.providers.local_libvirt.external_boot_support import (
    _BINDING,
    _SOURCE_XML,
    _metadata,
    _point,
    _pre_stop,
)
from tests.providers.local_libvirt.lifecycle.boot.session_support import Conn, Domain, Guest
from tests.providers.local_libvirt.lifecycle.boot.session_support import _xml as _session_xml
from tests.support.external_boot_plan import (
    external_boot_materialization,
    external_boot_plan,
)

_TEARDOWN_RESERVATION = AuthorityTeardownReservationV1(
    disposition="ready",
    store_identity=OpaqueProviderRef(ref="stores/private"),
    owner_key=OpaqueProviderRef(ref="owners/private"),
    reserved_bytes=4096,
)


def test_recovery_record_encoding_preserves_canonical_bytes() -> None:
    class Record(BaseModel):
        schema_: str = Field(alias="schema")
        z: list[int]
        a: str

    record = Record(schema="test-record", z=[2, 1], a="café")
    assert recovery_store_module._canonical_record_bytes(record) == (
        '{"a":"café","schema":"test-record","z":[2,1]}'.encode()
    )


def test_render_target_xml_changes_only_owned_boot_projection() -> None:
    rendered = render_target_xml(
        _SOURCE_XML,
        kernel="/artifacts/kernel",
        initrd="/artifacts/initrd",
        cmdline="root=/dev/vda1 console=ttyS0",
    )

    assert '<memory unit="MiB">2048</memory>' in rendered
    assert '<disk type="file"><target dev="vda" /></disk>' in rendered
    assert '<qemu:arg value="-S"' in rendered
    assert "<kernel>/artifacts/kernel</kernel>" in rendered
    assert "<initrd>/artifacts/initrd</initrd>" in rendered
    assert "<cmdline>root=/dev/vda1 console=ttyS0</cmdline>" in rendered


def test_render_target_xml_omits_optional_initrd() -> None:
    rendered = render_target_xml(
        _SOURCE_XML, kernel="/artifacts/kernel", initrd=None, cmdline="root=/dev/vda1"
    )
    assert "<initrd>" not in rendered


@pytest.mark.parametrize(
    "source",
    [
        "<domain>",
        '<!DOCTYPE domain [<!ENTITY x "x">]><domain>&x;</domain>',
        "<domain><name>e\u0301</name></domain>",
    ],
)
def test_render_target_xml_rejects_malformed_forbidden_or_non_nfc(source: str) -> None:
    with pytest.raises(ValueError, match="domain XML"):
        render_target_xml(source, kernel="/kernel", initrd=None, cmdline="root=/dev/vda1")


def _raw_bundle(names: list[tuple[str, bytes]]) -> bytes:
    result = io.BytesIO()
    with tarfile.open(fileobj=result, mode="w:gz") as archive:
        for name, content in names:
            member = tarfile.TarInfo(name)
            member.mode, member.uid, member.gid = 0o640, 17, 23
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return result.getvalue()


def _teardown_intent(
    *,
    generation: int = 7,
    plan_identity: str = "sha256:" + "6" * 64,
    reservation: AuthorityTeardownReservationV1 = _TEARDOWN_RESERVATION,
) -> LocalSystemTeardownIntentV1:
    return LocalSystemTeardownIntentV1(
        authority_id=UUID(int=generation),
        generation=generation,
        binding=_BINDING,
        plan_identity=plan_identity,
        provider_kind="local-libvirt",
        authority_instance="local-authority",
        operation_identity=f"teardown-{generation}",
        operation_digest="sha256:" + "9" * 64,
        attempt_id=UUID(int=generation + 10),
        journal_sequence=generation,
        journal_digest="sha256:" + "8" * 64,
        reservation=reservation,
    )


def test_system_teardown_store_persists_exact_intent_and_adopts_only_same_subject(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    first = _teardown_intent()
    inspection = LocalSystemTeardownInspection(False, True, False, False)

    with RecoveryMetadataStore(root) as store:
        record = store.begin_system_teardown(first, inspection)
        assert record.intent == first
        assert store.read_system_teardown(_BINDING) == record
        successor = _teardown_intent(generation=8)
        adopted = store.begin_system_teardown(successor, inspection)
        assert adopted.intent == successor
        assert adopted.phase == "intent-recorded"
        with pytest.raises(ValueError, match="conflicts"):
            store.begin_system_teardown(
                _teardown_intent(plan_identity="sha256:" + "d" * 64), inspection
            )
        with pytest.raises(ValueError, match="conflicts"):
            store.begin_system_teardown(
                successor.model_copy(update={"operation_identity": "other-request"}), inspection
            )
        with pytest.raises(ValueError, match="conflicts"):
            store.begin_system_teardown(_teardown_intent(generation=7), inspection)
        with pytest.raises(ValueError, match="conflicts"):
            store.begin_system_teardown(
                _teardown_intent(
                    generation=9,
                    reservation=_TEARDOWN_RESERVATION.model_copy(
                        update={"owner_key": OpaqueProviderRef(ref="owners/other")}
                    ),
                ),
                inspection,
            )
        assert store.read_system_teardown(_BINDING) == adopted


def test_system_teardown_store_refuses_unvalidated_present_overlay_without_write(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    with RecoveryMetadataStore(root) as store, pytest.raises(ValueError, match="quarantine"):
        store.begin_system_teardown(
            _teardown_intent(),
            LocalSystemTeardownInspection(True, False, False, True),
        )
    assert list(root.iterdir()) == []


class _SystemTeardownSession:
    def __init__(self) -> None:
        self.domain_present = True
        self.domain_active = True
        self.overlay_present = True
        self.baseline_present = True
        self.domain_was_validated = True
        self.foreign_definition = False
        self.actions: list[str] = []
        self.destroy_mutations = 0
        self.undefine_mutations = 0
        self.overlay_mutations = 0

    def inspect(self) -> LocalSystemTeardownInspection:
        self.actions.append("inspect")
        if self.foreign_definition:
            raise ValueError("domain definition is not owned by this System")
        return LocalSystemTeardownInspection(
            domain_absent=not self.domain_present,
            domain_validated=self.domain_present and self.domain_was_validated,
            overlay_absent=not self.overlay_present,
            baseline_absent=not self.baseline_present,
        )

    def destroy(self) -> None:
        self.actions.append("destroy")
        if self.domain_present and self.domain_active:
            self.destroy_mutations += 1
            self.domain_active = False

    def undefine(self) -> None:
        self.actions.append("undefine")
        if self.domain_present:
            self.undefine_mutations += 1
            self.domain_present = False

    def remove_overlay(self) -> None:
        self.actions.append("remove-overlay")
        if self.overlay_present:
            self.overlay_mutations += 1
            self.overlay_present = False

    def remove_baseline(self) -> None:
        self.actions.append("remove-baseline")
        self.baseline_present = False

    def cleanup_payloads(self, metadata: LocalRecoveryMetadataV1) -> None:
        del metadata
        self.actions.append("cleanup-payloads")

    def close(self) -> None:
        self.actions.append("close")


class _SystemTeardownFactory:
    def __init__(self, session: _SystemTeardownSession) -> None:
        self.session = session

    def open_teardown(self, _lease: object, _expected: object) -> _SystemTeardownSession:
        return self.session


def _system_teardown_io(root: Path, session: _SystemTeardownSession) -> RealLocalExternalBootIO:
    return RealLocalExternalBootIO(
        root,
        cast(LocalExternalBootMaterializer, object()),
        cast(GuestRecoveryWriter, object()),
        lambda _authority: cast(LocalExternalBootOperationLease, object()),
        cast(LocalExternalBootSessionFactory, _SystemTeardownFactory(session)),
        1024,
        lambda: datetime(2026, 9, 6, tzinfo=UTC),
    )


@pytest.mark.parametrize("domain_present", [True, False])
@pytest.mark.parametrize("phase", ["pre-stop-intent", "target-defined", "new-live", "recovered"])
def test_system_teardown_discards_unrecovered_point_without_a_domain_match(
    tmp_path: Path, phase: RecoveryPhase, domain_present: bool
) -> None:
    """#3341: a conflicted activation cannot be recovered, so teardown discards it instead."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata(phase)
    point = _point(metadata)
    session = _SystemTeardownSession()
    session.domain_present = session.domain_active = domain_present
    session.overlay_present = session.baseline_present = domain_present
    io = _system_teardown_io(root, session)
    intent = _teardown_intent()
    authority = OpaqueProviderRef(ref="authority/current")
    with RecoveryMetadataStore(root) as store:
        store.publish(metadata)

    io.discard_system_teardown_recovery(intent, point, _cleanup_proof_for(point), authority)
    result = io.teardown_system(intent, authority)

    assert session.actions.count("cleanup-payloads") == 1
    assert result.complete
    assert result.recovery_absent
    with RecoveryMetadataStore(root) as store:
        assert store.exact_recovery_absence(_BINDING)


def test_system_teardown_discard_refuses_foreign_definition_and_keeps_recovery(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("target-defined")
    point = _point(metadata)
    session = _SystemTeardownSession()
    session.foreign_definition = True
    io = _system_teardown_io(root, session)
    with RecoveryMetadataStore(root) as store:
        store.publish(metadata)

    with pytest.raises(ValueError, match="not owned"):
        io.discard_system_teardown_recovery(
            _teardown_intent(), point, _cleanup_proof_for(point), OpaqueProviderRef(ref="a")
        )

    assert "cleanup-payloads" not in session.actions
    with RecoveryMetadataStore(root) as store:
        assert store.reopen(point.recovery_ref, point.binding) == metadata


@pytest.mark.parametrize("crash_at", ["record_cleanup_quarantine", "finalize_tombstone"])
def test_system_teardown_discard_resumes_after_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash_at: str
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("target-defined")
    point = _point(metadata)
    session = _SystemTeardownSession()
    io = _system_teardown_io(root, session)
    authority = OpaqueProviderRef(ref="authority/current")
    proof = _cleanup_proof_for(point)
    with RecoveryMetadataStore(root) as store:
        store.publish(metadata)
    original = getattr(RecoveryMetadataStore, crash_at)

    def crash(*_args: object, **_kwargs: object) -> None:
        raise OSError("crashed mid-discard")

    monkeypatch.setattr(RecoveryMetadataStore, crash_at, crash)
    with pytest.raises(OSError, match="crashed mid-discard"):
        io.discard_system_teardown_recovery(_teardown_intent(), point, proof, authority)
    monkeypatch.setattr(RecoveryMetadataStore, crash_at, original)
    recorded: list[str] = []
    original_record = RecoveryMetadataStore.record_cleanup_quarantine

    def record(
        self: RecoveryMetadataStore, recovery: RecoveryPoint, proof: FinalizeCleanupProof
    ) -> None:
        recorded.append("record")
        original_record(self, recovery, proof)

    monkeypatch.setattr(RecoveryMetadataStore, "record_cleanup_quarantine", record)

    io.discard_system_teardown_recovery(_teardown_intent(), point, proof, authority)

    assert session.actions.count("cleanup-payloads") == 1
    assert recorded == (["record"] if crash_at == "record_cleanup_quarantine" else [])
    with RecoveryMetadataStore(root) as store:
        assert store.exact_recovery_absence(_BINDING)


def test_system_teardown_discard_finalizes_after_a_crash_before_the_intent_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("target-defined")
    point = _point(metadata)
    session = _SystemTeardownSession()
    io = _system_teardown_io(root, session)
    authority = OpaqueProviderRef(ref="authority/current")
    proof = _cleanup_proof_for(point)
    with RecoveryMetadataStore(root) as store:
        store.publish(metadata)
    original = external_boot_module.os.unlink

    def crash_on_intent(path: str, *, dir_fd: int | None = None) -> None:
        if path == recovery_store_module._INTENT_NAME:
            raise OSError("crashed before the intent unlink")
        original(path, dir_fd=dir_fd)

    monkeypatch.setattr(external_boot_module.os, "unlink", crash_on_intent)
    with pytest.raises(OSError, match="crashed before the intent unlink"):
        io.discard_system_teardown_recovery(_teardown_intent(), point, proof, authority)
    monkeypatch.setattr(external_boot_module.os, "unlink", original)

    io.discard_system_teardown_recovery(_teardown_intent(), point, proof, authority)

    with RecoveryMetadataStore(root) as store:
        assert store.exact_recovery_absence(_BINDING)


def test_system_teardown_discard_refuses_a_foreign_proof_before_deleting(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("target-defined")
    point = _point(metadata)
    session = _SystemTeardownSession()
    io = _system_teardown_io(root, session)
    proof = _cleanup_proof_for(point).model_copy(update={"point_digest": "sha256:" + "0" * 64})
    with RecoveryMetadataStore(root) as store:
        store.publish(metadata)

    with pytest.raises(ValueError, match="proof does not match"):
        io.discard_system_teardown_recovery(
            _teardown_intent(), point, proof, OpaqueProviderRef(ref="a")
        )

    assert "cleanup-payloads" not in session.actions


@pytest.mark.parametrize(
    ("boundary", "counter"),
    [
        ("domain-destroyed", "destroy_mutations"),
        ("domain-undefined", "undefine_mutations"),
        ("overlay-removed", "overlay_mutations"),
    ],
)
def test_system_teardown_resumes_after_mutation_before_checkpoint_without_repeating_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    boundary: SystemTeardownPhase,
    counter: str,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    sibling = root / "sibling"
    sibling.write_bytes(b"keep")
    session = _SystemTeardownSession()
    io = _system_teardown_io(root, session)
    intent = _teardown_intent()
    authority = OpaqueProviderRef(ref="authority/current")
    original = RecoveryMetadataStore.record_system_teardown_phase
    failed = False

    def interrupt(
        store: RecoveryMetadataStore,
        expected: LocalSystemTeardownRecordV1,
        phase: SystemTeardownPhase,
        *,
        completed_at: datetime | None = None,
    ) -> LocalSystemTeardownRecordV1:
        nonlocal failed
        if phase == boundary and not failed:
            failed = True
            raise OSError("injected after destroy")
        return original(
            store,
            expected,
            phase,
            completed_at=completed_at,
        )

    monkeypatch.setattr(RecoveryMetadataStore, "record_system_teardown_phase", interrupt)
    with pytest.raises(OSError, match="injected"):
        io.teardown_system(intent, authority)
    assert getattr(session, counter) == 1
    with RecoveryMetadataStore(root) as store:
        assert store.read_system_teardown(_BINDING) is not None

    result = io.teardown_system(intent, authority)
    replay = io.observe_system_teardown(intent, authority)

    assert result.complete
    assert replay.completed_at == result.completed_at == datetime(2026, 9, 6, tzinfo=UTC)
    assert replay.reservation == result.reservation == _TEARDOWN_RESERVATION
    assert getattr(session, counter) == 1
    assert sibling.read_bytes() == b"keep"


def test_system_teardown_completes_when_domain_and_artifacts_are_already_gone(
    tmp_path: Path,
) -> None:
    """#2966: a domain removed before the authority teardown leaves nothing to destroy."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    session = _SystemTeardownSession()
    session.domain_present = False
    session.domain_active = False
    session.overlay_present = False
    session.baseline_present = False
    io = _system_teardown_io(root, session)
    authority = OpaqueProviderRef(ref="authority/current")

    result = io.teardown_system(_teardown_intent(), authority)

    assert result.complete
    assert result.domain_absent
    assert result.reservation == _TEARDOWN_RESERVATION
    assert (session.destroy_mutations, session.undefine_mutations) == (0, 0)
    assert session.overlay_mutations == 0


def test_system_teardown_observation_is_read_only_and_recovery_residue_retains_quarantine(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    recovery = root / f"{_BINDING.system_id}.{_BINDING.activation_id}"
    recovery.mkdir(mode=0o700)
    session = _SystemTeardownSession()
    io = _system_teardown_io(root, session)
    intent = _teardown_intent()
    authority = OpaqueProviderRef(ref="authority/current")
    before = sorted(path.name for path in root.iterdir())

    observed = io.observe_system_teardown(intent, authority)
    result = io.teardown_system(intent, authority)

    assert sorted(path.name for path in root.iterdir()) == [
        f".system-teardown-{_BINDING.system_id}.json",
        *before,
    ]
    assert not observed.complete
    assert result.quarantine_retained
    assert "destroy" not in session.actions


def test_system_teardown_observation_does_not_invent_completion_for_physical_absence(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    session = _SystemTeardownSession()
    session.domain_present = False
    session.domain_active = False
    session.overlay_present = False
    session.baseline_present = False
    io = _system_teardown_io(root, session)
    intent = _teardown_intent()

    observed = io.observe_system_teardown(intent, OpaqueProviderRef(ref="authority/current"))

    assert observed.domain_absent
    assert observed.overlay_absent
    assert observed.baseline_absent
    assert observed.recovery_absent
    assert observed.completed_at is None
    assert observed.reservation is None
    assert not observed.complete
    assert list(root.iterdir()) == []


_PARTIAL_TEARDOWN_PHASES: tuple[SystemTeardownPhase, ...] = (
    "intent-recorded",
    "domain-destroyed",
    "domain-undefined",
    "overlay-removed",
    "baseline-removed",
)


@pytest.mark.parametrize("phase", _PARTIAL_TEARDOWN_PHASES)
def test_system_teardown_observation_is_repeatable_over_a_partial_predecessor(
    tmp_path: Path, phase: SystemTeardownPhase
) -> None:
    """#2884: recovery reads a predecessor's partial teardown without advancing it."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    session = _SystemTeardownSession()
    reached = _PARTIAL_TEARDOWN_PHASES.index(phase)
    session.domain_active = reached < 1
    session.domain_present = reached < 2
    session.overlay_present = reached < 3
    session.baseline_present = reached < 4
    intent = _teardown_intent()
    with RecoveryMetadataStore(root) as store:
        record = store.begin_system_teardown(intent, _SystemTeardownSession().inspect())
        for step in _PARTIAL_TEARDOWN_PHASES[1 : reached + 1]:
            record = store.record_system_teardown_phase(record, step)
    before = {path.name: path.read_bytes() for path in root.iterdir()}
    io = _system_teardown_io(root, session)
    authority = OpaqueProviderRef(ref="authority/current")

    first = io.observe_system_teardown(intent, authority)
    second = io.observe_system_teardown(intent, authority)

    assert first == second
    assert first.completed_at is None
    assert not first.complete
    assert {path.name: path.read_bytes() for path in root.iterdir()} == before
    assert session.destroy_mutations == session.undefine_mutations == 0
    assert session.overlay_mutations == 0
    assert set(session.actions) <= {"inspect", "close"}


def _teardown_anchor(intent: LocalSystemTeardownIntentV1) -> LocalSystemTeardownAnchorV1:
    return LocalSystemTeardownAnchorV1.model_validate(
        intent.model_dump(exclude={"schema_", "reservation"})
    )


def test_system_teardown_observation_of_a_generation_that_never_began_is_anchor_owned(
    tmp_path: Path,
) -> None:
    """#2921: an earlier generation's completed record is neither adopted nor credited."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    session = _SystemTeardownSession()
    io = _system_teardown_io(root, session)
    authority = OpaqueProviderRef(ref="authority/current")
    assert io.teardown_system(_teardown_intent(), authority).complete
    before = {path.name: path.read_bytes() for path in root.iterdir()}
    session.actions.clear()
    anchor = _teardown_anchor(_teardown_intent(generation=8))

    observed = io.observe_system_teardown(anchor, OpaqueProviderRef(ref="authority/successor"))

    assert observed.intent_identity == anchor.identity
    assert observed.reservation is None
    assert observed.completed_at is None
    assert not observed.complete
    assert {path.name: path.read_bytes() for path in root.iterdir()} == before
    assert set(session.actions) <= {"inspect", "close"}


def test_system_teardown_observation_under_a_successor_record_is_superseded(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    session = _SystemTeardownSession()
    io = _system_teardown_io(root, session)
    with RecoveryMetadataStore(root) as store:
        store.begin_system_teardown(_teardown_intent(), session.inspect())
        store.begin_system_teardown(_teardown_intent(generation=8), session.inspect())
    before = {path.name: path.read_bytes() for path in root.iterdir()}

    with pytest.raises(SystemTeardownSupersededError):
        io.observe_system_teardown(
            _teardown_anchor(_teardown_intent()), OpaqueProviderRef(ref="authority/current")
        )

    assert {path.name: path.read_bytes() for path in root.iterdir()} == before
    assert set(session.actions) <= {"inspect", "close"}


@pytest.mark.parametrize("generation", [6, 7, 8])
def test_system_teardown_observation_refuses_another_subjects_record_at_any_generation(
    tmp_path: Path, generation: int
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    session = _SystemTeardownSession()
    io = _system_teardown_io(root, session)
    with RecoveryMetadataStore(root) as store:
        store.begin_system_teardown(_teardown_intent(), session.inspect())
    before = {path.name: path.read_bytes() for path in root.iterdir()}
    foreign = _teardown_intent(generation=generation, plan_identity="sha256:" + "d" * 64)
    same_generation = _teardown_intent().model_copy(update={"attempt_id": UUID(int=99)})
    other_activation = _teardown_intent(generation=generation).model_copy(
        update={"binding": _BINDING.model_copy(update={"activation_id": str(UUID(int=77))})}
    )

    for intent in (foreign, same_generation, other_activation):
        with pytest.raises(ValueError, match="conflicts|owner-bound"):
            io.observe_system_teardown(
                _teardown_anchor(intent), OpaqueProviderRef(ref="authority/current")
            )

    assert {path.name: path.read_bytes() for path in root.iterdir()} == before
    assert "destroy" not in session.actions


def test_system_teardown_reopens_private_point_without_requiring_domain(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    with RecoveryMetadataStore(root) as store:
        store.publish(metadata)
    session = _SystemTeardownSession()
    session.domain_present = False
    io = _system_teardown_io(root, session)
    intent = _teardown_intent()
    authority = OpaqueProviderRef(ref="authority/current")

    point = io.system_teardown_recovery_point(intent, authority)

    assert point == _point(metadata)
    assert not io.system_teardown_recovery_is_absent(intent, authority)
    assert session.actions == ["close", "close"]


def test_bundle_converter_is_deterministic_and_declares_xattrs_unsupported() -> None:
    entries = [
        ("lib/modules/6.12.0/kernel/z.ko", b"z"),
        ("lib/modules/6.12.0/kernel/a.ko", b"a"),
    ]
    outputs: list[bytes] = []
    for ordered in (entries, list(reversed(entries))):
        destination = io.BytesIO()
        digest, size = convert_kernel_bundle_modules(
            io.BytesIO(_raw_bundle(ordered)), destination, release="6.12.0"
        )
        assert digest == "sha256:" + hashlib.sha256(destination.getvalue()).hexdigest()
        assert size == len(destination.getvalue())
        outputs.append(destination.getvalue())
    assert outputs[0] == outputs[1]
    with tarfile.open(fileobj=io.BytesIO(outputs[0]), mode="r:") as archive:
        members = archive.getmembers()
    assert [member.name for member in members] == ["kernel/a.ko", "kernel/z.ko"]
    assert all(member.pax_headers == {"KDIVE.xattrs-supported": "0"} for member in members)


@pytest.mark.parametrize(
    "name",
    [
        "lib/modules/6.12.0/../escape",
        "/lib/modules/6.12.0/kernel/a.ko",
        "lib/modules/other/kernel/a.ko",
    ],
)
def test_bundle_converter_rejects_hostile_or_cross_release_name_before_output(name: str) -> None:
    destination = io.BytesIO()
    with pytest.raises(ValueError, match="module bundle"):
        convert_kernel_bundle_modules(
            io.BytesIO(_raw_bundle([(name, b"x")])), destination, release="6.12.0"
        )
    assert destination.getvalue() == b""


def test_bundle_converter_omits_only_root_absolute_build_link() -> None:
    source = io.BytesIO()
    with tarfile.open(fileobj=source, mode="w:gz") as archive:
        link = tarfile.TarInfo("lib/modules/6.12.0/build")
        link.type, link.linkname = tarfile.SYMTYPE, "/build/tree"
        archive.addfile(link)
        regular = tarfile.TarInfo("lib/modules/6.12.0/kernel/a.ko")
        regular.size = 1
        archive.addfile(regular, io.BytesIO(b"a"))
    destination = io.BytesIO()
    convert_kernel_bundle_modules(io.BytesIO(source.getvalue()), destination, release="6.12.0")
    with tarfile.open(fileobj=io.BytesIO(destination.getvalue()), mode="r:") as archive:
        assert archive.getnames() == ["kernel/a.ko"]


_PRIOR = PresentComponentState(manifest="sha256:" + "1" * 64)
_DESIRED = PresentComponentState(manifest="sha256:" + "2" * 64)


class _PublicationIO:
    def __init__(self, layout: ModuleLayout, *, fail_move: str | None = None) -> None:
        self.layout = layout
        self.actions: list[str] = []
        self.fail_move = fail_move

    def require_inactive(self) -> None:
        self.actions.append("inactive")

    def observe_layout(self) -> ModuleLayout:
        self.actions.append("observe")
        return self.layout

    def move_live_to_old(self) -> None:
        self.actions.append("live-to-old")
        if self.fail_move == "live-to-old":
            raise OSError("ambiguous move result")

    def move_staging_to_live(self) -> None:
        self.actions.append("staging-to-live")
        if self.fail_move == "staging-to-live":
            raise OSError("ambiguous move result")

    def move_old_to_live(self) -> None:
        self.actions.append("old-to-live")
        if self.fail_move == "old-to-live":
            raise OSError("ambiguous move result")

    def remove_old(self) -> None:
        self.actions.append("remove-old")

    def guest_sync(self) -> None:
        self.actions.append("guest-sync")

    def record_phase(self, phase: PublicationPhase) -> None:
        self.actions.append(f"phase:{phase}")


@pytest.mark.parametrize(
    ("phase", "layout", "action"),
    [
        ("move-ready", ModuleLayout(_PRIOR, _DESIRED, None), "live-to-old"),
        ("move-ready", ModuleLayout(None, _DESIRED, _PRIOR), "phase:old-aside"),
        ("old-aside", ModuleLayout(None, _DESIRED, _PRIOR), "staging-to-live"),
        ("old-aside", ModuleLayout(_DESIRED, None, _PRIOR), "phase:new-live"),
        ("rollback-ready", ModuleLayout(None, _DESIRED, _PRIOR), "old-to-live"),
        ("rollback-ready", ModuleLayout(_PRIOR, _DESIRED, None), "phase:rollback-complete"),
        ("rollback-complete", ModuleLayout(_PRIOR, _DESIRED, None), "phase:move-ready"),
        ("new-live", ModuleLayout(_DESIRED, None, _PRIOR), "remove-old"),
        ("new-live", ModuleLayout(_DESIRED, None, None), "phase:publication-complete"),
        ("publication-complete", ModuleLayout(_DESIRED, None, None), "inactive"),
    ],
)
def test_present_restart_table_has_one_permitted_action(
    phase: PublicationPhase, layout: ModuleLayout, action: str
) -> None:
    io = _PublicationIO(layout)
    advance_module_publication(io, phase=phase, layout=layout, prior=_PRIOR, desired=_DESIRED)
    assert io.actions[-1] == action


def test_unlisted_restart_layout_conflicts_without_mutation() -> None:
    layout = ModuleLayout(_DESIRED, _DESIRED, _PRIOR)
    io = _PublicationIO(layout)
    with pytest.raises(ValueError, match="conflict"):
        advance_module_publication(
            io,
            phase=PublicationPhase.OLD_ASIDE,
            layout=layout,
            prior=_PRIOR,
            desired=_DESIRED,
        )
    assert io.actions == ["inactive"]


def test_publication_phase_evidence_follows_guest_sync() -> None:
    layout = ModuleLayout(_DESIRED, None, _PRIOR)
    io = _PublicationIO(layout)

    advance_module_publication(
        io,
        phase=PublicationPhase.OLD_ASIDE,
        layout=layout,
        prior=_PRIOR,
        desired=_DESIRED,
    )

    assert io.actions == ["inactive", "guest-sync", "phase:new-live"]


@pytest.mark.parametrize("prior", [_PRIOR, None])
def test_every_unlisted_present_phase_layout_pair_conflicts_without_mutation(
    prior: PresentComponentState | None,
) -> None:
    foreign = PresentComponentState(manifest="sha256:" + "f" * 64)
    values = {None, _DESIRED, foreign, prior}
    accepted = {
        (PublicationPhase.MOVE_READY, ModuleLayout(prior, _DESIRED, None)),
        (PublicationPhase.MOVE_READY, ModuleLayout(None, _DESIRED, prior)),
        (PublicationPhase.OLD_ASIDE, ModuleLayout(None, _DESIRED, prior)),
        (PublicationPhase.OLD_ASIDE, ModuleLayout(_DESIRED, None, prior)),
        (PublicationPhase.ROLLBACK_READY, ModuleLayout(None, _DESIRED, prior)),
        (PublicationPhase.ROLLBACK_READY, ModuleLayout(prior, _DESIRED, None)),
        (PublicationPhase.ROLLBACK_COMPLETE, ModuleLayout(prior, _DESIRED, None)),
        (PublicationPhase.NEW_LIVE, ModuleLayout(_DESIRED, None, prior)),
        (PublicationPhase.NEW_LIVE, ModuleLayout(_DESIRED, None, None)),
        (PublicationPhase.PUBLICATION_COMPLETE, ModuleLayout(_DESIRED, None, None)),
    }

    combinations = itertools.product(PublicationPhase, itertools.product(values, repeat=3))
    for phase, components in combinations:
        layout = ModuleLayout(*components)
        if (phase, layout) in accepted:
            continue
        publication = _PublicationIO(layout)
        with pytest.raises(ValueError, match="conflict"):
            advance_module_publication(
                publication,
                phase=phase,
                layout=layout,
                prior=prior,
                desired=_DESIRED,
            )
        assert publication.actions == ["inactive"]


def test_every_unlisted_absence_phase_layout_pair_conflicts_without_mutation() -> None:
    foreign = PresentComponentState(manifest="sha256:" + "f" * 64)
    values = {None, _PRIOR, foreign}
    accepted = {
        (PublicationPhase.MOVE_READY, ModuleLayout(_PRIOR, None, None)),
        (PublicationPhase.MOVE_READY, ModuleLayout(None, None, _PRIOR)),
        (PublicationPhase.MOVE_READY, ModuleLayout(None, None, None)),
        (PublicationPhase.ABSENCE_LIVE, ModuleLayout(None, None, _PRIOR)),
        (PublicationPhase.ABSENCE_COMPLETE, ModuleLayout(None, None, _PRIOR)),
        (PublicationPhase.ABSENCE_COMPLETE, ModuleLayout(None, None, None)),
        (PublicationPhase.ABSENCE_CLEANED, ModuleLayout(None, None, None)),
    }

    combinations = itertools.product(PublicationPhase, itertools.product(values, repeat=3))
    for phase, components in combinations:
        layout = ModuleLayout(*components)
        if (phase, layout) in accepted:
            continue
        publication = _PublicationIO(layout)
        with pytest.raises(ValueError, match="conflict"):
            advance_absence_publication(
                publication,
                phase=phase,
                layout=layout,
                prior=_PRIOR,
            )
        assert publication.actions == ["inactive"]


@pytest.mark.parametrize(
    ("after_error", "tail"),
    [
        (ModuleLayout(None, _DESIRED, _PRIOR), ["inactive", "observe", "phase:rollback-ready"]),
        (ModuleLayout(_DESIRED, None, _PRIOR), ["observe", "guest-sync", "phase:new-live"]),
    ],
)
def test_staging_move_error_is_classified_from_three_names(
    after_error: ModuleLayout, tail: list[str]
) -> None:
    io = _PublicationIO(after_error, fail_move="staging-to-live")
    advance_module_publication(
        io,
        phase=PublicationPhase.OLD_ASIDE,
        layout=ModuleLayout(None, _DESIRED, _PRIOR),
        prior=_PRIOR,
        desired=_DESIRED,
    )
    assert io.actions[-3:] == tail


def test_staging_move_error_third_layout_conflicts_without_further_mutation() -> None:
    io = _PublicationIO(ModuleLayout(_PRIOR, _DESIRED, _PRIOR), fail_move="staging-to-live")
    with pytest.raises(ValueError, match="conflict"):
        advance_module_publication(
            io,
            phase=PublicationPhase.OLD_ASIDE,
            layout=ModuleLayout(None, _DESIRED, _PRIOR),
            prior=_PRIOR,
            desired=_DESIRED,
        )
    assert io.actions == ["inactive", "staging-to-live", "inactive", "observe"]


def test_staging_move_error_retries_when_recorded_source_was_absent() -> None:
    layout = ModuleLayout(None, _DESIRED, None)
    io = _PublicationIO(layout)
    calls = 0

    def fail_once() -> None:
        nonlocal calls
        calls += 1
        io.actions.append("staging-to-live")
        if calls == 1:
            raise OSError("ambiguous move result")

    io.move_staging_to_live = fail_once

    advance_module_publication(
        io,
        phase=PublicationPhase.OLD_ASIDE,
        layout=layout,
        prior=None,
        desired=_DESIRED,
    )

    assert io.actions == [
        "inactive",
        "staging-to-live",
        "inactive",
        "observe",
        "staging-to-live",
    ]


@pytest.mark.parametrize(
    ("phase", "before", "after", "move", "next_phase"),
    [
        (
            "move-ready",
            ModuleLayout(_PRIOR, _DESIRED, None),
            ModuleLayout(None, _DESIRED, _PRIOR),
            "live-to-old",
            "old-aside",
        ),
        (
            "rollback-ready",
            ModuleLayout(None, _DESIRED, _PRIOR),
            ModuleLayout(_PRIOR, _DESIRED, None),
            "old-to-live",
            "rollback-complete",
        ),
    ],
)
def test_other_present_move_errors_classify_before_and_after_effect(
    phase: PublicationPhase,
    before: ModuleLayout,
    after: ModuleLayout,
    move: str,
    next_phase: str,
) -> None:
    before_io = _PublicationIO(before, fail_move=move)
    with pytest.raises(OSError):
        advance_module_publication(
            before_io, phase=phase, layout=before, prior=_PRIOR, desired=_DESIRED
        )
    assert before_io.actions[-3:] == ["inactive", "observe", move]

    after_io = _PublicationIO(after, fail_move=move)
    advance_module_publication(after_io, phase=phase, layout=before, prior=_PRIOR, desired=_DESIRED)
    assert after_io.actions[-3:] == ["observe", "guest-sync", f"phase:{next_phase}"]


@pytest.mark.parametrize(
    ("phase", "layout", "action"),
    [
        ("move-ready", ModuleLayout(_PRIOR, None, None), "live-to-old"),
        ("move-ready", ModuleLayout(None, None, _PRIOR), "phase:absence-live"),
        ("move-ready", ModuleLayout(None, None, None), "phase:absence-complete"),
        ("absence-live", ModuleLayout(None, None, _PRIOR), "phase:absence-complete"),
        ("absence-complete", ModuleLayout(None, None, _PRIOR), "remove-old"),
        ("absence-complete", ModuleLayout(None, None, None), "phase:absence-cleaned"),
    ],
)
def test_absence_restart_table_has_one_permitted_action(
    phase: PublicationPhase, layout: ModuleLayout, action: str
) -> None:
    io = _PublicationIO(layout)
    advance_absence_publication(io, phase=phase, layout=layout, prior=_PRIOR)
    assert io.actions[-1] == action


def test_absence_terminal_rejects_reappeared_tree() -> None:
    layout = ModuleLayout(_PRIOR, None, None)
    io = _PublicationIO(layout)
    with pytest.raises(ValueError, match="conflict"):
        advance_absence_publication(
            io, phase=PublicationPhase.ABSENCE_CLEANED, layout=layout, prior=_PRIOR
        )
    assert io.actions == ["inactive"]


@pytest.mark.parametrize(
    ("observed", "tail"),
    [
        (ModuleLayout(_PRIOR, None, None), ["inactive", "observe", "live-to-old"]),
        (ModuleLayout(None, None, _PRIOR), ["observe", "guest-sync", "phase:absence-live"]),
    ],
)
def test_absence_live_move_error_reclassifies_exact_layout(
    observed: ModuleLayout, tail: list[str]
) -> None:
    io = _PublicationIO(observed, fail_move="live-to-old")
    if observed.live is _PRIOR:
        with pytest.raises(OSError):
            advance_absence_publication(
                io,
                phase=PublicationPhase.MOVE_READY,
                layout=ModuleLayout(_PRIOR, None, None),
                prior=_PRIOR,
            )
    else:
        advance_absence_publication(
            io,
            phase=PublicationPhase.MOVE_READY,
            layout=ModuleLayout(_PRIOR, None, None),
            prior=_PRIOR,
        )
    assert io.actions[-3:] == tail


def test_recovery_reference_resolves_only_exact_binding() -> None:
    reference = OpaqueProviderRef(
        ref=(
            "local-recovery-v1/00000000-0000-0000-0000-000000000001/"
            "00000000-0000-0000-0000-000000000003"
        )
    )
    assert recovery_directory_name(reference, _BINDING) == (
        "00000000-0000-0000-0000-000000000001.00000000-0000-0000-0000-000000000003"
    )


@pytest.mark.parametrize(
    "reference",
    [
        "local-recovery-v1/00000000-0000-0000-0000-000000000009/"
        "00000000-0000-0000-0000-000000000003",
        "local-recovery-v1/00000000-0000-0000-0000-000000000001/not-a-uuid",
        "other/00000000-0000-0000-0000-000000000001/00000000-0000-0000-0000-000000000003",
    ],
)
def test_recovery_reference_rejects_cross_owner_or_malformed(reference: str) -> None:
    with pytest.raises((ValueError, ValidationError), match="recovery"):
        recovery_directory_name(OpaqueProviderRef(ref=reference), _BINDING)


def test_finalize_cleanup_proof_is_closed_and_mutation_started_only() -> None:
    values = {
        "point_digest": "sha256:" + "3" * 64,
        "binding": _BINDING,
        "operation_id": "00000000-0000-0000-0000-000000000004",
        "attempt_id": "00000000-0000-0000-0000-000000000005",
        "journal_sequence": 7,
        "journal_digest": "sha256:" + "4" * 64,
        "phase": "mutation-started",
    }
    assert FinalizeCleanupProof.model_validate(values).journal_sequence == 7
    with pytest.raises(ValidationError):
        FinalizeCleanupProof.model_validate(values | {"phase": "terminal"})
    with pytest.raises(ValidationError):
        FinalizeCleanupProof.model_validate(values | {"extra": "forbidden"})


@pytest.mark.parametrize("release", ["../escape", "bad/release", ".", ""])
def test_recovery_metadata_rejects_noncanonical_release(release: str) -> None:
    values = _metadata().model_dump(mode="json", by_alias=True)
    values["release"] = release
    with pytest.raises(ValidationError):
        LocalRecoveryMetadataV1.model_validate(values)


def test_recovery_metadata_binds_expected_observation_release() -> None:
    values = _metadata().model_dump(mode="json", by_alias=True)
    values["expected_running"]["release"] = "6.12.1"
    with pytest.raises(ValidationError, match="expected running release"):
        LocalRecoveryMetadataV1.model_validate(values)


def _projection() -> TargetProjectionV1:
    return TargetProjectionV1(
        ownership={
            "system_id": _BINDING.system_id,
            "run_id": _BINDING.run_id,
        },
        activation_id=_BINDING.activation_id,
        plan_identity="sha256:" + "6" * 64,
        architecture="x86_64",
        cmdline="root=/dev/vda1 console=ttyS0",
        initrd_filename=None,
    )


def test_target_projection_sidecar_publishes_and_reopens_exactly(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    root.mkdir(mode=0o700)
    projection = _projection()
    with TargetProjectionStore(root) as store:
        kernel_ref = store.publish(projection)
        assert (
            store.reopen(kernel_ref, projection.ownership, projection.activation_id) == projection
        )
    sidecar = (
        root
        / projection.ownership.system_id
        / projection.ownership.run_id
        / projection.activation_id
        / projection.digest.removeprefix("sha256:")
        / "target-projection.json"
    )
    assert oct(sidecar.stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize("interrupted", [b"", b'{"schema":', None])
def test_target_projection_sidecar_retries_interrupted_temporary_publication(
    tmp_path: Path, interrupted: bytes | None
) -> None:
    root = tmp_path / "artifacts"
    root.mkdir(mode=0o700)
    projection = _projection()
    directory = root
    for name in (
        projection.ownership.system_id,
        projection.ownership.run_id,
        projection.activation_id,
        projection.digest.removeprefix("sha256:"),
    ):
        directory /= name
        directory.mkdir(mode=0o700)
    temporary = directory / ".target-projection.next"
    temporary.write_bytes(projection.canonical_bytes() if interrupted is None else interrupted)
    temporary.chmod(0o600)

    with TargetProjectionStore(root) as store:
        kernel_ref = store.publish(projection)
        assert (
            store.reopen(kernel_ref, projection.ownership, projection.activation_id) == projection
        )

    assert not temporary.exists()


def test_target_projection_sidecar_rejects_substitution_and_cross_owner(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    root.mkdir(mode=0o700)
    projection = _projection()
    with TargetProjectionStore(root) as store:
        kernel_ref = store.publish(projection)
    sidecar = (
        root
        / projection.ownership.system_id
        / projection.ownership.run_id
        / projection.activation_id
        / projection.digest.removeprefix("sha256:")
        / "target-projection.json"
    )
    replacement = projection.model_copy(update={"cmdline": "root=/dev/vda2"})
    sidecar.write_bytes(replacement.canonical_bytes())
    with TargetProjectionStore(root) as store, pytest.raises(ValueError, match="digest-bound"):
        store.reopen(kernel_ref, projection.ownership, projection.activation_id)
    crossed = projection.ownership.model_copy(
        update={"run_id": "00000000-0000-0000-0000-000000000009"}
    )
    with TargetProjectionStore(root) as store, pytest.raises(ValueError, match="cross-owner"):
        store.reopen(kernel_ref, crossed, projection.activation_id)


def test_recovery_metadata_store_publishes_reopens_and_advances_phase(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata()
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
        assert store.reopen(reference, metadata.binding) == metadata
        updated = store.record_phase(reference, metadata.binding, metadata, "publication-complete")
        assert store.reopen(reference, metadata.binding) == updated

    directory = root / recovery_directory_name(reference, metadata.binding)
    assert oct(directory.stat().st_mode & 0o777) == "0o700"
    assert oct((directory / "intent.json").stat().st_mode & 0o777) == "0o600"


def test_pre_stop_intent_is_durable_before_complete_publication(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata()
    intent = _pre_stop(metadata)
    with RecoveryMetadataStore(root) as store:
        reference = store.publish_pre_stop(intent)
        assert store.reopen_pre_stop(reference, intent.binding) == intent
        assert store.complete_preparation(reference, intent, metadata) == metadata
        assert store.reopen(reference, intent.binding) == metadata


def test_recovery_store_constructs_sink_and_source_from_exact_owned_evidence(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    template = _metadata()
    intent = _pre_stop(template)
    payload = b"bounded recovery archive"
    with RecoveryMetadataStore(root) as store:
        reference = store.publish_pre_stop(intent)
        sink = store.recovery_archive_sink(reference, intent)
        archive_sha256, archive_bytes = sink.publish(io.BytesIO(payload))
        capture = ModuleArchiveCapture(
            manifest="sha256:" + "4" * 64,
            entry_count=0,
            uncompressed_bytes=0,
            archive_sha256=archive_sha256,
            archive_bytes=archive_bytes,
        )
        metadata = template.model_copy(update={"capture": capture})
        completed = store.complete_preparation(reference, intent, metadata)
        source = store.recovery_archive_source(reference, completed)

    with source.stream() as stream:
        assert stream.read() == payload


@pytest.mark.parametrize("interrupted", [b"", b'{"schema":', None])
@pytest.mark.parametrize("publication", ["complete", "pre-stop"])
def test_recovery_metadata_store_retries_interrupted_initial_intent(
    tmp_path: Path, interrupted: bytes | None, publication: str
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata()
    intent = _pre_stop(metadata)
    reference = OpaqueProviderRef(
        ref=f"local-recovery-v1/{metadata.binding.system_id}/{metadata.binding.activation_id}"
    )
    directory = root / f".{recovery_directory_name(reference, metadata.binding)}.partial"
    directory.mkdir(mode=0o700)
    expected_model = metadata if publication == "complete" else intent
    expected_bytes = json.dumps(
        expected_model.model_dump(mode="json", by_alias=True),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    temporary = directory / ".intent.initial"
    temporary.write_bytes(expected_bytes if interrupted is None else interrupted)
    temporary.chmod(0o600)

    with RecoveryMetadataStore(root) as store:
        actual = (
            store.publish(metadata) if publication == "complete" else store.publish_pre_stop(intent)
        )

    assert actual == reference
    published_directory = (
        root / recovery_directory_name(reference, metadata.binding)
        if publication == "complete"
        else directory
    )
    assert (published_directory / "intent.json").read_bytes() == expected_bytes
    assert not (published_directory / ".intent.initial").exists()


@pytest.mark.parametrize("publication", ["complete", "pre-stop"])
def test_existing_exact_initial_intent_syncs_child_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, publication: str
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata()
    intent = _pre_stop(metadata)
    reference = OpaqueProviderRef(
        ref=f"local-recovery-v1/{metadata.binding.system_id}/{metadata.binding.activation_id}"
    )
    directory = root / f".{recovery_directory_name(reference, metadata.binding)}.partial"
    directory.mkdir(mode=0o700)
    expected_model = metadata if publication == "complete" else intent
    (directory / "intent.json").write_bytes(
        json.dumps(
            expected_model.model_dump(mode="json", by_alias=True),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    )
    (directory / "intent.json").chmod(0o600)
    directory_inode = directory.stat().st_ino
    real_fsync = os.fsync
    real_rename = os.rename
    child_synced = False

    def tracking_fsync(fd: int) -> None:
        nonlocal child_synced
        opened = os.fstat(fd)
        if stat.S_ISDIR(opened.st_mode) and opened.st_ino == directory_inode:
            child_synced = True
        real_fsync(fd)

    def checked_rename(
        source: str,
        destination: str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        assert child_synced
        real_rename(
            source,
            destination,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
        )

    monkeypatch.setattr(os, "fsync", tracking_fsync)
    monkeypatch.setattr(os, "rename", checked_rename)
    with RecoveryMetadataStore(root) as store:
        actual = (
            store.publish(metadata) if publication == "complete" else store.publish_pre_stop(intent)
        )

    assert actual == reference
    assert child_synced


def test_retry_fsyncs_existing_exact_temporary_before_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata()
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
    updated = metadata.model_copy(update={"phase": "publication-complete"})
    directory = root / recovery_directory_name(reference, metadata.binding)
    temporary = directory / ".intent.next"
    temporary.write_bytes(
        json.dumps(
            updated.model_dump(mode="json", by_alias=True),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    )
    temporary.chmod(0o600)
    real_fsync = os.fsync
    real_rename = os.rename
    file_synced = False

    def tracking_fsync(fd: int) -> None:
        nonlocal file_synced
        if stat.S_ISREG(os.fstat(fd).st_mode):
            file_synced = True
        real_fsync(fd)

    def checked_rename(
        source: str,
        destination: str,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        assert file_synced
        real_rename(
            source,
            destination,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
        )

    monkeypatch.setattr(os, "fsync", tracking_fsync)
    monkeypatch.setattr(os, "rename", checked_rename)
    with RecoveryMetadataStore(root) as store:
        assert (
            store.record_phase(
                reference,
                metadata.binding,
                metadata,
                "publication-complete",
            )
            == updated
        )


@pytest.mark.parametrize("interrupted", [b"", b'{"schema":', None])
@pytest.mark.parametrize("replacement", ["complete", "phase", "tombstone"])
def test_recovery_metadata_store_retries_interrupted_temporary_replacement(
    tmp_path: Path, interrupted: bytes | None, replacement: str
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered" if replacement == "tombstone" else "move-ready")
    intent = _pre_stop(metadata)
    with RecoveryMetadataStore(root) as store:
        if replacement == "complete":
            reference = store.publish_pre_stop(intent)
            expected_model = metadata
            temporary_name = ".intent.complete"
        else:
            reference = store.publish(metadata)
            if replacement == "phase":
                updated = metadata.model_copy(update={"phase": "publication-complete"})
                expected_model = updated
                temporary_name = ".intent.next"
            else:
                expected_model = CleanupTombstoneV1(
                    binding=metadata.binding,
                    recovery_point=_point(metadata),
                    point_digest=recovery_point_digest(_point(metadata)),
                )
                temporary_name = ".tombstone.next"
    expected_bytes = json.dumps(
        expected_model.model_dump(mode="json", by_alias=True),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    directory_name = recovery_directory_name(reference, metadata.binding)
    directory = root / (
        f".{directory_name}.partial" if replacement == "complete" else directory_name
    )
    temporary = directory / temporary_name
    temporary.write_bytes(expected_bytes if interrupted is None else interrupted)
    temporary.chmod(0o600)

    with RecoveryMetadataStore(root) as store:
        if replacement == "complete":
            assert store.complete_preparation(reference, intent, metadata) == metadata
        elif replacement == "phase":
            assert (
                store.record_phase(
                    reference,
                    metadata.binding,
                    metadata,
                    "publication-complete",
                ).phase
                == "publication-complete"
            )
        else:
            point = _point(metadata)
            tombstone = store.publish_tombstone(
                reference,
                metadata.binding,
                metadata,
                recovery_point_digest(point),
            )
            assert tombstone.binding == metadata.binding

    assert not temporary.exists()


def test_pre_stop_substitution_conflicts_before_complete_publication(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata()
    intent = _pre_stop(metadata)
    with RecoveryMetadataStore(root) as store:
        reference = store.publish_pre_stop(intent)
        crossed = intent.model_copy(update={"plan_identity": "sha256:" + "e" * 64})
        with pytest.raises(ValueError, match="exact pre-stop"):
            store.publish_pre_stop(crossed)
        with pytest.raises(ValueError, match="does not extend"):
            store.complete_preparation(
                reference,
                intent,
                metadata.model_copy(update={"plan_identity": "sha256:" + "e" * 64}),
            )


def test_receipt_only_partial_is_authenticated_and_removed(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    request = _preparation_request("materialize")
    receipt = ExternalBootPreparationObservation(
        state="materialized",
        binding=_BINDING,
        plan_identity=request.plan.identity,
        authority=request.authority,
        operation_identity=request.operation_identity,
        materialization=_materialization().model_copy(
            update={"plan_identity": request.plan.identity}
        ),
    )
    with RecoveryMetadataStore(root) as store:
        store.publish_preparation(receipt)
        partial = store.inspect_abortable_partial(
            _BINDING, request.plan.identity, request.authority
        )
        assert not isinstance(partial, str)
        assert partial.intent is None
        assert partial.materialization == receipt.materialization
        store.remove_abortable_partial(_BINDING, request.plan.identity, request.authority)
        assert (
            store.inspect_abortable_partial(_BINDING, request.plan.identity, request.authority)
            == "absent"
        )


def test_complete_record_takes_precedence_over_partial_absence(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata()
    with RecoveryMetadataStore(root) as store:
        store.publish(metadata)
        assert (
            store.inspect_abortable_partial(
                _BINDING,
                metadata.plan_identity,
                OpaqueProviderRef(ref="authority/current"),
            )
            == "not-partial"
        )
        assert store.exact_recovery_absence(_BINDING) is False


def test_exact_recovery_absence_includes_activation_artifacts(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    activation = root / _BINDING.system_id / _BINDING.run_id / _BINDING.activation_id
    activation.mkdir(mode=0o700, parents=True)
    for parent in (activation.parent, activation.parent.parent):
        parent.chmod(0o700)
    with RecoveryMetadataStore(root) as store:
        assert store.exact_recovery_absence(_BINDING) is False
    activation.rmdir()
    with RecoveryMetadataStore(root) as store:
        assert store.exact_recovery_absence(_BINDING) is True


def _materialization() -> ExternalBootMaterialization:
    return ExternalBootMaterialization(
        architecture="x86_64",
        provider_kind="local-libvirt",
        ownership={"system_id": _BINDING.system_id, "run_id": _BINDING.run_id},
        plan_identity="sha256:" + "6" * 64,
        extracted_vmlinuz_sha256="sha256:" + "1" * 64,
        source_module_manifest="sha256:" + "2" * 64,
        installed_module_tree="sha256:" + "3" * 64,
        verified_bundle_sha256="sha256:" + "4" * 64,
        verified_initrd_sha256=None,
        kernel_observation={
            "architecture": "x86_64",
            "release": "6.12.0",
            "gnu_build_id": "01020304",
        },
        artifacts=MaterializedArtifacts(
            kernel=OpaqueProviderRef(
                ref=f"local-artifact-v2/{_BINDING.system_id}/{_BINDING.run_id}/"
                f"{_BINDING.activation_id}/{'a' * 64}/kernel"
            ),
            modules=OpaqueProviderRef(
                ref=f"local-artifact-v2/{_BINDING.system_id}/{_BINDING.run_id}/"
                f"{_BINDING.activation_id}/{'a' * 64}/modules"
            ),
            initrd=None,
        ),
    )


def test_real_materializer_capacity_accepts_equality_and_refuses_one_over() -> None:
    debuginfo = DebuginfoSource(
        key="vmlinux", version="v1", sha256="sha256:" + "0" * 64, size_bytes=4096
    )
    plan = _plan().model_copy(update={"debuginfo": debuginfo})
    reservation = (
        materialization_reservation_bytes(plan)
        + recovery_store_module._MAX_PROJECTION_BYTES
        + external_boot_module._MAX_RECOVERY_METADATA_BYTES
    )
    calls: list[ExternalBootPlan] = []

    class Materializer:
        def materialize(self, value: ExternalBootPlan, _session: object):
            calls.append(value)
            return _materialization()

    operation = external_boot_module._RealLocalExternalBootOperation(
        Path("/unused"),
        cast(external_boot_module.LocalExternalBootMaterializer, Materializer()),
        cast(RealGuestRecoveryWriter, object()),
        cast(external_boot_module.LocalExternalBootSession, object()),
        reservation,
    )
    operation.materialize(plan)
    assert calls == [plan]

    over = external_boot_module._RealLocalExternalBootOperation(
        Path("/unused"),
        cast(external_boot_module.LocalExternalBootMaterializer, Materializer()),
        cast(RealGuestRecoveryWriter, object()),
        cast(external_boot_module.LocalExternalBootSession, object()),
        reservation - 1,
    )
    with pytest.raises(ValueError, match="configured capacity"):
        over.materialize(plan)
    assert calls == [plan]


def test_exact_bundle_validation_discards_rebuilt_archive_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _plan()
    directory_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    converted = ("sha256:" + "d" * 64, 12)

    def stream_exact_version(
        _store: object,
        _source: object,
        target_fd: int,
        name: str,
    ) -> int:
        return os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=target_fd)

    def convert(
        _source: BinaryIO,
        destination: BinaryIO,
        *,
        release: str,
        temporary_directory: str,
    ) -> tuple[str, int]:
        assert destination.name == os.devnull
        assert release == plan.module_obligation.release
        assert temporary_directory == f"/proc/self/fd/{directory_fd}"
        return converted

    def digest(_directory_fd: int, name: str) -> tuple[str, int]:
        if name == "kernel":
            return plan.bundle.vmlinuz_sha256, plan.bundle.vmlinuz_size_bytes
        assert name == "modules"
        return converted

    monkeypatch.setattr(staging_module, "_stream_exact_version", stream_exact_version)
    monkeypatch.setattr(staging_module, "convert_kernel_bundle_modules", convert)
    monkeypatch.setattr(staging_module, "_descriptor_digest", digest)
    monkeypatch.setattr(staging_module, "_installed_module_manifest", lambda _fd: "manifest")
    monkeypatch.setattr(
        staging_module.RealLocalExternalBootMaterializer,
        "_validate_bundle_evidence",
        staticmethod(lambda _plan, _descriptor: {}),
    )
    try:
        store = cast(ObjectStore, object())
        materializer = staging_module.RealLocalExternalBootMaterializer(store)
        assert materializer._validate_local_bundle(plan, directory_fd) == ({}, "manifest")
        assert not (tmp_path / ".bundle.verify").exists()
    finally:
        os.close(directory_fd)


def _plan() -> ExternalBootPlan:
    zero = "sha256:" + "0" * 64
    return ExternalBootPlan.model_validate(
        {
            "architecture": "x86_64",
            "bundle": {
                "decoded_kernel_size_bytes": 200,
                "elf_metadata_bytes": 50,
                "gnu_build_id_size_bytes": 20,
                "key": "bundles/k.tar",
                "member_count": 2,
                "sha256": zero,
                "uncompressed_bytes": 101,
                "version": "v1",
                "vmlinuz_sha256": zero,
                "vmlinuz_size_bytes": 100,
            },
            "cmdline": "root=UUID=x",
            "debug_cmdline": None,
            "initrd": None,
            "module_obligation": {
                "member_count": 1,
                "release": "6.12.0",
                "source_manifest": zero,
                "uncompressed_bytes": 1,
            },
            "ownership": {
                "build_generation": "00000000-0000-0000-0000-000000000001",
                "run_id": _BINDING.run_id,
                "system_id": _BINDING.system_id,
            },
            "platform_arguments": ["root=UUID=x"],
            "root": {
                "architecture": "x86_64",
                "arguments": ["root=UUID=x"],
                "authority": "stage-inspection",
                "root": "UUID=x",
                "source": {"identity": zero, "kind": "staged-image"},
            },
        }
    )


def test_recovery_metadata_store_rejects_hostile_root_and_partial(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o755)
    with pytest.raises(ValueError, match="owner-only"):
        RecoveryMetadataStore(root)

    os.chmod(root, 0o700)
    metadata = _metadata()
    reference = OpaqueProviderRef(
        ref=f"local-recovery-v1/{_BINDING.system_id}/{_BINDING.activation_id}"
    )
    partial = root / f".{recovery_directory_name(reference, _BINDING)}.partial"
    partial.mkdir(mode=0o700)
    (partial / "foreign").write_text("do not remove")
    before = sorted(path.name for path in partial.iterdir())
    with RecoveryMetadataStore(root) as store, pytest.raises(ValueError, match="partial"):
        store.publish(metadata)
    assert sorted(path.name for path in partial.iterdir()) == before


def test_cleanup_tombstone_finalization_is_exact_and_absent_retry_is_idempotent(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    point = _point(metadata)
    digest = recovery_point_digest(point)
    proof = FinalizeCleanupProof(
        point_digest=digest,
        binding=point.binding,
        operation_id="00000000-0000-0000-0000-000000000004",
        attempt_id="00000000-0000-0000-0000-000000000005",
        journal_sequence=7,
        journal_digest="sha256:" + "4" * 64,
        phase="mutation-started",
    )
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
        store.publish_tombstone(reference, metadata.binding, metadata, digest)
        directory = root / recovery_directory_name(reference, metadata.binding)
        assert sorted(path.name for path in directory.iterdir()) == ["tombstone.json"]
        store.finalize_tombstone(reference, point, proof)
        assert not directory.exists()
        store.finalize_tombstone(reference, point, proof)

        wrong = proof.model_copy(update={"point_digest": "sha256:" + "e" * 64})
        with pytest.raises(ValueError, match="does not match"):
            store.finalize_tombstone(reference, point, wrong)


class _TreeCursor(AbstractContextManager[Iterator[InactiveGuestDirectoryEntry]]):
    def __init__(self, owner: _GuestTreeHandle, entries: list[str]) -> None:
        self._owner = owner
        self._entries = entries
        self._closed = False

    def __enter__(self) -> Iterator[InactiveGuestDirectoryEntry]:
        return iter(InactiveGuestDirectoryEntry(path) for path in self._entries)

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._owner.cursor_closes += 1


class _GuestTreeHandle:
    def __init__(
        self,
        entries: list[str] | None = None,
        *,
        present: bool = True,
        directory: bool = True,
        stats: dict[str, dict[str, int]] | None = None,
    ) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.tree_entries = ["module.ko"] if entries is None else entries
        self.present = present
        self.directory = directory
        self.stats = stats or {}
        self.cursor_closes = 0
        self.tree_limits: list[int] = []
        self.lstat_paths: list[str] = []
        self.root_uuid: str | None = None

    def whole_disk_root_uuid(self) -> str | None:
        return self.root_uuid

    def exists(self, path: str) -> int:
        return int(self.present)

    def is_dir(self, path: str, *, followsymlinks: bool) -> int:
        del path
        return int(self.directory and not followsymlinks)

    def open_tree(self, path: str, *, limit: int) -> _TreeCursor:
        self.calls.append(("open-tree", path, limit))
        self.tree_limits.append(limit)
        return _TreeCursor(self, self.tree_entries)

    def lstatns(self, path: str) -> dict[str, int]:
        self.lstat_paths.append(path)
        return self.stats.get(
            path,
            {"st_mode": 0o100600, "st_uid": 1, "st_gid": 2, "st_size": 3, "st_nlink": 1},
        )

    def readlink(self, path: str) -> str:
        raise AssertionError("not a symlink")

    def lgetxattrs(self, path: str) -> list[dict[str, str | bytes]]:
        return []

    @contextmanager
    def open_regular(self, path: str, *, size: int) -> Generator[BinaryIO]:
        del size
        self.calls.append(("open-regular", path))
        yield io.BytesIO(b"elf")

    def create_regular(self, content: BinaryIO, path: str, *, size: int) -> None:
        self.calls.append(("create-regular", path, content.read(size)))

    def download(self, remotefilename: str, filename: str) -> None:
        self.calls.append(("download", remotefilename))
        with open(filename, "wb") as output:
            output.write(b"elf")

    def mkdir(self, path: str) -> None:
        self.calls.append(("mkdir", path))

    def upload(self, filename: str, remotefilename: str) -> None:
        self.calls.append(("upload", remotefilename))

    def ln_s(self, target: str, linkname: str) -> None:
        self.calls.append(("symlink", target, linkname))

    def chmod(self, mode: int, path: str) -> None:
        self.calls.append(("chmod", mode, path))

    def chown(self, owner: int, group: int, path: str) -> None:
        self.calls.append(("chown", owner, group, path))

    def lsetxattr(self, xattr: str, val: bytes | str, vallen: int, path: str) -> None:
        self.calls.append(("xattr", xattr, val, vallen, path))

    def mv(self, source: str, destination: str) -> None:
        self.calls.append(("move", source, destination))

    def rm_rf(self, path: str) -> None:
        self.calls.append(("remove", path))

    def sync(self) -> None:
        self.calls.append(("sync",))


def test_libguestfs_tree_is_bound_private_and_no_follow() -> None:
    guest = _GuestTreeHandle()
    root = f"/lib/modules/.kdive-{_BINDING.activation_id}-staging"
    tree = LibguestfsAuthenticatedGuestTree(
        guest, binding=_BINDING, release="6.12.0", root=root, mutable=False
    )
    assert tree.root_kind() == "directory"
    entry = next(tree.entries())
    assert entry.path == "module.ko"
    with tree.open_regular(entry.path, entry.size) as content:
        assert content.read() == b"elf"
    with pytest.raises(ValueError, match="read-only"):
        tree.remove_all()
    with pytest.raises(ValueError, match="read-only"):
        tree.prepare_restore(iter(()))
    with pytest.raises(ValueError, match="canonical relative"):
        tree.open_regular("../escape", 0).__enter__()
    assert guest.tree_limits == [external_boot_module.MAX_ENTRIES]
    assert guest.cursor_closes == 1


def test_libguestfs_tree_reports_xattr_support_only_for_entries_that_carry_xattrs() -> None:
    # A tree installed from a converted bundle declares no xattr support and carries none;
    # activation compares its install manifest with this readback byte for byte.
    class _LabelledGuest(_GuestTreeHandle):
        def lgetxattrs(self, path: str) -> list[dict[str, str | bytes]]:
            if path.endswith("/labelled.ko"):
                return [{"attrname": "security.selinux", "attrval": b"label"}]
            return []

    guest = _LabelledGuest(entries=["labelled.ko", "plain.ko"])
    tree = LibguestfsAuthenticatedGuestTree(
        guest, binding=_BINDING, release="6.12.0", root="/lib/modules/6.12.0", mutable=False
    )

    entries = {entry.path: entry for entry in tree.entries()}

    assert entries["plain.ko"].xattrs_supported is False
    assert entries["plain.ko"].xattrs == {}
    assert entries["labelled.ko"].xattrs_supported is True
    assert entries["labelled.ko"].xattrs == {"security.selinux": b"label"}


def test_target_staging_applies_final_path_labels_to_regular_and_symlink() -> None:
    class _Policy:
        def label(self, path: str, mode: int) -> bytes:
            assert path.startswith("/lib/modules/6.12.0/")
            assert stat.S_IFMT(mode) in {stat.S_IFREG, stat.S_IFLNK}
            return b"system_u:object_r:modules_object_t:s0\0"

    guest = _GuestTreeHandle()
    tree = LibguestfsAuthenticatedGuestTree(
        guest,
        binding=_BINDING,
        release="6.12.0",
        root=f"/lib/modules/.kdive-{_BINDING.activation_id}-staging",
        mutable=True,
        label_policy=cast(ModuleLabelPolicy, _Policy()),
    )
    regular = recovery_validation.GuestTreeEntry(
        path="kernel/a.ko",
        kind="regular",
        mode="0644",
        uid=0,
        gid=0,
        size=3,
        target=None,
        xattrs_supported=False,
        xattrs={},
    )
    link = regular.model_copy(
        update={
            "path": "weak-updates/a.ko",
            "kind": "symlink",
            "size": 0,
            "target": "../kernel/a.ko",
        }
    )
    tree.create_regular(regular, io.BytesIO(b"elf"))
    tree.create_symlink(link)

    labelled = [call for call in guest.calls if call[0] == "xattr"]
    assert len(labelled) == 2
    assert all(
        call[1:4] == ("security.selinux", "system_u:object_r:modules_object_t:s0", 38)
        for call in labelled
    )


def test_source_recovery_replays_regular_and_symlink_selinux_xattrs() -> None:
    class _StrictGuest(_GuestTreeHandle):
        def lsetxattr(self, xattr: str, val: bytes | str, vallen: int, path: str) -> None:
            if isinstance(val, bytes):
                raise TypeError("guestfs_lsetxattr() argument 3 must be str, not bytes")
            super().lsetxattr(xattr, val, vallen, path)

    guest = _StrictGuest()
    tree = LibguestfsAuthenticatedGuestTree(
        guest,
        binding=_BINDING,
        release="6.12.0",
        root=f"/lib/modules/.kdive-{_BINDING.activation_id}-staging",
        mutable=True,
    )
    raw_label = b"system_u:object_r:modules_object_t:s0\0"
    regular = recovery_validation.GuestTreeEntry(
        path="kernel/a.ko",
        kind="regular",
        mode="0644",
        uid=0,
        gid=0,
        size=3,
        target=None,
        xattrs_supported=True,
        xattrs={"security.selinux": raw_label},
    )
    link = regular.model_copy(
        update={
            "path": "weak-updates/a.ko",
            "kind": "symlink",
            "size": 0,
            "target": "../kernel/a.ko",
        }
    )
    tree.create_regular(regular, io.BytesIO(b"elf"))
    tree.create_symlink(link)

    assert [call[3] for call in guest.calls if call[0] == "xattr"] == [len(raw_label)] * 2
    assert [call[2] for call in guest.calls if call[0] == "xattr"] == [raw_label[:-1].decode()] * 2


@pytest.mark.parametrize(
    "raw_label, error",
    [
        (b"missing-nul", "NUL-terminated"),
        (b"label\0junk", "NUL-terminated"),
        (b"\0", "NUL-terminated"),
        (b"\xff\0", "UTF-8"),
    ],
)
def test_source_recovery_rejects_invalid_selinux_xattr(raw_label: bytes, error: str) -> None:
    guest = _GuestTreeHandle()
    tree = LibguestfsAuthenticatedGuestTree(
        guest,
        binding=_BINDING,
        release="6.12.0",
        root=f"/lib/modules/.kdive-{_BINDING.activation_id}-staging",
        mutable=True,
    )
    entry = recovery_validation.GuestTreeEntry(
        path="kernel/a.ko",
        kind="regular",
        mode="0644",
        uid=0,
        gid=0,
        size=3,
        target=None,
        xattrs_supported=True,
        xattrs={"security.selinux": raw_label},
    )

    with pytest.raises(ValueError, match=error):
        tree.create_regular(entry, io.BytesIO(b"elf"))
    assert not any(call[0] == "xattr" for call in guest.calls)


def test_prepared_manifest_includes_distinct_guest_policy_labels(tmp_path: Path) -> None:
    class _Policy:
        def label(self, path: str, mode: int) -> bytes:
            assert stat.S_IFMT(mode) == stat.S_IFREG
            label = b"modules_dep_t" if path.endswith("modules.dep") else b"modules_object_t"
            return b"system_u:object_r:" + label + b":s0\0"

    archive_path = tmp_path / "modules.tar"
    with tarfile.open(archive_path, "w", format=tarfile.PAX_FORMAT) as archive:
        for path in ("kernel.ko", "modules.dep"):
            entry = recovery_validation.GuestTreeEntry(
                path=path,
                kind="regular",
                mode="0644",
                uid=0,
                gid=0,
                size=3,
                target=None,
                xattrs_supported=True,
                xattrs={"user.origin": base64.b64encode(b"keep").decode().rstrip("=")},
            )
            archive.addfile(recovery_validation._tar_info(entry), io.BytesIO(b"elf"))  # noqa: SLF001
    with archive_path.open("rb") as source:
        entries = recovery_validation._validate_archive(source)  # noqa: SLF001
    baseline = recovery_validation._manifest(entries)[1]  # noqa: SLF001
    descriptor = os.open(archive_path, os.O_RDONLY)
    try:
        target = external_boot_module._prepared_module_manifest(  # noqa: SLF001
            descriptor, "6.12.0", baseline, cast(ModuleLabelPolicy, _Policy())
        )
    finally:
        os.close(descriptor)
    assert target != baseline
    assert target.startswith("sha256:")
    labelled = [
        entry.model_copy(
            update={
                "xattrs_supported": True,
                "xattrs": {
                    **entry.xattrs,
                    "security.selinux": base64.b64encode(
                        _Policy().label(f"/lib/modules/6.12.0/{entry.path}", stat.S_IFREG | 0o644)
                    )
                    .decode()
                    .rstrip("="),
                },
            }
        )
        for entry in entries
    ]
    assert target == recovery_validation._manifest(labelled)[1]  # noqa: SLF001
    drifted = labelled[0].model_copy(update={"xattrs": {"security.selinux": "ZHJpZnQ"}})
    assert target != recovery_validation._manifest([drifted, labelled[1]])[1]  # noqa: SLF001


def test_libguestfs_tree_rejects_cross_activation_root_before_guest_call() -> None:
    guest = _GuestTreeHandle()
    with pytest.raises(ValueError, match="bound release"):
        LibguestfsAuthenticatedGuestTree(
            guest,
            binding=_BINDING,
            release="6.12.0",
            root="/lib/modules/.kdive-00000000-0000-0000-0000-000000000009-staging",
            mutable=True,
        )
    assert guest.calls == []


def _capture_guest_tree(
    tmp_path: Path,
    guest: _GuestTreeHandle,
    *,
    directory_name: str,
) -> AbsentModuleCapture | ModuleArchiveCapture:
    archive = tmp_path / directory_name
    archive.mkdir(mode=0o700)
    descriptor = os.open(archive, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        sink = RecoveryArchiveSink(
            descriptor,
            binding=_BINDING,
            release="6.12.0",
        )
    finally:
        os.close(descriptor)
    tree = LibguestfsAuthenticatedGuestTree(
        guest,
        binding=_BINDING,
        release="6.12.0",
        root="/lib/modules/6.12.0",
        mutable=False,
    )
    return RealGuestRecoveryWriter().capture(tree, "6.12.0", sink)


def test_libguestfs_tree_capture_distinguishes_present_empty_and_absent(
    tmp_path: Path,
) -> None:
    present = _capture_guest_tree(
        tmp_path,
        _GuestTreeHandle(["module.ko"]),
        directory_name="present",
    )
    empty_guest = _GuestTreeHandle([])
    empty = _capture_guest_tree(tmp_path, empty_guest, directory_name="empty")
    absent_guest = _GuestTreeHandle([], present=False)
    absent = _capture_guest_tree(tmp_path, absent_guest, directory_name="absent")

    assert isinstance(present, ModuleArchiveCapture) and present.entry_count == 1
    assert isinstance(empty, ModuleArchiveCapture) and empty.entry_count == 0
    assert isinstance(absent, AbsentModuleCapture)
    assert empty_guest.cursor_closes == 1
    assert absent_guest.tree_limits == []


def test_libguestfs_tree_order_produces_identical_recovery_identity(tmp_path: Path) -> None:
    root = "/lib/modules/6.12.0"
    stats = {
        f"{root}/kernel": {
            "st_mode": stat.S_IFDIR | 0o755,
            "st_uid": 0,
            "st_gid": 0,
            "st_size": 0,
            "st_nlink": 1,
        }
    }
    first = _capture_guest_tree(
        tmp_path,
        _GuestTreeHandle(["z.ko", "kernel", "kernel/a.ko"], stats=stats),
        directory_name="first",
    )
    second = _capture_guest_tree(
        tmp_path,
        _GuestTreeHandle(["kernel/a.ko", "z.ko", "kernel"], stats=stats),
        directory_name="second",
    )

    assert isinstance(first, ModuleArchiveCapture)
    assert isinstance(second, ModuleArchiveCapture)
    assert first.manifest == second.manifest


@pytest.mark.parametrize(
    ("entries", "reason"),
    [
        (["same", "same"], "duplicate"),
        (["../escape"], "canonical relative"),
        (["bad//name"], "canonical relative"),
    ],
)
def test_libguestfs_tree_rejects_duplicate_or_hostile_names_before_second_visit(
    tmp_path: Path,
    entries: list[str],
    reason: str,
) -> None:
    guest = _GuestTreeHandle(entries)

    with pytest.raises(ValueError, match=reason):
        _capture_guest_tree(tmp_path, guest, directory_name=reason.replace(" ", "-"))

    expected_visits = 1 if reason == "duplicate" else 0
    assert len(guest.lstat_paths) == expected_visits
    assert guest.cursor_closes == 1


def test_libguestfs_tree_rejects_hard_link_before_content_read(tmp_path: Path) -> None:
    root = "/lib/modules/6.12.0"
    guest = _GuestTreeHandle(
        ["module.ko"],
        stats={
            f"{root}/module.ko": {
                "st_mode": stat.S_IFREG | 0o600,
                "st_uid": 1,
                "st_gid": 2,
                "st_size": 3,
                "st_nlink": 2,
            }
        },
    )

    with pytest.raises(ValueError, match="hard-linked"):
        _capture_guest_tree(tmp_path, guest, directory_name="hard-link")

    assert not any(call[0] == "download" for call in guest.calls)


def test_libguestfs_tree_rejects_limit_signal_before_visiting_extra_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(external_boot_module, "MAX_ENTRIES", 2)
    guest = _GuestTreeHandle(["a", "b", "not-visited"])

    with pytest.raises(ValueError, match="entry-count"):
        _capture_guest_tree(tmp_path, guest, directory_name="over-limit")

    assert guest.tree_limits == [2]
    assert guest.lstat_paths == ["/lib/modules/6.12.0/a", "/lib/modules/6.12.0/b"]
    assert guest.cursor_closes == 1


class _ExternalIO:
    def __init__(
        self,
        metadata: LocalRecoveryMetadataV1,
        *,
        operation_fault: bool = False,
        close_fault: bool = False,
    ) -> None:
        self.metadata = metadata
        self.actions: list[str] = []
        self.tombstone = False
        self.finalized_proof: FinalizeCleanupProof | None = None
        self.cleanup_quarantine: CleanupQuarantineReceiptV1 | None = None
        self.operation_fault = operation_fault
        self.close_fault = close_fault
        self.opened: list[ExpectedOperationOwnership] = []
        self.pinned: list[ExpectedOperationOwnership] = []
        self.pin_closes = 0
        self.close_attempts = 0
        self.preparation_receipts: dict[str, ExternalBootPreparationObservation] = {}

    def open(
        self,
        authority: OpaqueProviderRef,
        expected: ExpectedOperationOwnership,
        *,
        local_timing: LocalExternalBootTimingV1 | None = None,
    ) -> _ExternalContext:
        assert local_timing is None
        assert authority == OpaqueProviderRef(ref="authority/current")
        self.opened.append(expected)
        return _ExternalContext(self)

    def open_pinned(
        self, authority: OpaqueProviderRef, expected: ExpectedOperationOwnership
    ) -> _ExternalPin:
        assert authority == OpaqueProviderRef(ref="authority/current")
        self.pinned.append(expected)
        return _ExternalPin(self)

    def observe_preparation(
        self, request: ExternalBootPreparationRequest
    ) -> ExternalBootPreparationObservation:
        return self.preparation_receipts.get(
            request.phase,
            ExternalBootPreparationObservation(
                state="absent",
                binding=request.binding,
                plan_identity=request.plan.identity,
                authority=request.authority,
                operation_identity=request.operation_identity,
            ),
        )

    def publish_preparation(
        self, receipt: ExternalBootPreparationObservation
    ) -> ExternalBootPreparationObservation:
        phase = "materialize" if receipt.state == "materialized" else "prepare"
        self.preparation_receipts[phase] = receipt
        return receipt

    def adopt_preparation(
        self,
        request: ExternalBootPreparationRequest,
        predecessor: ExternalBootPreparationRequest,
        predecessor_receipt_identity: str,
    ) -> ExternalBootPreparationObservation:
        receipt = self.observe_preparation(predecessor)
        if receipt.identity != predecessor_receipt_identity:
            raise ValueError("preparation predecessor cannot be adopted")
        adopted = receipt.model_copy(
            update={
                "authority": request.authority,
                "operation_identity": request.operation_identity,
            }
        )
        self.preparation_receipts[request.phase] = adopted
        return adopted

    def preparation_materialization(
        self, request: ExternalBootPreparationRequest
    ) -> ExternalBootMaterialization:
        receipt = self.preparation_receipts["materialize"]
        assert receipt.materialization is not None
        return receipt.materialization

    def materialize(self, plan: ExternalBootPlan) -> ExternalBootMaterialization:
        self.actions.append("materialize")
        if self.operation_fault:
            raise LookupError("operation primary")
        materialization = _materialization()
        return materialization.model_copy(update={"plan_identity": plan.identity})

    def prepare(
        self,
        materialization: ExternalBootMaterialization,
        binding: ExternalBootActivationBinding,
    ) -> LocalRecoveryMetadataV1:
        self.actions.append("prepare")
        if self.operation_fault:
            raise LookupError("operation primary")
        return self.metadata.model_copy(
            update={
                "binding": binding,
                "materialization_identity": materialization.identity,
                "plan_identity": materialization.plan_identity,
            }
        )

    def recovery_ref(self, binding: ExternalBootActivationBinding) -> OpaqueProviderRef:
        return _point(self.metadata).recovery_ref

    def reopen(self, recovery: RecoveryPoint) -> LocalRecoveryMetadataV1:
        self.actions.append("reopen")
        if self.operation_fault:
            raise LookupError("operation primary")
        return self.metadata

    def reopen_binding(self, binding: ExternalBootActivationBinding) -> LocalRecoveryMetadataV1:
        del binding
        self.actions.append("reopen")
        if self.operation_fault:
            raise LookupError("operation primary")
        return self.metadata

    def reopen_cleanup_tombstone(
        self, binding: ExternalBootActivationBinding
    ) -> CleanupTombstoneV1:
        if not self.tombstone:
            raise FileNotFoundError("tombstone.json")
        point = _point(self.metadata)
        return CleanupTombstoneV1(
            binding=binding,
            recovery_point=point,
            point_digest=recovery_point_digest(point),
        )

    def observe_state(self, metadata: LocalRecoveryMetadataV1) -> LocalObservedState:
        self.actions.append("observe-state")
        if self.operation_fault:
            raise LookupError("operation primary")
        return LocalObservedState(
            definition=metadata.source_state.definition,
            modules=metadata.source_state.modules,
            active=False,
        )

    def activate_modules(self, metadata: LocalRecoveryMetadataV1) -> None:
        self.actions.append("activate-modules")
        self.record_phase(metadata, "module-restored")

    def define_target(self, metadata: LocalRecoveryMetadataV1) -> None:
        self.actions.append("define-target")
        self.record_phase(metadata, "target-defined")

    def observe_running(self, metadata: LocalRecoveryMetadataV1) -> RunningKernelObservation:
        self.actions.append("observe-running")
        return RunningKernelObservation(
            identity={
                "architecture": "x86_64",
                "release": metadata.release,
                "gnu_build_id": "01020304",
            },
            cmdline=b"root=UUID=x",
            expected_cmdline=b"root=UUID=x",
        )

    def recover_modules(
        self, metadata: LocalRecoveryMetadataV1, acknowledged: LocalObservedState | None = None
    ) -> None:
        del acknowledged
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
        self, metadata: LocalRecoveryMetadataV1, phase: str
    ) -> LocalRecoveryMetadataV1:
        self.actions.append(f"phase:{phase}")
        self.metadata = metadata.model_copy(update={"phase": phase})
        return self.metadata

    def cleanup_complete(self, recovery: RecoveryPoint) -> bool:
        return self.tombstone

    def cleanup(self, metadata: LocalRecoveryMetadataV1, point_digest: str) -> None:
        self.actions.append("cleanup")
        self.tombstone = True

    def finalize_tombstone(self, recovery: RecoveryPoint, proof: FinalizeCleanupProof) -> None:
        self.actions.append("finalize")
        self.finalized_proof = proof
        self.tombstone = False
        self.cleanup_quarantine = None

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


class _ExternalContext:
    def __init__(self, operation: _ExternalIO) -> None:
        self.operation = operation

    def __enter__(self) -> _ExternalIO:
        return self.operation

    def __exit__(self, exc_type: object, exc: BaseException | None, traceback: object) -> None:
        del exc_type, traceback
        self.operation.close_attempts += 1
        if self.operation.close_fault:
            close_error = OSError("close secondary")
            if exc is None:
                raise close_error
            exc.add_note(f"cleanup failed: {close_error!r}")


class _ExternalPin:
    def __init__(self, io: _ExternalIO) -> None:
        self.io = io

    def __enter__(self) -> None:
        return None

    def __exit__(self, exc_type: object, exc: BaseException | None, traceback: object) -> None:
        del exc_type, exc, traceback
        self.io.pin_closes += 1


def _cleanup_proof_for(point: RecoveryPoint) -> FinalizeCleanupProof:
    return FinalizeCleanupProof(
        point_digest=recovery_point_digest(point),
        binding=point.binding,
        operation_id="cleanup-operation",
        attempt_id="00000000-0000-0000-0000-000000000099",
        journal_sequence=9,
        journal_digest="sha256:" + "9" * 64,
        phase="mutation-started",
    )


def test_local_quarantine_adopt_and_delete_are_exact_and_durable() -> None:
    authority = OpaqueProviderRef(ref="authority/current")
    point = _point(_metadata("recovered"))

    adopt_io = _ExternalIO(_metadata("recovered"))
    adopt_ports = LocalLibvirtExternalBoot(adopt_io)
    adopt_ports.record_cleanup_quarantine(point, _cleanup_proof_for(point), authority)
    adopted_binding = adopt_ports.quarantined_objects(point.binding, authority)[0].binding
    before_adopt = adopt_ports.observe_object(adopted_binding, authority)
    adopted = adopt_ports.adopt_object(adopted_binding, authority, before_adopt.observed_digest)
    assert adopted.present and adopted.managed
    assert adopt_ports.quarantined_objects(point.binding, authority) == ()

    delete_io = _ExternalIO(_metadata("recovered"))
    delete_ports = LocalLibvirtExternalBoot(delete_io)
    delete_ports.record_cleanup_quarantine(point, _cleanup_proof_for(point), authority)
    deleted_binding = delete_ports.quarantined_objects(point.binding, authority)[0].binding
    before_delete = delete_ports.observe_object(deleted_binding, authority)
    deleted = delete_ports.delete_recovery_object(
        deleted_binding, authority, before_delete.observed_digest
    )
    assert not deleted.present and not deleted.managed
    assert delete_io.finalized_proof == _cleanup_proof_for(point)


def _exercise_port(method: str, ports: LocalLibvirtExternalBoot, io: _ExternalIO) -> None:
    authority = OpaqueProviderRef(ref="authority/current")
    point = _point(io.metadata)
    if method == "materialize":
        ports.materialize(_plan(), authority)
    elif method == "prepare":
        materialization = _materialization().model_copy(
            update={"plan_identity": io.metadata.plan_identity}
        )
        ports.prepare(materialization, io.metadata.binding, authority)
    elif method == "activate":
        ports.activate(point, authority)
    elif method == "observe":
        io.metadata = io.metadata.model_copy(update={"phase": "target-defined"})
        ports.observe(_point(io.metadata), authority)
    elif method == "recover":
        io.metadata = io.metadata.model_copy(update={"phase": "target-defined"})
        ports.recover(_point(io.metadata), authority)
    else:
        io.metadata = io.metadata.model_copy(update={"phase": "recovered"})
        ports.cleanup(_point(io.metadata), authority)


@pytest.mark.parametrize(
    "method", ["materialize", "prepare", "activate", "observe", "recover", "cleanup"]
)
def test_real_adapter_opens_and_closes_one_operation_per_public_call(method: str) -> None:
    io = _ExternalIO(_metadata())

    _exercise_port(method, LocalLibvirtExternalBoot(io), io)

    assert len(io.opened) == 1
    assert io.close_attempts == 1


@pytest.mark.parametrize(
    "method", ["materialize", "prepare", "activate", "observe", "recover", "cleanup"]
)
def test_real_adapter_preserves_operation_error_when_close_also_fails(method: str) -> None:
    io = _ExternalIO(_metadata(), operation_fault=True, close_fault=True)

    with pytest.raises(LookupError, match="operation primary") as raised:
        _exercise_port(method, LocalLibvirtExternalBoot(io), io)

    assert raised.value.__notes__ == ["cleanup failed: OSError('close secondary')"]
    assert len(io.opened) == 1
    assert io.close_attempts == 1


@pytest.mark.parametrize(
    "method", ["materialize", "prepare", "activate", "observe", "recover", "cleanup"]
)
def test_real_adapter_surfaces_close_fault_after_success(method: str) -> None:
    io = _ExternalIO(_metadata(), close_fault=True)

    with pytest.raises(OSError, match="close secondary"):
        _exercise_port(method, LocalLibvirtExternalBoot(io), io)

    assert len(io.opened) == 1
    assert io.close_attempts == 1


@pytest.mark.parametrize(
    "method", ["materialize", "prepare", "activate", "observe", "recover", "cleanup"]
)
def test_real_adapter_closes_operation_on_coordinator_validation_failure(method: str) -> None:
    io = _ExternalIO(_metadata())
    ports = LocalLibvirtExternalBoot(io)
    authority = OpaqueProviderRef(ref="authority/current")
    point = _point(io.metadata)

    with pytest.raises(ValueError):
        if method == "materialize":
            plan = _plan()
            original = io.materialize
            io.materialize = lambda value: original(value).model_copy(  # ty: ignore[invalid-assignment]
                update={"provider_kind": "foreign"}
            )
            ports.materialize(plan, authority)
        elif method == "prepare":
            materialization = _materialization().model_copy(
                update={
                    "ownership": _materialization().ownership.model_copy(
                        update={"system_id": str(UUID(int=9))}
                    )
                }
            )
            ports.prepare(materialization, _BINDING, authority)
        elif method == "activate":
            crossed = point.model_copy(update={"plan_identity": "sha256:" + "f" * 64})
            ports.activate(crossed, authority)
        elif method == "observe":
            ports.observe(point, authority)
        elif method == "recover":
            crossed = point.model_copy(update={"plan_identity": "sha256:" + "f" * 64})
            ports.recover(crossed, authority)
        else:
            ports.cleanup(point, authority)

    assert len(io.opened) == 1
    assert io.close_attempts == 1


class _RealPreparation:
    def __init__(self, metadata: LocalRecoveryMetadataV1, root: Path) -> None:
        self.metadata = metadata
        self.root = root
        self.actions: list[str] = []
        self.inspect_allowed = True
        self.work_fault = False

    def materialize(self, plan: ExternalBootPlan, session: object) -> ExternalBootMaterialization:
        del plan, session
        raise AssertionError("not used")

    def inspect_prepare(
        self,
        materialization: ExternalBootMaterialization,
        binding: ExternalBootActivationBinding,
        inspection: PersistentDomainInspection,
        session: object,
    ) -> LocalPreStopIntentV1:
        del materialization, binding, inspection, session
        if not self.inspect_allowed:
            raise AssertionError("reinspected")
        self.actions.append("inspect")
        return _pre_stop(self.metadata)


class _RealSession:
    def __init__(self, preparation: _RealPreparation) -> None:
        self.preparation = preparation
        self.close_attempts = 0
        self.close_fault = False
        self.guest_fault = False
        self.stops: list[str] = []
        self.inspection = PersistentDomainInspection(
            xml=preparation.metadata.source_xml.encode(),
            active=preparation.metadata.prior_power == "running",
            definition_identity=preparation.metadata.source_definition,
            source_boot_identity=preparation.metadata.source_boot,
            domain_name=f"kdive-{preparation.metadata.binding.system_id}",
            overlay=OverlayIdentity(1, 2),
        )
        self.guest_handle = _GuestTreeHandle([], present=False)
        self.projection = _projection()

    def reopen_projection(self, artifact: OpaqueProviderRef) -> TargetProjectionV1:
        del artifact
        return self.projection

    def inspect_persistent_definition(
        self, *, projected: bool = False
    ) -> PersistentDomainInspection:
        del projected
        return self.inspection

    def stop_and_require_inactive(self, *, mode: str) -> None:
        self.stops.append(mode)
        reference = _point(self.preparation.metadata).recovery_ref
        with RecoveryMetadataStore(self.preparation.root) as store:
            store.reopen_pre_stop(reference, self.preparation.metadata.binding)
        self.preparation.actions.append("first-mutation")

    @contextmanager
    def guest(self) -> Generator[_GuestTreeHandle]:
        if self.guest_fault:
            raise LookupError("guest open primary")
        yield self.guest_handle

    def observe_running(self) -> RunningKernelObservation:
        return RunningKernelObservation(
            identity={
                "architecture": "x86_64",
                "release": self.preparation.metadata.release,
                "gnu_build_id": "01020304",
            },
            cmdline=b"root=UUID=x",
            expected_cmdline=b"root=UUID=x",
        )

    def define_xml(self, xml: str, *, projected: bool = False) -> None:
        del projected
        self.preparation.actions.append(f"define:{xml}")

    def restore_power(self) -> None:
        self.preparation.actions.append("power")

    def readiness(self) -> ReadinessResult:
        self.preparation.actions.append("readiness")
        return ReadinessResult(True, True)

    def cleanup_payloads(self, metadata: LocalRecoveryMetadataV1) -> None:
        assert metadata.binding == self.preparation.metadata.binding
        self.preparation.actions.append("cleanup")

    def close(self) -> None:
        self.close_attempts += 1
        if self.close_fault:
            raise OSError("session close")


class _ProcessLost(BaseException):
    pass


def test_pre_stop_abort_restores_running_source_before_removing_partial(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata().model_copy(update={"prior_power": "running"})
    intent = _pre_stop(metadata)
    with RecoveryMetadataStore(root) as store:
        store.publish_pre_stop(intent)
    preparation = _RealPreparation(metadata, root)
    session = _RealSession(preparation)
    session.inspection = replace(session.inspection, active=False)
    operation = external_boot_module._RealLocalExternalBootOperation(
        root,
        cast(external_boot_module.LocalExternalBootMaterializer, preparation),
        cast(RealGuestRecoveryWriter, object()),
        cast(external_boot_module.LocalExternalBootSession, session),
        32 * 1024**3,
    )

    result = operation.abort_preparation(
        _BINDING,
        metadata.plan_identity,
        metadata.source_boot,
        metadata.target_boot,
        OpaqueProviderRef(ref="authority/current"),
    )

    assert result == "removed"
    assert preparation.actions == ["power", "readiness"]
    with RecoveryMetadataStore(root) as store:
        assert (
            store.inspect_abortable_partial(
                _BINDING,
                metadata.plan_identity,
                OpaqueProviderRef(ref="authority/current"),
            )
            == "absent"
        )


def test_system_teardown_partial_abort_derives_identities_from_private_intent(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata().model_copy(update={"prior_power": "running"})
    with RecoveryMetadataStore(root) as store:
        store.publish_pre_stop(_pre_stop(metadata))
    preparation = _RealPreparation(metadata, root)
    session = _RealSession(preparation)
    session.inspection = replace(session.inspection, active=False)
    operation = external_boot_module._RealLocalExternalBootOperation(
        root,
        cast(external_boot_module.LocalExternalBootMaterializer, preparation),
        cast(RealGuestRecoveryWriter, object()),
        cast(external_boot_module.LocalExternalBootSession, session),
        32 * 1024**3,
    )

    result = operation.abort_system_teardown_preparation(
        _BINDING, metadata.plan_identity, OpaqueProviderRef(ref="authority/current")
    )

    assert result == "removed"
    # #2898: the System is being torn down, so its prior running power is not restored.
    assert preparation.actions == []
    with RecoveryMetadataStore(root) as store:
        assert (
            store.inspect_abortable_partial(
                _BINDING,
                metadata.plan_identity,
                OpaqueProviderRef(ref="authority/current"),
            )
            == "absent"
        )


@pytest.mark.parametrize(
    ("residue", "pre_stop", "expected"),
    [(None, False, "absent"), ("kernel", False, "absent"), (None, True, "removed")],
)
def test_system_teardown_abort_prunes_only_empty_activation_parents(
    tmp_path: Path, residue: str | None, pre_stop: bool, expected: str
) -> None:
    """A session opened after cleanup re-created empty parents; the abort prunes them (#2898)."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata().model_copy(update={"prior_power": "inactive"})
    if pre_stop:
        with RecoveryMetadataStore(root) as store:
            store.publish_pre_stop(_pre_stop(metadata))
    system = root / _BINDING.system_id
    activation = system / _BINDING.run_id / _BINDING.activation_id
    activation.mkdir(mode=0o700, parents=True)
    for directory in (system, system / _BINDING.run_id):
        directory.chmod(0o700)
    if residue is not None:
        (activation / residue).write_bytes(b"foreign")
    preparation = _RealPreparation(metadata, root)
    operation = external_boot_module._RealLocalExternalBootOperation(
        root,
        cast(external_boot_module.LocalExternalBootMaterializer, preparation),
        cast(RealGuestRecoveryWriter, object()),
        cast(external_boot_module.LocalExternalBootSession, _RealSession(preparation)),
        32 * 1024**3,
    )

    result = operation.abort_system_teardown_preparation(
        _BINDING, metadata.plan_identity, OpaqueProviderRef(ref="authority/current")
    )

    assert result == expected
    assert preparation.actions == []
    with RecoveryMetadataStore(root) as store:
        assert store.exact_recovery_absence(_BINDING) is (residue is None)
    assert system.exists() is (residue is not None)
    if residue is not None:
        assert (activation / residue).read_bytes() == b"foreign"


def _abort_operation(
    root: Path, metadata: LocalRecoveryMetadataV1
) -> tuple[external_boot_module._RealLocalExternalBootOperation, _RealPreparation]:
    preparation = _RealPreparation(metadata, root)
    session = _RealSession(preparation)
    session.inspection = replace(session.inspection, active=False)
    operation = external_boot_module._RealLocalExternalBootOperation(
        root,
        cast(external_boot_module.LocalExternalBootMaterializer, preparation),
        cast(RealGuestRecoveryWriter, object()),
        cast(external_boot_module.LocalExternalBootSession, session),
        32 * 1024**3,
    )
    return operation, preparation


@pytest.mark.parametrize("system_teardown", [True, False])
def test_teardown_abort_finishes_finalization_interrupted_before_rmdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system_teardown: bool
) -> None:
    """#2927: a crash after the tombstone unlink leaves only the empty exact directory."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    point = _point(metadata)
    proof = FinalizeCleanupProof(
        point_digest=recovery_point_digest(point),
        binding=point.binding,
        operation_id="00000000-0000-0000-0000-000000000004",
        attempt_id="00000000-0000-0000-0000-000000000005",
        journal_sequence=7,
        journal_digest="sha256:" + "4" * 64,
        phase="mutation-started",
    )
    original_rmdir = external_boot_module.os.rmdir
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
        store.publish_tombstone(reference, metadata.binding, metadata, proof.point_digest)
        name = recovery_directory_name(reference, point.binding)

        def crash_before_rmdir(path: str, *, dir_fd: int) -> None:
            if path == name:
                raise OSError("crashed before rmdir")
            original_rmdir(path, dir_fd=dir_fd)

        monkeypatch.setattr(external_boot_module.os, "rmdir", crash_before_rmdir)
        with pytest.raises(OSError, match="crashed before rmdir"):
            store.finalize_tombstone(reference, point, proof)
        monkeypatch.setattr(external_boot_module.os, "rmdir", original_rmdir)
        with pytest.raises(FileNotFoundError):
            store.reopen(reference, point.binding)
        with pytest.raises(FileNotFoundError):
            store.reopen_tombstone(reference, point.binding)
    assert list((root / name).iterdir()) == []
    operation, preparation = _abort_operation(root, metadata)
    authority = OpaqueProviderRef(ref="authority/current")

    if system_teardown:
        result = operation.abort_system_teardown_preparation(
            _BINDING, metadata.plan_identity, authority
        )
    else:
        result = operation.abort_preparation(
            _BINDING, metadata.plan_identity, metadata.source_boot, metadata.target_boot, authority
        )

    assert result == "absent"
    assert preparation.actions == []
    assert not (root / name).exists()
    assert operation.recovery_is_absent(_BINDING)


@pytest.mark.parametrize("residue", ["file", "directory"])
def test_teardown_abort_refuses_a_nonempty_complete_recovery_directory(
    tmp_path: Path, residue: str
) -> None:
    """Only an empty complete directory is interrupted finalization; any entry stays (#2927)."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    recovery = root / recovery_directory_name(_point(metadata).recovery_ref, _BINDING)
    recovery.mkdir(mode=0o700)
    if residue == "file":
        (recovery / "foreign").write_bytes(b"foreign")
    else:
        (recovery / "foreign").mkdir(mode=0o700)
    operation, preparation = _abort_operation(root, metadata)

    result = operation.abort_system_teardown_preparation(
        _BINDING, metadata.plan_identity, OpaqueProviderRef(ref="authority/current")
    )

    assert result == "not-partial"
    assert preparation.actions == []
    assert [path.name for path in recovery.iterdir()] == ["foreign"]
    assert not operation.recovery_is_absent(_BINDING)


@pytest.mark.parametrize(
    "interrupted_name",
    [
        ".modules.tar.partial",
        "modules.tar",
        ".intent.initial",
        "intent.json",
        "preparation-result.json",
    ],
)
def test_partial_abort_retries_each_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted_name: str
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata().model_copy(update={"prior_power": "inactive"})
    request = _preparation_request("materialize")
    receipt = ExternalBootPreparationObservation(
        state="materialized",
        binding=request.binding,
        plan_identity=request.plan.identity,
        authority=request.authority,
        operation_identity=request.operation_identity,
        materialization=_materialization().model_copy(
            update={"plan_identity": request.plan.identity}
        ),
    )
    intent = _pre_stop(metadata).model_copy(update={"plan_identity": request.plan.identity})
    with RecoveryMetadataStore(root) as store:
        store.publish_preparation(receipt)
        store.publish_pre_stop(intent)
    partial = root / f".{_BINDING.system_id}.{_BINDING.activation_id}.partial"
    for name in ("modules.tar", ".modules.tar.partial", ".intent.initial"):
        (partial / name).write_bytes(b"residue")
        (partial / name).chmod(0o600)
    preparation = _RealPreparation(metadata, root)
    session = _RealSession(preparation)
    session.inspection = replace(session.inspection, active=False)
    operation = external_boot_module._RealLocalExternalBootOperation(
        root,
        cast(external_boot_module.LocalExternalBootMaterializer, preparation),
        cast(RealGuestRecoveryWriter, object()),
        cast(external_boot_module.LocalExternalBootSession, session),
        32 * 1024**3,
    )
    original_unlink = external_boot_module.os.unlink
    interrupted = False

    def fail_once(name: str, *, dir_fd: int) -> None:
        nonlocal interrupted
        if name == interrupted_name and not interrupted:
            interrupted = True
            raise OSError("interrupted unlink")
        original_unlink(name, dir_fd=dir_fd)

    monkeypatch.setattr(external_boot_module.os, "unlink", fail_once)
    with pytest.raises(OSError, match="interrupted unlink"):
        operation.abort_preparation(
            _BINDING,
            request.plan.identity,
            metadata.source_boot,
            metadata.target_boot,
            request.authority,
        )
    assert interrupted
    assert (
        operation.abort_preparation(
            _BINDING,
            request.plan.identity,
            metadata.source_boot,
            metadata.target_boot,
            request.authority,
        )
        == "removed"
    )
    assert not partial.exists()


class _RestartFaults:
    def __init__(self) -> None:
        self.actions: list[str] = []
        self.failures: dict[str, str] = {}
        self.counts: dict[str, int] = {}

    def run(self, name: str, effect: Callable[[], object] | None = None) -> object | None:
        occurrence = self.counts.get(name, 0) + 1
        self.counts[name] = occurrence
        action = f"{name}#{occurrence}"
        self.actions.append(action)
        failure = self.failures.pop(action, None)
        if failure == "os-before":
            raise OSError(f"{action} failed before effect")
        if failure == "before":
            raise _ProcessLost(f"{action} failed before effect")
        result = effect() if effect is not None else None
        if failure == "os-after":
            raise OSError(f"{action} failed after effect")
        if failure == "after":
            raise _ProcessLost(f"{action} failed after effect")
        return result


class _RestartGuest(_GuestTreeHandle):
    def __init__(
        self,
        faults: _RestartFaults,
        states: dict[str, PresentComponentState],
    ) -> None:
        super().__init__([])
        self.faults = faults
        self.states = states
        # Regular files and directories under /usr/lib/debug (#3130), apart from module trees.
        self.files: dict[str, bytes] = {}
        self.directories: set[str] = {"/usr/lib/debug", "/usr/lib/debug/lib"}
        self.paths: list[str] = []
        self.free_bytes = 1 << 50

    def exists(self, path: str) -> int:
        self.paths.append(path)
        return int(path in self.states or path in self.files or path in self.directories)

    def is_dir(self, path: str, *, followsymlinks: bool) -> int:
        del followsymlinks
        return int(path in self.states or path in self.directories)

    def statvfs(self, path: str) -> dict[str, int]:
        return {"bavail": self.free_bytes // 4096, "blocks": 1 << 40, "frsize": 4096}

    def lstatns(self, path: str) -> dict[str, int]:
        if path not in self.files:
            return super().lstatns(path)
        return {
            "st_mode": stat.S_IFREG | 0o644,
            "st_uid": 0,
            "st_gid": 0,
            "st_size": len(self.files[path]),
            "st_nlink": 1,
        }

    def checksum(self, csumtype: str, path: str) -> str:
        assert csumtype == "sha256"
        return hashlib.sha256(self.files[path]).hexdigest()

    def is_symlink(self, path: str) -> int:
        del path
        return 0

    def upload_projection_artifact(self, artifact: OpaqueProviderRef, path: str) -> None:
        assert artifact.ref.endswith("/debuginfo")
        self.faults.run("upload-debuginfo", lambda: self.files.__setitem__(path, _DEBUGINFO))

    def mkdir(self, path: str) -> None:
        def effect() -> None:
            if path.startswith("/usr/lib/debug"):
                self.directories.add(path)

        self.faults.run("mkdir", effect)

    def mv(self, source: str, destination: str) -> None:
        def effect() -> None:
            if source in self.files:
                self.files[destination] = self.files.pop(source)
            else:
                self.states[destination] = self.states.pop(source)

        self.faults.run(f"move:{Path(source).name}->{Path(destination).name}", effect)

    def rm_rf(self, path: str) -> None:
        def effect() -> None:
            self.states.pop(path, None)
            self.files.pop(path, None)

        self.faults.run(f"remove:{Path(path).name}", effect)

    def sync(self) -> None:
        self.faults.run("sync")


class _RestartWriter:
    def __init__(
        self,
        guest: _RestartGuest,
        *,
        install_state: PresentComponentState,
        restore_state: PresentComponentState | None,
    ) -> None:
        self._guest = guest
        self._install_state = install_state
        self._restore_state = restore_state

    def capture(
        self,
        tree: AuthenticatedGuestTree,
        release: str,
        sink: RecoveryArchiveSink,
    ) -> AbsentModuleCapture:
        del tree, release
        sink.close()
        raise AssertionError("not used")

    @staticmethod
    def _root(tree: AuthenticatedGuestTree) -> str:
        return cast(str, vars(tree)["_root"])

    def observe(self, tree: AuthenticatedGuestTree, release: str) -> ComponentState:
        del release
        return self._guest.states.get(self._root(tree), AbsentComponentState())

    def install(
        self,
        tree: AuthenticatedGuestTree,
        release: str,
        source: KernelBundleSource,
    ) -> str:
        del release
        source.close()
        self._guest.faults.run(
            "install",
            lambda: self._guest.states.__setitem__(self._root(tree), self._install_state),
        )
        return self._install_state.manifest

    def restore(
        self,
        tree: AuthenticatedGuestTree,
        release: str,
        capture: AbsentModuleCapture | ModuleArchiveCapture,
        source: RecoveryArchiveSource,
    ) -> str:
        del release, capture
        source.close()
        tree.prepare_restore(iter(()))
        restore_state = self._restore_state
        assert restore_state is not None
        self._guest.faults.run(
            "restore",
            lambda: self._guest.states.__setitem__(self._root(tree), restore_state),
        )
        return restore_state.manifest


class _RestartSession(_RealSession):
    def __init__(
        self,
        preparation: _RealPreparation,
        guest: _RestartGuest,
        artifact: Path,
    ) -> None:
        super().__init__(preparation)
        self.guest_handle = guest
        self.faults = guest.faults
        self.xml = preparation.metadata.source_xml
        self.active = False
        self.artifact = artifact
        self.readiness_result = ReadinessResult(True, True, None)
        self.running_observation = RunningKernelObservation(
            identity={
                "architecture": "x86_64",
                "release": preparation.metadata.release,
                "gnu_build_id": "01020304",
            },
            cmdline=b"root=UUID=x",
            expected_cmdline=b"root=UUID=x",
        )

    def inspect_persistent_definition(
        self, *, projected: bool = False
    ) -> PersistentDomainInspection:
        del projected
        return replace(
            self.inspection,
            xml=self.xml.encode(),
            active=self.active,
        )

    def require_inactive(self) -> None:
        if self.active:
            raise RuntimeError("domain must be inactive")

    def stop_and_require_inactive(self, *, mode: str) -> None:
        self.stops.append(mode)
        self.faults.run("stop", lambda: setattr(self, "active", False))
        self.require_inactive()

    def open_artifact(self, name: str, flags: int, mode: int = 0o600) -> int:
        del name, mode
        return os.open(self.artifact, flags)

    def open_projection_artifact(self, artifact: OpaqueProviderRef, flags: int) -> int:
        owner = ActivationOwnership(system_id=_BINDING.system_id, run_id=_BINDING.run_id)
        recovery_store_module._artifact_ref_parts(artifact, owner, _BINDING.activation_id)
        return os.open(self.artifact, flags)

    @contextmanager
    def guest(self) -> Generator[_RestartGuest]:
        self.require_inactive()
        yield cast(_RestartGuest, self.guest_handle)

    def define_xml(self, xml: str, *, projected: bool = False) -> None:
        del projected
        self.require_inactive()
        self.faults.run("define", lambda: setattr(self, "xml", xml))

    def start(self) -> None:
        self.faults.run("start", lambda: setattr(self, "active", True))

    def readiness(self) -> ReadinessResult:
        self.faults.run("readiness")
        return self.readiness_result

    def observe_running(self) -> RunningKernelObservation:
        return self.running_observation

    def cleanup_payloads(self, metadata: LocalRecoveryMetadataV1) -> None:
        self.faults.run("cleanup-payloads", lambda: _RealSession.cleanup_payloads(self, metadata))


def _restart_fixture(
    tmp_path: Path,
    *,
    phase: RecoveryPhase,
    source_present: bool,
    prior_power: str = "running",
    xml: str = _SOURCE_XML,
    active: bool = False,
    debuginfo: tuple[ComponentState, PresentComponentState] | None = None,
) -> tuple[
    LocalLibvirtExternalBoot,
    LocalRecoveryMetadataV1,
    _RestartSession,
    _RestartGuest,
    Path,
]:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    artifact = tmp_path / "modules"
    artifact.write_bytes(b"bundle")
    artifact.chmod(0o600)
    target = PresentComponentState(manifest="sha256:" + "3" * 64)
    source = PresentComponentState(manifest="sha256:" + "4" * 64)
    capture: AbsentModuleCapture | ModuleArchiveCapture
    if source_present:
        archive = b"recovery"
        capture = ModuleArchiveCapture(
            manifest=source.manifest,
            entry_count=0,
            uncompressed_bytes=0,
            archive_sha256="sha256:" + hashlib.sha256(archive).hexdigest(),
            archive_bytes=len(archive),
        )
        source_modules: ComponentState = source
    else:
        archive = b""
        capture = AbsentModuleCapture()
        source_modules = AbsentComponentState()
    metadata = _metadata(phase).model_copy(
        update={
            "capture": capture,
            "materialized_modules": OpaqueProviderRef(
                ref=(
                    f"local-artifact-v2/{_BINDING.system_id}/{_BINDING.run_id}/"
                    f"{_BINDING.activation_id}/{'a' * 64}/modules"
                )
            ),
            "materialized_modules_sha256": (
                "sha256:" + hashlib.sha256(artifact.read_bytes()).hexdigest()
            ),
            "materialized_modules_bytes": artifact.stat().st_size,
            "prior_power": prior_power,
            "source_state": ProviderStateIdentity(
                definition=_metadata().source_state.definition,
                modules=source_modules,
                debuginfo=None if debuginfo is None else debuginfo[0],
            ),
            "target_state": ProviderStateIdentity(
                definition=_metadata().target_state.definition,
                modules=target,
                debuginfo=None if debuginfo is None else debuginfo[1],
            ),
        }
    )
    live = f"/lib/modules/{metadata.release}"
    target_live = phase in {"module-restored", "target-defined"}
    states = {live: target if target_live else source}
    if not source_present and not target_live:
        states = {}
    faults = _RestartFaults()
    guest = _RestartGuest(faults, states)
    preparation = _RealPreparation(metadata, root)
    session = _RestartSession(preparation, guest, artifact)
    session.xml = xml
    session.active = active
    writer = _RestartWriter(
        guest,
        install_state=target,
        restore_state=source if source_present else None,
    )
    factory = cast(LocalExternalBootSessionFactory, _RealSessionFactory(session))
    io = RealLocalExternalBootIO(
        root,
        preparation,
        writer,
        lambda _authority: cast(LocalExternalBootOperationLease, object()),
        factory,
        32 * 1024**3,
    )
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
    if source_present:
        directory = root / recovery_directory_name(reference, metadata.binding)
        recovery_archive = directory / "modules.tar"
        recovery_archive.write_bytes(archive)
        recovery_archive.chmod(0o600)
    return LocalLibvirtExternalBoot(io), metadata, session, guest, root


class _FreshRestartHarness:
    def __init__(
        self,
        ports: LocalLibvirtExternalBoot,
        metadata: LocalRecoveryMetadataV1,
        session: _RestartSession,
        guest: _RestartGuest,
        root: Path,
    ) -> None:
        self._ports = ports
        self.metadata = metadata
        self.sessions = [session]
        self.guest = guest
        self.root = root
        self._invocations = 0

    @classmethod
    def create(
        cls,
        tmp_path: Path,
        *,
        phase: RecoveryPhase,
        source_present: bool,
        prior_power: str = "running",
        xml: str = _SOURCE_XML,
        active: bool = False,
        debuginfo: tuple[ComponentState, PresentComponentState] | None = None,
    ) -> _FreshRestartHarness:
        return cls(
            *_restart_fixture(
                tmp_path,
                phase=phase,
                source_present=source_present,
                prior_power=prior_power,
                xml=xml,
                active=active,
                debuginfo=debuginfo,
            )
        )

    @property
    def faults(self) -> _RestartFaults:
        return self.guest.faults

    @property
    def point(self) -> RecoveryPoint:
        return _point(self.metadata)

    def activate(self, point: RecoveryPoint | None = None) -> None:
        ports = self._fresh_ports()
        ports.activate(point or self.point, OpaqueProviderRef(ref="authority/current"))

    def recover(self) -> None:
        ports = self._fresh_ports()
        ports.recover(self.point, OpaqueProviderRef(ref="authority/current"))

    def cleanup(self) -> None:
        ports = self._fresh_ports()
        ports.cleanup(self.point, OpaqueProviderRef(ref="authority/current"))

    def finalize(self, proof: FinalizeCleanupProof) -> None:
        ports = self._fresh_ports()
        ports.finalize_cleanup_tombstone(
            self.point,
            proof,
            OpaqueProviderRef(ref="authority/authenticated-by-2140"),
        )

    @property
    def session(self) -> _RestartSession:
        return self.sessions[-1]

    def discard_process(self) -> None:
        self._invocations = max(self._invocations, 1)

    def _fresh_ports(self) -> LocalLibvirtExternalBoot:
        if self._invocations == 0:
            self._invocations += 1
            return self._ports
        previous = self.sessions[-1]
        session = _RestartSession(previous.preparation, self.guest, previous.artifact)
        session.xml = previous.xml
        session.active = previous.active
        session.readiness_result = previous.readiness_result
        session.running_observation = previous.running_observation
        writer = _RestartWriter(
            self.guest,
            install_state=cast(PresentComponentState, self.metadata.target_state.modules),
            restore_state=(
                self.metadata.source_state.modules
                if isinstance(self.metadata.source_state.modules, PresentComponentState)
                else None
            ),
        )
        io = RealLocalExternalBootIO(
            self.root,
            previous.preparation,
            writer,
            lambda _authority: cast(LocalExternalBootOperationLease, object()),
            cast(LocalExternalBootSessionFactory, _RealSessionFactory(session)),
            32 * 1024**3,
        )
        self.sessions.append(session)
        self._invocations += 1
        return LocalLibvirtExternalBoot(io)


def test_crash_retry_recreates_real_adapter_from_durable_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _FreshRestartHarness.create(
        tmp_path,
        phase="pre-stop-intent",
        source_present=True,
    )
    _record_phase_faults(monkeypatch, harness.faults)
    harness.faults.failures["phase:move-ready#1"] = "after"

    with pytest.raises(_ProcessLost, match="phase:move-ready#1 failed after effect"):
        harness.activate()
    harness.activate()

    assert len(harness.sessions) == 2
    assert harness.sessions[0] is not harness.sessions[1]
    with RecoveryMetadataStore(harness.root) as store:
        assert store.reopen(harness.point.recovery_ref, harness.metadata.binding).phase == (
            "target-defined"
        )


def _recovery_root_snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@pytest.mark.parametrize(
    "crossed",
    [
        lambda point: point.model_copy(update={"plan_identity": "sha256:" + "f" * 64}),
        lambda point: point.model_copy(
            update={
                "binding": point.binding.model_copy(
                    update={"system_id": "00000000-0000-0000-0000-000000000099"}
                )
            }
        ),
        lambda point: point.model_copy(
            update={
                "binding": point.binding.model_copy(
                    update={"run_id": "00000000-0000-0000-0000-000000000099"}
                )
            }
        ),
        lambda point: point.model_copy(
            update={
                "binding": point.binding.model_copy(
                    update={"activation_id": "00000000-0000-0000-0000-000000000099"}
                )
            }
        ),
    ],
)
def test_fresh_adapter_rejects_crossed_point_before_mutation(
    tmp_path: Path,
    crossed: Callable[[RecoveryPoint], RecoveryPoint],
) -> None:
    harness = _FreshRestartHarness.create(
        tmp_path,
        phase="pre-stop-intent",
        source_present=True,
    )
    harness.discard_process()
    before_root = _recovery_root_snapshot(harness.root)
    before_guest = dict(harness.guest.states)

    with pytest.raises((FileNotFoundError, ValueError)):
        harness.activate(crossed(harness.point))

    assert _recovery_root_snapshot(harness.root) == before_root
    assert harness.guest.states == before_guest
    assert harness.faults.actions == []


@pytest.mark.parametrize("substituted_name", ["live", "staging", "old"])
def test_fresh_adapter_rejects_substituted_three_name_layout_without_mutation(
    tmp_path: Path,
    substituted_name: str,
) -> None:
    harness = _FreshRestartHarness.create(
        tmp_path,
        phase="move-ready",
        source_present=True,
    )
    harness.discard_process()
    live = f"/lib/modules/{harness.metadata.release}"
    names = {
        "live": live,
        "staging": f"/lib/modules/{_STAGING_NAME}",
        "old": f"/lib/modules/{_OLD_NAME}",
    }
    harness.guest.states[names[substituted_name]] = PresentComponentState(
        manifest="sha256:" + "f" * 64
    )
    before_root = _recovery_root_snapshot(harness.root)
    before_guest = dict(harness.guest.states)

    with pytest.raises(ValueError, match="conflict"):
        harness.activate()

    assert _recovery_root_snapshot(harness.root) == before_root
    assert harness.guest.states == before_guest
    assert harness.faults.actions == []


def test_fresh_adapter_rejects_malformed_durable_evidence_before_mutation(
    tmp_path: Path,
) -> None:
    harness = _FreshRestartHarness.create(
        tmp_path,
        phase="pre-stop-intent",
        source_present=True,
    )
    harness.discard_process()
    evidence = harness.root / recovery_directory_name(
        harness.point.recovery_ref, harness.metadata.binding
    )
    (evidence / "intent.json").write_bytes(b"{")
    before_root = _recovery_root_snapshot(harness.root)
    before_guest = dict(harness.guest.states)

    with pytest.raises(ValueError):
        harness.activate()

    assert _recovery_root_snapshot(harness.root) == before_root
    assert harness.guest.states == before_guest
    assert harness.faults.actions == []


@pytest.mark.parametrize("source_present", [True, False])
def test_real_activation_publishes_exact_target_and_restores_prior_power(
    tmp_path: Path,
    source_present: bool,
) -> None:
    ports, metadata, session, guest, root = _restart_fixture(
        tmp_path,
        phase="pre-stop-intent",
        source_present=source_present,
    )

    ports.activate(_point(metadata), OpaqueProviderRef(ref="authority/current"))

    live = f"/lib/modules/{metadata.release}"
    assert guest.states == {live: metadata.target_state.modules}
    assert session.xml == metadata.target_xml
    assert session.active
    with RecoveryMetadataStore(root) as store:
        reopened = store.reopen(_point(metadata).recovery_ref, metadata.binding)
        assert reopened.phase == "target-defined"


def test_label_write_failure_stops_activation_before_live_module_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ports, metadata, _session, guest, root = _restart_fixture(
        tmp_path, phase="pre-stop-intent", source_present=True
    )

    class _Policy:
        def label(self, path: str, mode: int) -> bytes:
            assert path == f"/lib/modules/{metadata.release}/kernel/a.ko"
            assert stat.S_IFMT(mode) == stat.S_IFREG
            return b"system_u:object_r:modules_object_t:s0\0"

    @contextmanager
    def policy(_guest: object) -> Generator[ModuleLabelPolicy]:
        yield cast(ModuleLabelPolicy, _Policy())

    def install(
        _writer: _RestartWriter,
        tree: AuthenticatedGuestTree,
        _release: str,
        source: KernelBundleSource,
    ) -> str:
        source.close()
        entry = recovery_validation.GuestTreeEntry(
            path="kernel/a.ko",
            kind="regular",
            mode="0644",
            uid=0,
            gid=0,
            size=3,
            target=None,
            xattrs_supported=False,
            xattrs={},
        )
        tree.create_regular(entry, io.BytesIO(b"elf"))
        return cast(PresentComponentState, metadata.target_state.modules).manifest

    def failed_label(_name: str, _value: bytes | str, _size: int, _path: str) -> None:
        raise OSError("guest label write failed")

    monkeypatch.setattr(external_boot_module, "guest_policy", policy)
    monkeypatch.setattr(_RestartWriter, "install", install)
    monkeypatch.setattr(guest, "lsetxattr", failed_label)

    with pytest.raises(OSError, match="guest label write failed"):
        ports.activate(_point(metadata), OpaqueProviderRef(ref="authority/current"))

    live = f"/lib/modules/{metadata.release}"
    assert guest.states == {live: metadata.source_state.modules}
    assert not any(action.startswith("move:") for action in guest.faults.actions)
    with RecoveryMetadataStore(root) as store:
        assert store.reopen(_point(metadata).recovery_ref, metadata.binding).phase == (
            "pre-stop-intent"
        )


@pytest.mark.parametrize("source_present", [True, False])
def test_recovery_from_activation_module_phase_restores_exact_source_before_power(
    tmp_path: Path,
    source_present: bool,
) -> None:
    ports, metadata, session, guest, root = _restart_fixture(
        tmp_path,
        phase="module-restored",
        source_present=source_present,
    )

    ports.recover(_point(metadata), OpaqueProviderRef(ref="authority/current"))

    live = f"/lib/modules/{metadata.release}"
    expected = {live: metadata.source_state.modules} if source_present else {}
    assert guest.states == expected
    assert session.xml == metadata.source_xml
    assert session.active
    with RecoveryMetadataStore(root) as store:
        assert store.reopen(_point(metadata).recovery_ref, metadata.binding).phase == "recovered"


@pytest.mark.parametrize(
    ("phase", "mode"), [("target-defined", "clean-on-kvm"), ("module-restored", "destroy")]
)
def test_recovery_stops_a_ready_target_cleanly_and_an_unready_one_hard(
    tmp_path: Path, phase: RecoveryPhase, mode: str
) -> None:
    ports, metadata, session, _guest, _root = _restart_fixture(
        tmp_path,
        phase=phase,
        source_present=True,
        xml=_metadata().target_xml,
        active=True,
    )

    ports.recover(_point(metadata), OpaqueProviderRef(ref="authority/current"))

    assert session.stops == [mode]
    assert session.xml == metadata.source_xml


_THIRD_DEFINITION = "sha256:" + "7" * 64
_THIRD_XML = "<domain><name>third</name></domain>"
_THIRD_TREE = PresentComponentState(manifest="sha256:" + "5" * 64)


def _third_state_fixture(
    tmp_path: Path, *, third_xml: bool, third_tree: bool, active: bool = False
) -> tuple[
    LocalLibvirtExternalBoot,
    LocalRecoveryMetadataV1,
    _RestartSession,
    _RestartGuest,
    LocalObservedState,
]:
    ports, metadata, session, guest, _root = _restart_fixture(
        tmp_path,
        phase="target-defined",
        source_present=True,
        xml=_THIRD_XML if third_xml else _metadata().target_xml,
        active=active,
    )
    live = f"/lib/modules/{metadata.release}"
    if third_tree:
        guest.states[live] = _THIRD_TREE
    if third_xml:
        session.inspection = replace(session.inspection, source_boot_identity=_THIRD_DEFINITION)
    acknowledged = LocalObservedState(
        definition=_THIRD_DEFINITION if third_xml else metadata.target_state.definition,
        modules=guest.states[live],
        active=active,
    )
    return ports, metadata, session, guest, acknowledged


@pytest.mark.parametrize(
    ("third_xml", "third_tree", "active"),
    [
        (True, False, False),
        (False, True, False),
        (True, True, False),
        (True, True, True),
    ],
    ids=["third-definition", "third-module-tree", "both-third", "both-third-and-running"],
)
def test_resolution_restores_the_source_from_an_acknowledged_third_state(
    tmp_path: Path, third_xml: bool, third_tree: bool, active: bool
) -> None:
    ports, metadata, session, guest, acknowledged = _third_state_fixture(
        tmp_path, third_xml=third_xml, third_tree=third_tree, active=active
    )

    ports.recover(
        _point(metadata),
        OpaqueProviderRef(ref="authority/current"),
        acknowledged=acknowledged,
    )

    live = f"/lib/modules/{metadata.release}"
    assert guest.states == {live: metadata.source_state.modules}
    assert session.xml == metadata.source_xml
    assert session.stops == (["destroy"] if third_xml and active else [])


def test_resolution_replaces_a_third_tree_when_the_source_had_no_modules(
    tmp_path: Path,
) -> None:
    ports, metadata, session, guest, _root = _restart_fixture(
        tmp_path,
        phase="target-defined",
        source_present=False,
        xml=_THIRD_XML,
    )
    live = f"/lib/modules/{metadata.release}"
    guest.states[live] = _THIRD_TREE
    session.inspection = replace(session.inspection, source_boot_identity=_THIRD_DEFINITION)
    acknowledged = LocalObservedState(
        definition=_THIRD_DEFINITION, modules=_THIRD_TREE, active=False
    )

    ports.recover(
        _point(metadata), OpaqueProviderRef(ref="authority/current"), acknowledged=acknowledged
    )

    assert guest.states == {}
    assert session.xml == metadata.source_xml


def test_resolution_confirms_a_module_tree_that_is_already_the_source(tmp_path: Path) -> None:
    ports, metadata, session, guest, _ = _third_state_fixture(
        tmp_path, third_xml=True, third_tree=False
    )
    live = f"/lib/modules/{metadata.release}"
    guest.states[live] = cast(PresentComponentState, metadata.source_state.modules)
    acknowledged = LocalObservedState(
        definition=_THIRD_DEFINITION, modules=metadata.source_state.modules, active=False
    )

    ports.recover(
        _point(metadata), OpaqueProviderRef(ref="authority/current"), acknowledged=acknowledged
    )

    assert session.xml == metadata.source_xml
    assert guest.states == {live: metadata.source_state.modules}


def test_resolution_refuses_a_module_tree_changed_since_the_acknowledgement(
    tmp_path: Path,
) -> None:
    ports, metadata, session, guest, acknowledged = _third_state_fixture(
        tmp_path, third_xml=True, third_tree=True
    )
    live = f"/lib/modules/{metadata.release}"
    guest.states[live] = PresentComponentState(manifest="sha256:" + "6" * 64)

    with pytest.raises(ValueError, match="staging conflicts with metadata"):
        ports.recover(
            _point(metadata),
            OpaqueProviderRef(ref="authority/current"),
            acknowledged=acknowledged,
        )

    assert session.xml == _THIRD_XML
    assert guest.states[live] == PresentComponentState(manifest="sha256:" + "6" * 64)


def test_resolution_refuses_a_definition_other_than_the_acknowledged_one(tmp_path: Path) -> None:
    ports, metadata, session, guest, acknowledged = _third_state_fixture(
        tmp_path, third_xml=True, third_tree=True
    )
    session.inspection = replace(session.inspection, source_boot_identity="sha256:" + "8" * 64)

    with pytest.raises(ValueError, match="does not match recovery metadata"):
        ports.recover(
            _point(metadata),
            OpaqueProviderRef(ref="authority/current"),
            acknowledged=acknowledged,
        )

    assert session.xml == _THIRD_XML
    assert guest.states[f"/lib/modules/{metadata.release}"] == _THIRD_TREE


@pytest.mark.parametrize(
    ("third_xml", "third_tree"), [(True, False), (False, True)], ids=["definition", "module-tree"]
)
def test_ordinary_recovery_still_refuses_a_third_state(
    tmp_path: Path, third_xml: bool, third_tree: bool
) -> None:
    ports, metadata, session, guest, _ = _third_state_fixture(
        tmp_path, third_xml=third_xml, third_tree=third_tree
    )
    before = (session.xml, dict(guest.states))

    with pytest.raises(ValueError):
        ports.recover(_point(metadata), OpaqueProviderRef(ref="authority/current"))

    assert (session.xml, guest.states) == before


def _staging_name(metadata: LocalRecoveryMetadataV1) -> str:
    return f"/lib/modules/.kdive-{metadata.binding.activation_id}-staging"


def _recovery_phase(root: Path, metadata: LocalRecoveryMetadataV1) -> RecoveryPhase:
    with RecoveryMetadataStore(root) as store:
        return store.reopen(_point(metadata).recovery_ref, metadata.binding).phase


@pytest.mark.parametrize("source_present", [True, False])
def test_pre_stop_intent_recovery_restores_prior_power_without_module_change(
    tmp_path: Path, source_present: bool
) -> None:
    ports, metadata, session, guest, root = _restart_fixture(
        tmp_path, phase="pre-stop-intent", source_present=source_present
    )
    before = dict(guest.states)

    ports.recover(_point(metadata), OpaqueProviderRef(ref="authority/current"))

    assert _recovery_phase(root, metadata) == "recovered"
    assert guest.states == before
    assert session.xml == metadata.source_xml
    assert session.active
    assert session.stops == []
    assert not any(action.startswith("remove:") for action in guest.faults.actions)


@pytest.mark.parametrize("partial", [False, True])
def test_pre_stop_intent_recovery_discards_only_the_staging_name(
    tmp_path: Path, partial: bool
) -> None:
    ports, metadata, session, guest, root = _restart_fixture(
        tmp_path, phase="pre-stop-intent", source_present=True
    )
    staged = (
        PresentComponentState(manifest="sha256:" + "5" * 64)
        if partial
        else cast(PresentComponentState, metadata.target_state.modules)
    )
    guest.states[_staging_name(metadata)] = staged

    ports.recover(_point(metadata), OpaqueProviderRef(ref="authority/current"))

    assert _recovery_phase(root, metadata) == "recovered"
    assert guest.states == {f"/lib/modules/{metadata.release}": metadata.source_state.modules}
    assert f"remove:{Path(_staging_name(metadata)).name}#1" in guest.faults.actions
    assert session.stops == []


def test_pre_stop_intent_recovery_converges_after_an_interrupted_staging_removal(
    tmp_path: Path,
) -> None:
    harness = _FreshRestartHarness.create(tmp_path, phase="pre-stop-intent", source_present=True)
    staging = _staging_name(harness.metadata)
    harness.guest.states[staging] = cast(
        PresentComponentState, harness.metadata.target_state.modules
    )
    harness.faults.failures[f"remove:{Path(staging).name}#1"] = "after"

    with pytest.raises(_ProcessLost, match="failed after effect"):
        harness.recover()
    assert _recovery_phase(harness.root, harness.metadata) == "pre-stop-intent"
    harness.recover()

    assert _recovery_phase(harness.root, harness.metadata) == "recovered"
    assert staging not in harness.guest.states


@pytest.mark.parametrize("conflict", ["active-source", "target-xml", "old-name"])
def test_pre_stop_intent_recovery_refuses_conflicting_state_before_host_mutation(
    tmp_path: Path, conflict: str
) -> None:
    ports, metadata, session, guest, root = _restart_fixture(
        tmp_path,
        phase="pre-stop-intent",
        source_present=True,
        xml=_metadata().target_xml if conflict == "target-xml" else _SOURCE_XML,
        active=conflict == "active-source",
    )
    if conflict == "old-name":
        old = f"/lib/modules/.kdive-{metadata.binding.activation_id}-old"
        guest.states[old] = cast(PresentComponentState, metadata.target_state.modules)
    before = dict(guest.states)

    with pytest.raises(ProviderRecoveryRefusal, match="external-boot pre-stop"):
        ports.recover(_point(metadata), OpaqueProviderRef(ref="authority/current"))

    assert _recovery_phase(root, metadata) == "pre-stop-intent"
    assert guest.states == before
    assert session.stops == []
    assert not any(action.split("#")[0] in {"start", "define"} for action in guest.faults.actions)


def _libvirt_reserialized(xml: str) -> str:
    """libvirt stores a defined domain in its own serialization and <os> child order."""
    kernel_start = xml.index("<kernel>")
    kernel_end = xml.index("</kernel>") + len("</kernel>")
    kernel = xml[kernel_start:kernel_end]
    reordered = xml[:kernel_start] + xml[kernel_end:]
    reordered = reordered.replace("</os>", kernel + "</os>")
    return reordered.replace('"', "'").replace("><", ">\n  <")


def test_activation_recognizes_the_target_libvirt_reserialized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ports, metadata, session, _guest, root = _restart_fixture(
        tmp_path,
        phase="module-restored",
        source_present=True,
    )
    define = session.define_xml
    monkeypatch.setattr(
        session,
        "define_xml",
        lambda xml, *, projected=False: define(_libvirt_reserialized(xml), projected=projected),
    )

    ports.activate(_point(metadata), OpaqueProviderRef(ref="authority/current"))

    assert session.xml != metadata.target_xml
    with RecoveryMetadataStore(root) as store:
        assert store.reopen(_point(metadata).recovery_ref, metadata.binding).phase == (
            "target-defined"
        )


def _record_phase_faults(
    monkeypatch: pytest.MonkeyPatch,
    faults: _RestartFaults,
) -> None:
    original = RecoveryMetadataStore.record_phase

    def record(
        store: RecoveryMetadataStore,
        reference: OpaqueProviderRef,
        binding: ExternalBootActivationBinding,
        expected: LocalRecoveryMetadataV1,
        phase: RecoveryPhase,
        *,
        inactive_modules: ComponentState | None = None,
    ) -> LocalRecoveryMetadataV1:
        result = faults.run(
            f"phase:{phase}",
            lambda: original(
                store, reference, binding, expected, phase, inactive_modules=inactive_modules
            ),
        )
        assert isinstance(result, LocalRecoveryMetadataV1)
        return result

    monkeypatch.setattr(RecoveryMetadataStore, "record_phase", record)


def _retry_until_phase(
    operation: Callable[[], None],
    root: Path,
    metadata: LocalRecoveryMetadataV1,
    phase: RecoveryPhase,
) -> None:
    for _attempt in range(4):
        process_lost = False
        try:
            operation()
        except _ProcessLost:
            process_lost = True
        with RecoveryMetadataStore(root) as store:
            if (
                store.reopen(_point(metadata).recovery_ref, metadata.binding).phase == phase
                and not process_lost
            ):
                return
    raise AssertionError(f"external boot did not reach {phase}")


_OLD_NAME = f".kdive-{_BINDING.activation_id}-old"
_STAGING_NAME = f".kdive-{_BINDING.activation_id}-staging"

_PRESENT_PUBLICATION_FAULTS = [
    "sync#1",
    "phase:move-ready#1",
    "move:6.12.0->" + _OLD_NAME + "#1",
    "sync#2",
    "phase:old-aside#1",
    "move:" + _STAGING_NAME + "->6.12.0#1",
    "sync#3",
    "phase:new-live#1",
    "remove:" + _OLD_NAME + "#1",
    "sync#4",
    "phase:publication-complete#1",
]
_PRESENT_ACTIVATION_FAULTS = ["install#1"] + _PRESENT_PUBLICATION_FAULTS


@pytest.mark.parametrize("effect", ["before", "after"])
@pytest.mark.parametrize(
    "fault",
    _PRESENT_ACTIVATION_FAULTS
    + [
        "phase:module-restored#1",
        "define#1",
        "start#1",
        "readiness#1",
        "phase:target-defined#1",
    ],
)
def test_activation_restarts_exactly_around_every_publication_and_host_effect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    effect: str,
) -> None:
    harness = _FreshRestartHarness.create(
        tmp_path,
        phase="pre-stop-intent",
        source_present=True,
    )
    _record_phase_faults(monkeypatch, harness.faults)
    harness.faults.failures[fault] = effect

    _retry_until_phase(harness.activate, harness.root, harness.metadata, "target-defined")

    live = f"/lib/modules/{harness.metadata.release}"
    assert harness.guest.states == {live: harness.metadata.target_state.modules}
    assert harness.session.xml == harness.metadata.target_xml
    assert harness.session.active
    assert len(harness.sessions) >= 2
    with RecoveryMetadataStore(harness.root) as store:
        reopened = store.reopen(_point(harness.metadata).recovery_ref, harness.metadata.binding)
    assert reopened.inactive_modules == harness.metadata.target_state.modules


@pytest.mark.parametrize("effect", ["before", "after"])
@pytest.mark.parametrize(
    "fault",
    [
        "install#1",
        "sync#1",
        "phase:old-aside#1",
        "move:" + _STAGING_NAME + "->6.12.0#1",
        "sync#2",
        "phase:new-live#1",
        "sync#3",
        "phase:publication-complete#1",
        "phase:module-restored#1",
        "define#1",
        "start#1",
        "readiness#1",
        "phase:target-defined#1",
    ],
)
def test_absent_source_activation_restarts_around_every_effect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    effect: str,
) -> None:
    harness = _FreshRestartHarness.create(
        tmp_path,
        phase="pre-stop-intent",
        source_present=False,
    )
    _record_phase_faults(monkeypatch, harness.faults)
    harness.faults.failures[fault] = effect

    _retry_until_phase(harness.activate, harness.root, harness.metadata, "target-defined")

    live = f"/lib/modules/{harness.metadata.release}"
    assert harness.guest.states == {live: harness.metadata.target_state.modules}
    assert harness.session.xml == harness.metadata.target_xml
    assert harness.session.active
    assert len(harness.sessions) >= 2


@pytest.mark.parametrize("effect", ["before", "after"])
@pytest.mark.parametrize(
    "fault",
    ["stop#1", "restore#1"]
    + _PRESENT_PUBLICATION_FAULTS
    + [
        "phase:module-restored#1",
        "define#1",
        "phase:source-restored#1",
        "start#1",
        "readiness#1",
        "phase:recovered#1",
    ],
)
def test_present_recovery_restarts_exactly_around_every_mutation_and_evidence_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    effect: str,
) -> None:
    metadata_template = _metadata("target-defined")
    harness = _FreshRestartHarness.create(
        tmp_path,
        phase="target-defined",
        source_present=True,
        xml=metadata_template.target_xml,
        active=True,
    )
    _record_phase_faults(monkeypatch, harness.faults)
    harness.faults.failures[fault] = effect

    _retry_until_phase(harness.recover, harness.root, harness.metadata, "recovered")

    live = f"/lib/modules/{harness.metadata.release}"
    assert harness.guest.states == {live: harness.metadata.source_state.modules}
    assert harness.session.xml == harness.metadata.source_xml
    assert harness.session.active
    assert len(harness.sessions) >= 2


_ABSENCE_PUBLICATION_FAULTS = [
    "sync#1",
    "phase:move-ready#1",
    "move:6.12.0->" + _OLD_NAME + "#1",
    "sync#2",
    "phase:absence-live#1",
    "phase:absence-complete#1",
    "remove:" + _OLD_NAME + "#1",
    "sync#3",
    "phase:absence-cleaned#1",
]


@pytest.mark.parametrize("effect", ["before", "after"])
@pytest.mark.parametrize(
    "fault",
    ["stop#1"]
    + _ABSENCE_PUBLICATION_FAULTS
    + [
        "phase:module-restored#1",
        "define#1",
        "phase:source-restored#1",
        "start#1",
        "readiness#1",
        "phase:recovered#1",
    ],
)
def test_absence_recovery_restarts_exactly_around_every_mutation_and_evidence_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    effect: str,
) -> None:
    metadata_template = _metadata("target-defined")
    harness = _FreshRestartHarness.create(
        tmp_path,
        phase="target-defined",
        source_present=False,
        xml=metadata_template.target_xml,
        active=True,
    )
    _record_phase_faults(monkeypatch, harness.faults)
    harness.faults.failures[fault] = effect

    _retry_until_phase(harness.recover, harness.root, harness.metadata, "recovered")

    assert harness.guest.states == {}
    assert harness.session.xml == harness.metadata.source_xml
    assert harness.session.active
    assert len(harness.sessions) >= 2


@pytest.mark.parametrize("effect", ["before", "after"])
@pytest.mark.parametrize(
    "fault",
    [
        "move:" + _OLD_NAME + "->6.12.0#1",
        "sync#3",
        "phase:rollback-complete#1",
        "phase:move-ready#2",
    ],
)
def test_fresh_activation_resumes_every_rollback_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    effect: str,
) -> None:
    harness = _FreshRestartHarness.create(
        tmp_path,
        phase="pre-stop-intent",
        source_present=True,
    )
    _record_phase_faults(monkeypatch, harness.faults)
    harness.faults.failures["move:" + _STAGING_NAME + "->6.12.0#1"] = "os-before"
    harness.faults.failures["phase:rollback-ready#1"] = "after"

    with pytest.raises(_ProcessLost, match="rollback-ready"):
        harness.activate()
    harness.faults.failures[fault] = effect
    _retry_until_phase(harness.activate, harness.root, harness.metadata, "target-defined")

    rollback_ready = harness.faults.actions.index("phase:rollback-ready#1")
    rollback_move = next(
        index
        for index, action in enumerate(harness.faults.actions)
        if action.startswith("move:" + _OLD_NAME + "->6.12.0")
    )
    assert rollback_ready < rollback_move
    assert any(action.startswith("phase:rollback-complete") for action in harness.faults.actions)
    assert harness.session.active
    assert len(harness.sessions) >= 3


@pytest.mark.parametrize("effect", ["before", "after"])
def test_fresh_activation_resumes_around_rollback_ready_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    effect: str,
) -> None:
    harness = _FreshRestartHarness.create(
        tmp_path,
        phase="pre-stop-intent",
        source_present=True,
    )
    _record_phase_faults(monkeypatch, harness.faults)
    harness.faults.failures["move:" + _STAGING_NAME + "->6.12.0#1"] = "os-before"
    harness.faults.failures["phase:rollback-ready#1"] = effect

    _retry_until_phase(harness.activate, harness.root, harness.metadata, "target-defined")

    rollback_moves = [
        action
        for action in harness.faults.actions
        if action.startswith("move:" + _OLD_NAME + "->6.12.0")
    ]
    assert rollback_moves == ([] if effect == "before" else ["move:" + _OLD_NAME + "->6.12.0#1"])
    assert harness.session.active
    assert len(harness.sessions) >= 2


@pytest.mark.parametrize("effect", ["before", "after"])
@pytest.mark.parametrize("boundary", ["cleanup-payloads", "publish-tombstone"])
def test_fresh_cleanup_resumes_every_payload_and_tombstone_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
    effect: str,
) -> None:
    harness = _FreshRestartHarness.create(
        tmp_path,
        phase="recovered",
        source_present=False,
    )
    harness.faults.failures[f"{boundary}#1"] = effect
    if boundary == "publish-tombstone":
        original = RecoveryMetadataStore.publish_tombstone

        def publish(
            store: RecoveryMetadataStore,
            reference: OpaqueProviderRef,
            binding: ExternalBootActivationBinding,
            expected: LocalRecoveryMetadataV1,
            point_digest: str,
        ) -> CleanupTombstoneV1:
            result = harness.faults.run(
                "publish-tombstone",
                lambda: original(store, reference, binding, expected, point_digest),
            )
            assert isinstance(result, CleanupTombstoneV1)
            return result

        monkeypatch.setattr(RecoveryMetadataStore, "publish_tombstone", publish)

    with pytest.raises(_ProcessLost, match=boundary):
        harness.cleanup()
    harness.cleanup()

    with RecoveryMetadataStore(harness.root) as store:
        assert store.cleanup_complete(harness.point.recovery_ref, harness.point)
    assert len(harness.sessions) == 2


@pytest.mark.parametrize("effect", ["before", "after"])
def test_fresh_finalization_resumes_around_tombstone_deletion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    effect: str,
) -> None:
    harness = _FreshRestartHarness.create(
        tmp_path,
        phase="recovered",
        source_present=False,
    )
    harness.cleanup()
    proof = FinalizeCleanupProof(
        point_digest=recovery_point_digest(harness.point),
        binding=harness.point.binding,
        operation_id="00000000-0000-0000-0000-000000000004",
        attempt_id="00000000-0000-0000-0000-000000000005",
        journal_sequence=7,
        journal_digest="sha256:" + "4" * 64,
        phase="mutation-started",
    )
    original = RecoveryMetadataStore.finalize_tombstone

    def finalize(
        store: RecoveryMetadataStore,
        reference: OpaqueProviderRef,
        recovery: RecoveryPoint,
        candidate: FinalizeCleanupProof,
    ) -> None:
        harness.faults.run(
            "delete-tombstone",
            lambda: original(store, reference, recovery, candidate),
        )

    monkeypatch.setattr(RecoveryMetadataStore, "finalize_tombstone", finalize)
    harness.faults.failures["delete-tombstone#1"] = effect

    with pytest.raises(_ProcessLost, match="delete-tombstone"):
        harness.finalize(proof)
    harness.finalize(proof)

    directory = harness.root / recovery_directory_name(
        harness.point.recovery_ref, harness.point.binding
    )
    assert not directory.exists()


@pytest.mark.parametrize(
    "result",
    [
        ReadinessResult(False, False, None),
        ReadinessResult(True, False, None),
        ReadinessResult(True, True, ProbeFailure.VIRSH_PROBE_FAILED),
    ],
)
def test_activation_advances_only_for_exact_readiness_success(
    tmp_path: Path,
    result: ReadinessResult,
) -> None:
    metadata_template = _metadata("module-restored")
    ports, metadata, session, _guest, root = _restart_fixture(
        tmp_path,
        phase="module-restored",
        source_present=False,
        xml=metadata_template.target_xml,
        active=True,
    )
    session.readiness_result = result

    with pytest.raises(ValueError, match="readiness"):
        ports.activate(_point(metadata), OpaqueProviderRef(ref="authority/current"))

    with RecoveryMetadataStore(root) as store:
        assert store.reopen(_point(metadata).recovery_ref, metadata.binding).phase == (
            "module-restored"
        )
    session.readiness_result = ReadinessResult(True, True, None)
    ports.activate(_point(metadata), OpaqueProviderRef(ref="authority/current"))
    assert session.faults.counts["readiness"] == 2


def test_inactive_prior_power_activation_and_recovery_never_start_or_probe(
    tmp_path: Path,
) -> None:
    ports, metadata, session, guest, root = _restart_fixture(
        tmp_path,
        phase="pre-stop-intent",
        source_present=False,
        prior_power="inactive",
    )

    ports.activate(_point(metadata), OpaqueProviderRef(ref="authority/current"))
    assert not session.active
    assert "start" not in session.faults.counts
    assert "readiness" not in session.faults.counts

    ports.recover(_point(metadata), OpaqueProviderRef(ref="authority/current"))
    assert not session.active
    assert guest.states == {}
    assert "start" not in session.faults.counts
    assert "readiness" not in session.faults.counts
    with RecoveryMetadataStore(root) as store:
        assert store.reopen(_point(metadata).recovery_ref, metadata.binding).phase == "recovered"


@pytest.mark.parametrize(
    ("xml", "active", "prior_power"),
    [
        (_SOURCE_XML, True, "running"),
        (_SOURCE_XML, True, "inactive"),
        (_SOURCE_XML.replace("/old", "/new"), True, "inactive"),
        ("<domain><name>substituted</name></domain>", False, "running"),
        ("<domain><name>substituted</name></domain>", True, "running"),
    ],
)
def test_activation_rejects_every_unlisted_xml_power_combination_before_mutation(
    tmp_path: Path,
    xml: str,
    active: bool,
    prior_power: str,
) -> None:
    ports, metadata, session, _guest, root = _restart_fixture(
        tmp_path,
        phase="module-restored",
        source_present=False,
        prior_power=prior_power,
        xml=xml,
        active=active,
    )

    with pytest.raises(ValueError, match="XML|power"):
        ports.activate(_point(metadata), OpaqueProviderRef(ref="authority/current"))

    assert session.faults.actions == []
    with RecoveryMetadataStore(root) as store:
        assert store.reopen(_point(metadata).recovery_ref, metadata.binding).phase == (
            "module-restored"
        )


@pytest.mark.parametrize(
    ("xml", "active", "prior_power"),
    [
        (_SOURCE_XML.replace("/old", "/new"), False, "running"),
        (_SOURCE_XML.replace("/old", "/new"), True, "running"),
        (_SOURCE_XML, True, "inactive"),
        ("<domain><name>substituted</name></domain>", False, "running"),
        ("<domain><name>substituted</name></domain>", True, "running"),
    ],
)
def test_recovery_rejects_every_unlisted_source_xml_power_combination_before_mutation(
    tmp_path: Path,
    xml: str,
    active: bool,
    prior_power: str,
) -> None:
    ports, metadata, session, guest, root = _restart_fixture(
        tmp_path,
        phase="source-restored",
        source_present=False,
        prior_power=prior_power,
        xml=xml,
        active=active,
    )
    guest.states = {}

    with pytest.raises(ValueError, match="XML|power"):
        ports.recover(_point(metadata), OpaqueProviderRef(ref="authority/current"))

    assert session.faults.actions == []
    with RecoveryMetadataStore(root) as store:
        assert store.reopen(_point(metadata).recovery_ref, metadata.binding).phase == (
            "source-restored"
        )


def test_activation_rejects_substituted_module_layout_before_mutation(tmp_path: Path) -> None:
    ports, metadata, session, guest, root = _restart_fixture(
        tmp_path,
        phase="pre-stop-intent",
        source_present=True,
    )
    live = f"/lib/modules/{metadata.release}"
    guest.states[live] = PresentComponentState(manifest="sha256:" + "f" * 64)

    with pytest.raises(ValueError, match="layout"):
        ports.activate(_point(metadata), OpaqueProviderRef(ref="authority/current"))

    assert session.faults.actions == []
    with RecoveryMetadataStore(root) as store:
        assert store.reopen(_point(metadata).recovery_ref, metadata.binding).phase == (
            "pre-stop-intent"
        )


def test_activation_rejects_substituted_artifact_reference_before_guest_mutation(
    tmp_path: Path,
) -> None:
    ports, metadata, session, guest, root = _restart_fixture(
        tmp_path,
        phase="pre-stop-intent",
        source_present=False,
    )
    substituted = metadata.model_copy(
        update={
            "materialized_modules": OpaqueProviderRef(
                ref=(
                    f"local-artifact-v2/{_BINDING.system_id}/foreign/"
                    f"{_BINDING.activation_id}/{'a' * 64}/modules"
                )
            )
        }
    )
    evidence = root / recovery_directory_name(_point(metadata).recovery_ref, metadata.binding)
    (evidence / "intent.json").write_bytes(
        json.dumps(
            substituted.model_dump(mode="json", by_alias=True),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    )

    with pytest.raises(ValueError, match="artifact reference"):
        ports.activate(_point(substituted), OpaqueProviderRef(ref="authority/current"))

    assert session.faults.actions == []
    assert guest.states == {}


@pytest.mark.parametrize(
    ("xml", "active"),
    [
        (_SOURCE_XML, True),
        (_SOURCE_XML.replace("/old", "/new"), False),
        ("<domain><name>substituted</name></domain>", False),
    ],
)
def test_activation_rejects_unexpected_xml_or_power_before_module_mutation(
    tmp_path: Path,
    xml: str,
    active: bool,
) -> None:
    ports, metadata, session, guest, root = _restart_fixture(
        tmp_path,
        phase="pre-stop-intent",
        source_present=False,
        xml=xml,
        active=active,
    )

    with pytest.raises(ValueError, match="XML|power"):
        ports.activate(_point(metadata), OpaqueProviderRef(ref="authority/current"))

    assert session.faults.actions == []
    assert guest.states == {}
    with RecoveryMetadataStore(root) as store:
        reopened = store.reopen(_point(metadata).recovery_ref, metadata.binding)
        assert reopened.phase == "pre-stop-intent"


@pytest.mark.parametrize(
    "observation",
    [
        RunningKernelObservation(
            identity={"architecture": "ppc64le", "release": "6.12.0", "gnu_build_id": "01020304"},
            cmdline=b"",
            expected_cmdline=b"",
        ),
        RunningKernelObservation(
            identity={"architecture": "x86_64", "release": "6.12.1", "gnu_build_id": "01020304"},
            cmdline=b"",
            expected_cmdline=b"",
        ),
        RunningKernelObservation(
            identity={"architecture": "x86_64", "release": "6.12.0", "gnu_build_id": "deadbeef"},
            cmdline=b"",
            expected_cmdline=b"",
        ),
    ],
)
def test_observe_rejects_running_kernel_mismatch(
    tmp_path: Path,
    observation: RunningKernelObservation,
) -> None:
    metadata_template = _metadata("target-defined")
    ports, metadata, session, _guest, _root = _restart_fixture(
        tmp_path,
        phase="target-defined",
        source_present=False,
        xml=metadata_template.target_xml,
        active=True,
    )
    session.running_observation = observation

    with pytest.raises(ValueError, match="running kernel"):
        ports.observe(_point(metadata), OpaqueProviderRef(ref="authority/current"))


def test_observe_returns_command_line_mismatch_for_core_to_compare(tmp_path: Path) -> None:
    metadata_template = _metadata("target-defined")
    ports, metadata, session, _guest, _root = _restart_fixture(
        tmp_path,
        phase="target-defined",
        source_present=False,
        xml=metadata_template.target_xml,
        active=True,
    )
    observation = RunningKernelObservation(
        identity=metadata.expected_running,
        cmdline=b"root=observed",
        expected_cmdline=b"root=expected",
    )
    session.running_observation = observation

    assert (
        ports.observe(_point(metadata), OpaqueProviderRef(ref="authority/current")) == observation
    )


@pytest.mark.parametrize(
    ("xml", "active"),
    [
        (_SOURCE_XML, True),
        (_SOURCE_XML.replace("/old", "/new"), False),
        ("<domain><name>substituted</name></domain>", True),
    ],
)
def test_observe_requires_exact_running_target_before_kernel_probe(
    tmp_path: Path,
    xml: str,
    active: bool,
) -> None:
    ports, metadata, session, _guest, _root = _restart_fixture(
        tmp_path,
        phase="target-defined",
        source_present=False,
        xml=xml,
        active=active,
    )

    with pytest.raises(ValueError, match="XML"):
        ports.observe(_point(metadata), OpaqueProviderRef(ref="authority/current"))


class _RealPin:
    def __init__(self, factory: _RealSessionFactory) -> None:
        self.factory = factory

    def close(self) -> None:
        self.factory.pin_closes += 1


class _RealSessionFactory:
    def __init__(self, session: _RealSession) -> None:
        self.session = session
        self.expected: list[ExpectedOperationOwnership] = []
        self.pinned: list[ExpectedOperationOwnership] = []
        self.pin_closes = 0

    def open(
        self,
        lease: LocalExternalBootOperationLease,
        expected: ExpectedOperationOwnership,
    ) -> _RealSession:
        del lease
        self.expected.append(expected)
        return self.session

    def open_pinned(
        self,
        lease: LocalExternalBootOperationLease,
        expected: ExpectedOperationOwnership,
    ) -> _RealPin:
        del lease
        self.pinned.append(expected)
        return _RealPin(self)


class _RecordingRecoveryWriter:
    def __init__(self, preparation: _RealPreparation | None = None) -> None:
        self._preparation = preparation
        self.captures: list[tuple[ExternalBootActivationBinding, str, bool]] = []

    def capture(
        self,
        tree: object,
        release: str,
        sink: RecoveryArchiveSink,
    ) -> AbsentModuleCapture:
        assert isinstance(tree, LibguestfsAuthenticatedGuestTree)
        self.captures.append((tree.binding, release, tree.mutable))
        sink.close()
        if self._preparation is not None and self._preparation.work_fault:
            raise LookupError("prepare primary")
        return AbsentModuleCapture()

    def observe(self, tree: AuthenticatedGuestTree, release: str) -> ComponentState:
        del tree, release
        raise AssertionError("not used")

    def install(
        self,
        tree: AuthenticatedGuestTree,
        release: str,
        source: KernelBundleSource,
    ) -> str:
        del tree, release, source
        raise AssertionError("not used")

    def restore(
        self,
        tree: AuthenticatedGuestTree,
        release: str,
        capture: AbsentModuleCapture | ModuleArchiveCapture,
        source: RecoveryArchiveSource,
    ) -> str:
        del tree, release, capture, source
        raise AssertionError("not used")


def _track_recovery_sink_close(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[RecoveryArchiveSink], list[int]]:
    sinks: list[RecoveryArchiveSink] = []
    close_calls: list[int] = []
    original_open = RecoveryMetadataStore.recovery_archive_sink
    original_close = RecoveryArchiveSink.close

    def open_sink(
        store: RecoveryMetadataStore,
        reference: OpaqueProviderRef,
        intent: LocalPreStopIntentV1,
    ) -> RecoveryArchiveSink:
        sink = original_open(store, reference, intent)
        sinks.append(sink)
        return sink

    def close_sink(sink: RecoveryArchiveSink) -> None:
        close_calls.append(cast(int, vars(sink)["_directory_fd"]))
        original_close(sink)

    monkeypatch.setattr(RecoveryMetadataStore, "recovery_archive_sink", open_sink)
    monkeypatch.setattr(RecoveryArchiveSink, "close", close_sink)
    return sinks, close_calls


def _sink_descriptor(sink: RecoveryArchiveSink) -> int:
    return cast(int, vars(sink)["_directory_fd"])


def _descriptor_is_closed(descriptor: int) -> bool:
    try:
        os.fstat(descriptor)
    except OSError:
        return True
    return False


def test_real_adapter_captures_recovery_through_session_owned_capabilities(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    materialization = _materialization()
    template = _metadata().model_copy(update={"materialization_identity": materialization.identity})
    preparation = _RealPreparation(template, root)
    session = _RealSession(preparation)
    writer = _RecordingRecoveryWriter()
    io = RealLocalExternalBootIO(
        root,
        preparation,
        writer,
        lambda _authority: cast(LocalExternalBootOperationLease, object()),
        cast(LocalExternalBootSessionFactory, _RealSessionFactory(session)),
        32 * 1024**3,
    )

    prepared = _real_prepare(io, materialization)

    assert writer.captures == [(_BINDING, "6.12.0", False)]
    assert prepared.capture == AbsentModuleCapture()
    assert prepared.source_state == ProviderStateIdentity(
        definition=template.source_boot,
        modules=AbsentComponentState(),
    )
    assert prepared.target_state == ProviderStateIdentity(
        definition=template.target_boot,
        modules=PresentComponentState(manifest=materialization.installed_module_tree),
    )


def test_real_preparation_persists_guest_policy_target_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive_path = tmp_path / "modules.tar"
    entry = recovery_validation.GuestTreeEntry(
        path="modules.dep",
        kind="regular",
        mode="0644",
        uid=0,
        gid=0,
        size=3,
        target=None,
        xattrs_supported=False,
        xattrs={},
    )
    with tarfile.open(archive_path, "w", format=tarfile.PAX_FORMAT) as archive:
        archive.addfile(recovery_validation._tar_info(entry), io.BytesIO(b"elf"))  # noqa: SLF001
    with archive_path.open("rb") as source:
        baseline = recovery_validation._manifest(  # noqa: SLF001
            recovery_validation._validate_archive(source)  # noqa: SLF001
        )[1]
    materialization = _materialization().model_copy(update={"installed_module_tree": baseline})
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    template = _metadata().model_copy(update={"materialization_identity": materialization.identity})
    ports_io, session = _real_io(root, _RealPreparation(template, root))

    class _Policy:
        def label(self, path: str, mode: int) -> bytes:
            assert path == "/lib/modules/6.12.0/modules.dep"
            assert stat.S_IFMT(mode) == stat.S_IFREG
            return b"system_u:object_r:modules_dep_t:s0\0"

    @contextmanager
    def policy(_guest: object) -> Generator[ModuleLabelPolicy]:
        yield cast(ModuleLabelPolicy, _Policy())

    monkeypatch.setattr(external_boot_module, "guest_policy", policy)
    monkeypatch.setattr(
        session,
        "open_projection_artifact",
        lambda _ref, flags: os.open(archive_path, flags),
        raising=False,
    )
    prepared = _real_prepare(ports_io, materialization)

    assert prepared.target_state.modules.manifest != baseline  # ty: ignore[unresolved-attribute]
    with RecoveryMetadataStore(root) as store:
        assert store.reopen(_point(prepared).recovery_ref, prepared.binding) == prepared


def test_real_adapter_closes_recovery_sink_when_guest_open_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    materialization = _materialization()
    metadata = _metadata().model_copy(update={"materialization_identity": materialization.identity})
    preparation = _RealPreparation(metadata, root)
    io, session = _real_io(root, preparation)
    session.guest_fault = True
    sinks, close_calls = _track_recovery_sink_close(monkeypatch)

    with pytest.raises(LookupError, match="guest open primary"):
        _real_prepare(io, materialization)

    assert len(sinks) == 1
    descriptor = _sink_descriptor(sinks[0])
    closed_before_test_cleanup = _descriptor_is_closed(descriptor)
    calls_before_test_cleanup = list(close_calls)
    if not closed_before_test_cleanup:
        sinks[0].close()
    assert closed_before_test_cleanup
    assert calls_before_test_cleanup == [descriptor]


def test_real_adapter_transfers_recovery_sink_once_before_capture_fault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    materialization = _materialization()
    metadata = _metadata().model_copy(update={"materialization_identity": materialization.identity})
    preparation = _RealPreparation(metadata, root)
    preparation.work_fault = True
    io, _session = _real_io(root, preparation)
    sinks, close_calls = _track_recovery_sink_close(monkeypatch)

    with pytest.raises(LookupError, match="prepare primary"):
        _real_prepare(io, materialization)

    assert len(sinks) == 1
    descriptor = _sink_descriptor(sinks[0])
    assert _descriptor_is_closed(descriptor)
    assert close_calls == [descriptor]


def _real_io(
    root: Path, preparation: _RealPreparation
) -> tuple[RealLocalExternalBootIO, _RealSession]:
    session = _RealSession(preparation)
    factory = cast(LocalExternalBootSessionFactory, _RealSessionFactory(session))
    io = RealLocalExternalBootIO(
        root,
        preparation,
        _RecordingRecoveryWriter(preparation),
        lambda _authority: cast(LocalExternalBootOperationLease, object()),
        factory,
        32 * 1024**3,
    )
    return io, session


def _real_prepare(
    io: RealLocalExternalBootIO,
    materialization: ExternalBootMaterialization,
) -> LocalRecoveryMetadataV1:
    expected = ExpectedOperationOwnership(
        UUID(_BINDING.system_id), UUID(_BINDING.run_id), UUID(_BINDING.activation_id)
    )
    with io.open(OpaqueProviderRef(ref="authority/current"), expected) as operation:
        return operation.prepare(materialization, _BINDING)


def test_real_adapter_persists_intent_before_first_host_mutation(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    materialization = _materialization()
    metadata = _metadata().model_copy(update={"materialization_identity": materialization.identity})
    host = _RealPreparation(metadata, root)
    io, session = _real_io(root, host)
    prepared = _real_prepare(io, materialization)
    assert prepared == metadata
    assert host.actions == ["inspect", "first-mutation"]
    assert session.close_attempts == 1
    assert session.stops == ["clean"]


@pytest.mark.parametrize("effect", ["before", "after"])
@pytest.mark.parametrize("boundary", ["intent", "stop", "capture", "complete"])
def test_fresh_adapter_resumes_every_preparation_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
    effect: str,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    materialization = _materialization()
    metadata = _metadata().model_copy(update={"materialization_identity": materialization.identity})
    preparation = _RealPreparation(metadata, root)
    faults = _RestartFaults()
    faults.failures[f"{boundary}#1"] = effect
    first_io, first_session = _real_io(root, preparation)

    if boundary == "intent":
        original = RecoveryMetadataStore.publish_pre_stop

        def publish_intent(
            store: RecoveryMetadataStore,
            intent: LocalPreStopIntentV1,
        ) -> OpaqueProviderRef:
            result = faults.run("intent", lambda: original(store, intent))
            assert isinstance(result, OpaqueProviderRef)
            return result

        monkeypatch.setattr(RecoveryMetadataStore, "publish_pre_stop", publish_intent)
    elif boundary == "stop":
        original_stop = first_session.stop_and_require_inactive
        monkeypatch.setattr(
            first_session,
            "stop_and_require_inactive",
            lambda **kwargs: faults.run("stop", lambda: original_stop(**kwargs)),
        )
    elif boundary == "capture":
        original_capture = _RecordingRecoveryWriter.capture

        def capture(
            writer: _RecordingRecoveryWriter,
            tree: object,
            release: str,
            sink: RecoveryArchiveSink,
        ) -> AbsentModuleCapture:
            result = faults.run("capture", lambda: original_capture(writer, tree, release, sink))
            assert isinstance(result, AbsentModuleCapture)
            return result

        monkeypatch.setattr(_RecordingRecoveryWriter, "capture", capture)
    else:
        original_complete = RecoveryMetadataStore.complete_preparation

        def complete(
            store: RecoveryMetadataStore,
            reference: OpaqueProviderRef,
            intent: LocalPreStopIntentV1,
            completed: LocalRecoveryMetadataV1,
        ) -> LocalRecoveryMetadataV1:
            result = faults.run(
                "complete",
                lambda: original_complete(store, reference, intent, completed),
            )
            assert isinstance(result, LocalRecoveryMetadataV1)
            return result

        monkeypatch.setattr(RecoveryMetadataStore, "complete_preparation", complete)

    with pytest.raises(_ProcessLost, match=boundary):
        _real_prepare(first_io, materialization)
    second_io, second_session = _real_io(root, preparation)

    assert _real_prepare(second_io, materialization) == metadata
    assert first_session is not second_session
    assert first_session.close_attempts == 1
    assert second_session.close_attempts == 1


def test_real_adapter_intent_fsync_fault_prevents_first_host_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    materialization = _materialization()
    metadata = _metadata().model_copy(update={"materialization_identity": materialization.identity})
    host = _RealPreparation(metadata, root)
    io, session = _real_io(root, host)
    monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("fault")))
    with pytest.raises(OSError, match="fault"):
        _real_prepare(io, materialization)
    assert host.actions == ["inspect"]
    assert session.close_attempts == 1


def test_real_adapter_retry_reopens_pre_stop_before_reinspection(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    materialization = _materialization()
    metadata = _metadata().model_copy(update={"materialization_identity": materialization.identity})
    intent = _pre_stop(metadata)
    with RecoveryMetadataStore(root) as store:
        store.publish_pre_stop(intent)
    host = _RealPreparation(metadata, root)
    host.inspect_allowed = False
    io, session = _real_io(root, host)

    assert _real_prepare(io, materialization) == metadata
    assert host.actions == ["first-mutation"]
    assert session.close_attempts == 1


def test_real_adapter_retry_rejects_crossed_pre_stop_before_host_access(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    materialization = _materialization()
    metadata = _metadata().model_copy(update={"materialization_identity": materialization.identity})
    crossed = _pre_stop(metadata).model_copy(update={"plan_identity": "sha256:" + "e" * 64})
    with RecoveryMetadataStore(root) as store:
        store.publish_pre_stop(crossed)
    host = _RealPreparation(metadata, root)
    io, session = _real_io(root, host)

    with pytest.raises(ValueError, match="pre-stop intent does not match"):
        _real_prepare(io, materialization)
    assert host.actions == []
    assert session.close_attempts == 1


def test_real_adapter_retry_rejects_cross_binding_pre_stop_before_host_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    materialization = _materialization()
    metadata = _metadata().model_copy(update={"materialization_identity": materialization.identity})
    intent = _pre_stop(metadata)
    with RecoveryMetadataStore(root) as store:
        store.publish_pre_stop(intent)
    crossed = intent.model_copy(
        update={
            "binding": intent.binding.model_copy(
                update={"activation_id": "00000000-0000-0000-0000-000000000099"}
            )
        }
    )
    original_reopen = RecoveryMetadataStore.reopen_pre_stop

    def reopen_crossed(
        store: RecoveryMetadataStore,
        reference: OpaqueProviderRef,
        binding: ExternalBootActivationBinding,
    ) -> LocalPreStopIntentV1:
        original_reopen(store, reference, binding)
        return crossed

    monkeypatch.setattr(RecoveryMetadataStore, "reopen_pre_stop", reopen_crossed)
    host = _RealPreparation(metadata, root)
    io, session = _real_io(root, host)

    with pytest.raises(ValueError, match="pre-stop intent does not match"):
        _real_prepare(io, materialization)

    assert host.actions == []
    assert session.close_attempts == 1


def test_real_adapter_retry_rejects_substituted_expected_kernel_before_host_access(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    materialization = _materialization()
    metadata = _metadata().model_copy(update={"materialization_identity": materialization.identity})
    crossed = _pre_stop(metadata).model_copy(
        update={
            "expected_running": KernelIdentity(
                architecture="x86_64",
                release="6.12.0",
                gnu_build_id="deadbeef",
            )
        }
    )
    with RecoveryMetadataStore(root) as store:
        store.publish_pre_stop(crossed)
    host = _RealPreparation(metadata, root)
    io, session = _real_io(root, host)

    with pytest.raises(ValueError, match="pre-stop intent does not match"):
        _real_prepare(io, materialization)
    assert host.actions == []
    assert session.close_attempts == 1


@pytest.mark.parametrize(
    ("field", "substitution", "refusal", "intent_reopenable"),
    [
        # Refused by `_validate_preparation_inspection`, which compares the reopened intent
        # against the host it re-inspected. The record itself stays internally consistent, so
        # it can still be reopened.
        (
            "target_projection_sha256",
            "sha256:" + "f" * 64,
            "changed before recovery capture",
            True,
        ),
        # Refused earlier, by the record's own `target_xml_sha256` binding: substituting the
        # XML alone makes the record fail validation, so it cannot even be rebuilt. The
        # guarantee this test exists for — no `define:` reaches the session — holds either
        # way, and now holds one layer sooner.
        (
            "target_xml",
            "<domain><name>substituted</name></domain>",
            "target domain XML digest does not match bytes",
            False,
        ),
    ],
)
def test_real_adapter_rejects_substituted_target_metadata_before_publication_or_definition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    substitution: str,
    refusal: str,
    intent_reopenable: bool,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    materialization = _materialization()
    metadata = _metadata().model_copy(update={"materialization_identity": materialization.identity})
    preparation = _RealPreparation(metadata, root)
    io, session = _real_io(root, preparation)
    original_stop = session.stop_and_require_inactive
    substituted = _pre_stop(metadata).model_copy(update={field: substitution})

    def substitute_after_stop(**kwargs: str) -> None:
        original_stop(**kwargs)
        intent = (
            root
            / f".{metadata.binding.system_id}.{metadata.binding.activation_id}.partial"
            / "intent.json"
        )
        intent.write_bytes(
            json.dumps(
                substituted.model_dump(mode="json", by_alias=True),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
        )

    monkeypatch.setattr(session, "stop_and_require_inactive", substitute_after_stop)

    with pytest.raises(ValueError, match=refusal):
        _real_prepare(io, materialization)

    point = _point(metadata)
    with RecoveryMetadataStore(root) as store:
        if intent_reopenable:
            assert store.reopen_pre_stop(point.recovery_ref, metadata.binding) == substituted
        else:
            with pytest.raises(ValueError, match=refusal):
                store.reopen_pre_stop(point.recovery_ref, metadata.binding)
        with pytest.raises(FileNotFoundError):
            store.reopen(point.recovery_ref, metadata.binding)
    assert not any(action.startswith("define:") for action in preparation.actions)
    assert session.close_attempts == 1


def test_real_adapter_rejects_wrong_domain_state_before_stop(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    materialization = _materialization()
    metadata = _metadata().model_copy(update={"materialization_identity": materialization.identity})
    preparation = _RealPreparation(metadata, root)
    io, session = _real_io(root, preparation)
    session.inspection = replace(
        session.inspection,
        definition_identity="sha256:" + "f" * 64,
    )

    with pytest.raises(ValueError, match="persistent domain inspection"):
        _real_prepare(io, materialization)

    assert preparation.actions == ["inspect"]
    assert session.close_attempts == 1


def test_real_adapter_preserves_prepare_error_when_session_close_fails(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    materialization = _materialization()
    metadata = _metadata().model_copy(update={"materialization_identity": materialization.identity})
    preparation = _RealPreparation(metadata, root)
    preparation.work_fault = True
    io, session = _real_io(root, preparation)
    session.close_fault = True

    with pytest.raises(LookupError, match="prepare primary") as raised:
        _real_prepare(io, materialization)

    assert raised.value.__notes__ == ["cleanup failed: OSError('session close')"]
    assert session.close_attempts == 1


def test_real_adapter_cleanup_retry_accepts_only_exact_tombstone(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    point = _point(metadata)
    host = _RealPreparation(metadata, root)
    io, session = _real_io(root, host)
    ports = LocalLibvirtExternalBoot(io)
    with RecoveryMetadataStore(root) as store:
        store.publish(metadata)

    ports.cleanup(point, OpaqueProviderRef(ref="authority/current"))
    assert host.actions == ["cleanup"]

    ports.cleanup(point, OpaqueProviderRef(ref="authority/current"))
    assert host.actions == ["cleanup"]

    crossed = point.model_copy(update={"plan_identity": "sha256:" + "f" * 64})
    with pytest.raises(ValueError, match="tombstone does not match"):
        ports.cleanup(crossed, OpaqueProviderRef(ref="authority/current"))
    assert host.actions == ["cleanup"]
    assert session.close_attempts == 3


def test_real_adapter_restart_reconstructs_cleanup_receipt(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    point = _point(metadata)
    host = _RealPreparation(metadata, root)
    io, _session = _real_io(root, host)
    with RecoveryMetadataStore(root) as store:
        store.publish(metadata)

    LocalLibvirtExternalBoot(io).cleanup(point, OpaqueProviderRef(ref="authority/current"))
    restarted = LocalLibvirtExternalBoot(io)

    assert (
        restarted.cleanup_receipt(point.binding, OpaqueProviderRef(ref="authority/current"))
        == point
    )
    assert host.actions == ["cleanup"]


def test_real_adapter_rechecks_exact_metadata_before_cleanup_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    point = _point(metadata)
    host = _RealPreparation(metadata, root)
    io, session = _real_io(root, host)
    ports = LocalLibvirtExternalBoot(io)
    with RecoveryMetadataStore(root) as store:
        store.publish(metadata)

    original_reopen = ports._reopen

    def substitute_after_reopen(
        operation: external_boot_module.LocalExternalBootOperation,
        recovery: RecoveryPoint,
    ) -> LocalRecoveryMetadataV1:
        reopened = original_reopen(operation, recovery)
        with RecoveryMetadataStore(root) as store:
            store.record_phase(recovery.recovery_ref, recovery.binding, reopened, "cleaned")
        return reopened

    monkeypatch.setattr(ports, "_reopen", substitute_after_reopen)

    with pytest.raises(ValueError, match="changed before cleanup"):
        ports.cleanup(point, OpaqueProviderRef(ref="authority/current"))

    assert host.actions == []
    assert session.close_attempts == 1


def test_real_adapter_cleanup_close_failure_retains_published_tombstone(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    point = _point(metadata)
    host = _RealPreparation(metadata, root)
    io, session = _real_io(root, host)
    session.close_fault = True
    with RecoveryMetadataStore(root) as store:
        store.publish(metadata)

    with pytest.raises(OSError, match="session close"):
        LocalLibvirtExternalBoot(io).cleanup(
            point,
            OpaqueProviderRef(ref="authority/current"),
        )

    assert host.actions == ["cleanup"]
    with RecoveryMetadataStore(root) as store:
        assert store.cleanup_complete(point.recovery_ref, point)


@pytest.mark.parametrize("authority", ["authority/stale", "authority/foreign"])
def test_real_adapter_cleanup_complete_still_validates_authority(
    tmp_path: Path,
    authority: str,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    point = _point(metadata)
    host = _RealPreparation(metadata, root)
    session = _RealSession(host)
    resolutions: list[str] = []

    def resolve(reference: OpaqueProviderRef) -> LocalExternalBootOperationLease:
        resolutions.append(reference.ref)
        if reference.ref != "authority/current":
            raise ValueError("operation authority is stale or foreign")
        return cast(LocalExternalBootOperationLease, object())

    io = RealLocalExternalBootIO(
        root,
        host,
        _RecordingRecoveryWriter(host),
        resolve,
        cast(LocalExternalBootSessionFactory, _RealSessionFactory(session)),
        32 * 1024**3,
    )
    ports = LocalLibvirtExternalBoot(io)
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
        store.publish_tombstone(reference, metadata.binding, metadata, recovery_point_digest(point))

    with pytest.raises(ValueError, match="stale or foreign"):
        ports.cleanup(point, OpaqueProviderRef(ref=authority))

    assert resolutions == [authority]
    assert host.actions == []
    assert session.close_attempts == 0


class _WriteObservingIO(RealLocalExternalBootIO):
    """Records the session closes before, and the sessions open at, each cleanup store write."""

    def __init__(
        self,
        session: _RealSession,
        root: Path,
        host: _RealPreparation,
        resolve: Callable[[OpaqueProviderRef], LocalExternalBootOperationLease],
        factory: _RealSessionFactory,
    ) -> None:
        super().__init__(
            root,
            host,
            _RecordingRecoveryWriter(host),
            resolve,
            cast(LocalExternalBootSessionFactory, factory),
            32 * 1024**3,
        )
        self.session = session
        self.factory = factory
        self.closes_at_write: list[int] = []
        self.open_sessions_at_write: list[int] = []
        self.open_pins_at_write: list[int] = []

    def _record_write(self) -> None:
        self.closes_at_write.append(self.session.close_attempts)
        self.open_sessions_at_write.append(len(self.factory.expected) - self.session.close_attempts)
        self.open_pins_at_write.append(len(self.factory.pinned) - self.factory.pin_closes)

    def finalize_tombstone(self, recovery: RecoveryPoint, proof: FinalizeCleanupProof) -> None:
        self._record_write()
        super().finalize_tombstone(recovery, proof)

    def adopt_cleanup_quarantine(self, receipt: CleanupQuarantineReceiptV1) -> None:
        self._record_write()
        super().adopt_cleanup_quarantine(receipt)

    def record_cleanup_quarantine(
        self, recovery: RecoveryPoint, proof: FinalizeCleanupProof
    ) -> None:
        self._record_write()
        super().record_cleanup_quarantine(recovery, proof)


def _resolving_io(
    root: Path, host: _RealPreparation, session: _RealSession, resolutions: list[str]
) -> tuple[_WriteObservingIO, _RealSessionFactory]:
    factory = _RealSessionFactory(session)

    def resolve(reference: OpaqueProviderRef) -> LocalExternalBootOperationLease:
        resolutions.append(reference.ref)
        return cast(LocalExternalBootOperationLease, object())

    io = _WriteObservingIO(session, root, host, resolve, factory)
    return io, factory


_EXPECTED_OWNERSHIP = ExpectedOperationOwnership(
    UUID(_BINDING.system_id), UUID(_BINDING.run_id), UUID(_BINDING.activation_id)
)


def test_real_adapter_finalization_replays_exact_proof_under_session(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    point = _point(metadata)
    host = _RealPreparation(metadata, root)
    session = _RealSession(host)
    resolutions: list[str] = []
    io, factory = _resolving_io(root, host, session, resolutions)
    ports = LocalLibvirtExternalBoot(io)
    proof = _cleanup_proof_for(point)
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
        store.publish_tombstone(reference, metadata.binding, metadata, proof.point_digest)

    authority = OpaqueProviderRef(ref="authority/authenticated-by-2140")
    with pytest.raises(ValueError, match="cleanup proof does not match"):
        ports.finalize_cleanup_tombstone(
            point, proof.model_copy(update={"point_digest": "sha256:" + "0" * 64}), authority
        )
    assert resolutions == []
    ports.finalize_cleanup_tombstone(point, proof, authority)
    ports.finalize_cleanup_tombstone(point, proof, authority)

    assert resolutions == [authority.ref] * 2
    assert factory.expected == [_EXPECTED_OWNERSHIP] * 2
    assert io.closes_at_write == [0, 1]
    assert session.close_attempts == 2
    assert not (root / recovery_directory_name(point.recovery_ref, point.binding)).exists()


def test_finalization_prunes_empty_activation_parents_on_first_call_and_replay(
    tmp_path: Path,
) -> None:
    """Sessions opened after cleanup re-create the pruned parents; finalization removes them."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    point = _point(metadata)
    proof = _cleanup_proof_for(point)
    activation = root / _BINDING.system_id / _BINDING.run_id / _BINDING.activation_id

    def recreate_parents() -> None:
        activation.mkdir(mode=0o700, parents=True)
        for directory in (activation.parent.parent, activation.parent):
            directory.chmod(0o700)

    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
        store.publish_tombstone(reference, metadata.binding, metadata, proof.point_digest)
        for _attempt in range(2):
            recreate_parents()
            store.finalize_tombstone(reference, point, proof)
            assert not (root / _BINDING.system_id).exists()
            assert store.exact_recovery_absence(_BINDING)


def test_real_adapter_quarantine_records_under_session_without_artifact_parents(
    tmp_path: Path,
) -> None:
    """A session open creates no artifact parents (ADR-0710), so quarantine records under the
    session and exact absence stays provable."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    point = _point(metadata)
    host = _RealPreparation(metadata, root)
    session = _RealSession(host)
    resolutions: list[str] = []
    io, factory = _resolving_io(root, host, session, resolutions)
    ports = LocalLibvirtExternalBoot(io)
    proof = _cleanup_proof_for(point)
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
        store.publish_tombstone(reference, metadata.binding, metadata, proof.point_digest)

    authority = OpaqueProviderRef(ref="authority/authenticated-by-2140")
    with pytest.raises(ValueError, match="cleanup proof does not match"):
        ports.record_cleanup_quarantine(
            point, proof.model_copy(update={"point_digest": "sha256:" + "0" * 64}), authority
        )
    other = point.model_copy(update={"plan_identity": "sha256:" + "7" * 64})
    with (
        RecoveryMetadataStore(root) as store,
        pytest.raises(ValueError, match="tombstone does not match"),
    ):
        store.record_cleanup_quarantine(other, _cleanup_proof_for(other))
    assert resolutions == []
    ports.record_cleanup_quarantine(point, proof, authority)

    assert resolutions == [authority.ref]
    assert factory.expected == [_EXPECTED_OWNERSHIP]
    assert io.closes_at_write == [0]
    assert session.close_attempts == 1
    assert not (root / metadata.binding.system_id).exists()
    with RecoveryMetadataStore(root) as store:
        receipt = store.read_cleanup_quarantine(point.binding)
    assert receipt is not None and receipt.proof == proof


def test_cleanup_writes_refuse_without_an_operation_session(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    point = _point(metadata)
    host = _RealPreparation(metadata, root)

    def refuse(_authority: OpaqueProviderRef) -> LocalExternalBootOperationLease:
        raise RuntimeError("operation lease is not active")

    io = RealLocalExternalBootIO(
        root,
        host,
        _RecordingRecoveryWriter(host),
        refuse,
        cast(LocalExternalBootSessionFactory, _RealSessionFactory(_RealSession(host))),
        32 * 1024**3,
    )
    ports = LocalLibvirtExternalBoot(io)
    proof = _cleanup_proof_for(point)
    authority = OpaqueProviderRef(ref="authority/current")
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
        store.publish_tombstone(reference, metadata.binding, metadata, proof.point_digest)

    with pytest.raises(RuntimeError, match="operation lease is not active"):
        ports.record_cleanup_quarantine(point, proof, authority)
    with pytest.raises(RuntimeError, match="operation lease is not active"):
        ports.finalize_cleanup_tombstone(point, proof, authority)

    with RecoveryMetadataStore(root) as store:
        assert store.read_cleanup_quarantine(point.binding) is None
        assert store.cleanup_complete(point.recovery_ref, point)


def _production_ports(
    root: Path, events: list[str], *, torn_down: bool = False
) -> tuple[LocalLibvirtExternalBoot, LocalOperationLeaseScope]:
    """The production session stack over `root`, with only libvirt faked.

    `torn_down` models a System whose domain and overlay are gone: any libvirt use fails.
    """
    system_id = UUID(_BINDING.system_id)
    domain = Domain(events, _session_xml(overlay=overlay_path(system_id), system_id=system_id))

    def connect() -> Conn:
        if torn_down:
            raise AssertionError("a torn-down System must not be reached through libvirt")
        return Conn(events, domain)

    factory = LocalExternalBootSessionFactory(
        connect=connect,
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
    return LocalLibvirtExternalBoot(io), scope


def test_session_pinned_cleanup_writes_keep_exact_recovery_absence(tmp_path: Path) -> None:
    """#3012: quarantine, finalization and its ADR-0586 replay leave nothing behind."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    point = _point(metadata)
    system_id = UUID(_BINDING.system_id)
    events: list[str] = []
    ports, scope = _production_ports(root, events)
    proof = _cleanup_proof_for(point)
    authority = OpaqueProviderRef(ref="authority/current")
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
        store.publish_tombstone(reference, metadata.binding, metadata, proof.point_digest)

    with pytest.raises(RuntimeError, match="operation lease is not active"):
        ports.record_cleanup_quarantine(point, proof, authority)
    for write in (
        ports.record_cleanup_quarantine,
        ports.finalize_cleanup_tombstone,
        ports.finalize_cleanup_tombstone,
    ):
        with scope.issue(authority, _BINDING):
            write(point, proof, authority)
        assert not (root / _BINDING.system_id).exists()

    assert events.count(f"domain.open:kdive-{system_id}") == 3
    assert list(root.iterdir()) == []
    with RecoveryMetadataStore(root) as store:
        assert store.exact_recovery_absence(_BINDING)


def _quarantined(root: Path) -> tuple[RecoveryPoint, CleanupQuarantineReceiptV1]:
    """Seed a tombstone and its unmanaged cleanup quarantine through the store alone."""
    metadata = _metadata("recovered")
    point = _point(metadata)
    proof = _cleanup_proof_for(point)
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
        store.publish_tombstone(reference, metadata.binding, metadata, proof.point_digest)
        store.record_cleanup_quarantine(point, proof)
        receipt = store.read_cleanup_quarantine(point.binding)
    assert receipt is not None and not receipt.managed
    return point, receipt


def _dispose(
    ports: LocalLibvirtExternalBoot, disposition: str
) -> Callable[[RecoveryObjectBinding, OpaqueProviderRef, str], RecoveryObjectObservation]:
    return ports.delete_recovery_object if disposition == "delete" else ports.adopt_object


def _assert_disposed(root: Path, point: RecoveryPoint, disposition: str) -> None:
    with RecoveryMetadataStore(root) as store:
        receipt = store.read_cleanup_quarantine(point.binding)
        if disposition == "delete":
            assert receipt is None
            assert store.exact_recovery_absence(point.binding)
        else:
            assert receipt is not None and receipt.managed


def test_real_adapter_finalization_leaves_an_adopted_receipt_in_place(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    point, receipt = _quarantined(root)
    with RecoveryMetadataStore(root) as store:
        store.adopt_cleanup_quarantine(receipt)
    host = _RealPreparation(_metadata("recovered"), root)
    io, _factory = _resolving_io(root, host, _RealSession(host), [])
    ports = LocalLibvirtExternalBoot(io)

    ports.finalize_cleanup_tombstone(
        point, _cleanup_proof_for(point), OpaqueProviderRef(ref="authority/current")
    )

    assert (root / recovery_directory_name(point.recovery_ref, point.binding)).is_dir()
    with RecoveryMetadataStore(root) as store:
        held = store.read_cleanup_quarantine(point.binding)
    assert held == receipt.model_copy(update={"managed": True})


def test_re_recording_never_un_adopts_a_cleanup_quarantine(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    point, receipt = _quarantined(root)
    with RecoveryMetadataStore(root) as store:
        store.adopt_cleanup_quarantine(receipt)
        store.record_cleanup_quarantine(point, _cleanup_proof_for(point))
        held = store.read_cleanup_quarantine(point.binding)
    assert held == receipt.model_copy(update={"managed": True})


def test_system_teardown_keeps_an_adopted_receipt(tmp_path: Path) -> None:
    """#3467: teardown leaves an adopted receipt, as release finalize does (#3435)."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    point, receipt = _quarantined(root)
    io = _system_teardown_io(root, _SystemTeardownSession())
    intent = _teardown_intent()
    authority = OpaqueProviderRef(ref="authority/current")
    assert not io.system_teardown_recovery_is_absent(intent, authority)
    with RecoveryMetadataStore(root) as store:
        store.adopt_cleanup_quarantine(receipt)

    # A session opened before ADR-0710 re-creates the activation's empty parents (#2898).
    parent = root
    for name in (_BINDING.system_id, _BINDING.run_id, _BINDING.activation_id):
        parent = parent / name
        parent.mkdir(mode=0o700)

    io.discard_system_teardown_recovery(intent, point, _cleanup_proof_for(point), authority)

    directory = root / recovery_directory_name(point.recovery_ref, point.binding)
    assert directory.is_dir()
    assert sorted(path.name for path in directory.iterdir()) == [
        "cleanup-quarantine.json",
        "tombstone.json",
    ]
    assert not (root / _BINDING.system_id).exists()
    assert io.system_teardown_recovery_is_absent(intent, authority)
    assert io.begin_system_teardown(intent, authority).recovery_absent
    assert io.teardown_system(intent, authority).complete
    observed = io.observe_system_teardown(intent, authority)
    assert observed.recovery_absent
    assert not observed.quarantine_retained
    with RecoveryMetadataStore(root) as store:
        assert store.read_cleanup_quarantine(point.binding) == receipt.model_copy(
            update={"managed": True}
        )
        assert not store.exact_recovery_absence(point.binding)


def test_system_teardown_drops_residue_beside_an_adopted_receipt(tmp_path: Path) -> None:
    """A crash inside publish_tombstone leaves the intent beside the receipt it later proves."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    point, receipt = _quarantined(root)
    directory = root / recovery_directory_name(point.recovery_ref, point.binding)
    residue = directory / "intent.json"
    residue.write_bytes(recovery_store_module._canonical_record_bytes(_metadata("recovered")))
    residue.chmod(0o600)
    with RecoveryMetadataStore(root) as store:
        store.adopt_cleanup_quarantine(receipt)
    io = _system_teardown_io(root, _SystemTeardownSession())
    intent = _teardown_intent()
    authority = OpaqueProviderRef(ref="authority/current")
    assert io.system_teardown_recovery_point(intent, authority) == point

    io.discard_system_teardown_recovery(intent, point, _cleanup_proof_for(point), authority)

    assert sorted(path.name for path in directory.iterdir()) == [
        "cleanup-quarantine.json",
        "tombstone.json",
    ]
    assert io.teardown_system(intent, authority).complete


def test_system_teardown_absence_refuses_a_tombstone_the_adopted_receipt_does_not_name(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    point, receipt = _quarantined(root)
    with RecoveryMetadataStore(root) as store:
        store.adopt_cleanup_quarantine(receipt)
    moved = point.model_copy(update={"plan_identity": "sha256:" + "7" * 64})
    other = CleanupTombstoneV1(
        binding=point.binding,
        recovery_point=moved,
        point_digest=recovery_point_digest(moved),
    )
    directory = root / recovery_directory_name(point.recovery_ref, point.binding)
    (directory / "tombstone.json").write_bytes(recovery_store_module._canonical_record_bytes(other))

    with RecoveryMetadataStore(root) as store:
        assert not store.exact_recovery_absence(point.binding, adopted_receipt_absent=True)


def test_system_teardown_keeps_a_receipt_adopted_after_its_unmanaged_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3467: an adoption landing between the discard path's read and finalize is kept."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    point, receipt = _quarantined(root)
    io = _system_teardown_io(root, _SystemTeardownSession())
    intent = _teardown_intent()
    authority = OpaqueProviderRef(ref="authority/current")
    cleanup_complete = RecoveryMetadataStore.cleanup_complete

    def adopt_then_check(
        store: RecoveryMetadataStore, reference: OpaqueProviderRef, recovery: RecoveryPoint
    ) -> bool:
        with RecoveryMetadataStore(root) as racing:
            racing.adopt_cleanup_quarantine(receipt)
        return cleanup_complete(store, reference, recovery)

    monkeypatch.setattr(RecoveryMetadataStore, "cleanup_complete", adopt_then_check)

    io.discard_system_teardown_recovery(intent, point, _cleanup_proof_for(point), authority)

    with RecoveryMetadataStore(root) as store:
        assert store.read_cleanup_quarantine(point.binding) == receipt.model_copy(
            update={"managed": True}
        )
    assert io.teardown_system(intent, authority).complete


def test_record_cleanup_quarantine_keeps_a_receipt_adopted_before_its_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3492: an adoption cannot land between the managed check and the replace."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    point, receipt = _quarantined(root)
    replace = recovery_store_module._replace_private_file
    outcome: list[object] = []

    def adopt_first(*args: Any, **kwargs: Any) -> object:
        if outcome:  # only the writer under test is hooked, not the racing adoption's replace
            return replace(*args, **kwargs)

        def adopt() -> None:
            with RecoveryMetadataStore(root) as racing:
                racing.adopt_cleanup_quarantine(receipt)

        worker = threading.Thread(target=adopt)
        outcome.append(worker)
        worker.start()
        worker.join(timeout=0.5)  # blocked on the directory lock while the writer holds it
        assert worker.is_alive()
        return replace(*args, **kwargs)

    monkeypatch.setattr(recovery_store_module, "_replace_private_file", adopt_first)
    with RecoveryMetadataStore(root) as store:
        store.record_cleanup_quarantine(point, _cleanup_proof_for(point))
    monkeypatch.undo()
    worker = outcome[0]
    assert isinstance(worker, threading.Thread)
    worker.join(timeout=10)
    assert not worker.is_alive()
    with RecoveryMetadataStore(root) as store:
        held = store.read_cleanup_quarantine(point.binding)
    assert held == receipt.model_copy(update={"managed": True})


def test_re_recording_replaces_an_unmanaged_cleanup_quarantine(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    point, receipt = _quarantined(root)
    proof = _cleanup_proof_for(point).model_copy(update={"journal_sequence": 99})
    assert proof != receipt.proof
    with RecoveryMetadataStore(root) as store:
        store.record_cleanup_quarantine(point, proof)
        held = store.read_cleanup_quarantine(point.binding)
    assert held == receipt.model_copy(update={"proof": proof})


def test_record_cleanup_quarantine_rejects_a_tombstone_finalized_before_its_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3517: a finalize landing between the early read and the lock leaves no receipt."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    point, _receipt = _quarantined(root)
    directory = root / recovery_directory_name(point.recovery_ref, point.binding)
    flock = fcntl.flock
    finalized: list[bool] = []

    def finalize_then_lock(fd: int, operation: int) -> None:
        if not finalized:  # finalize's under-lock unlinks land before the writer locks
            finalized.append(True)
            (directory / "cleanup-quarantine.json").unlink()
            (directory / "tombstone.json").unlink()
        flock(fd, operation)

    monkeypatch.setattr(recovery_store_module.fcntl, "flock", finalize_then_lock)
    with RecoveryMetadataStore(root) as store, pytest.raises(FileNotFoundError):
        store.record_cleanup_quarantine(point, _cleanup_proof_for(point))
    monkeypatch.undo()

    assert list(directory.iterdir()) == []


@pytest.mark.parametrize("operation", ["adopt", "finalize"])
def test_receipt_decisions_wait_for_the_activation_directory_lock(
    tmp_path: Path, operation: str
) -> None:
    """#3467: adoption and finalize serialize on one lock over the receipt's directory."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    point, receipt = _quarantined(root)
    directory = root / recovery_directory_name(point.recovery_ref, point.binding)

    def run() -> None:
        with RecoveryMetadataStore(root) as store:
            if operation == "adopt":
                store.adopt_cleanup_quarantine(receipt)
            else:
                store.finalize_tombstone(point.recovery_ref, point, _cleanup_proof_for(point))

    held = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        worker = threading.Thread(target=run)
        worker.start()
        worker.join(timeout=0.5)
        assert worker.is_alive()
        assert (directory / "cleanup-quarantine.json").read_bytes() == (
            recovery_store_module._canonical_record_bytes(receipt)
        )
    finally:
        os.close(held)
    worker.join(timeout=10)
    assert not worker.is_alive()


@pytest.mark.parametrize("disposition", ["delete", "adopt"])
def test_recovery_object_writes_run_under_one_session(tmp_path: Path, disposition: str) -> None:
    """#3045: the re-read and the store write run in their own pinned session."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    point, receipt = _quarantined(root)
    metadata = _metadata("recovered")
    host = _RealPreparation(metadata, root)
    session = _RealSession(host)
    resolutions: list[str] = []
    io, factory = _resolving_io(root, host, session, resolutions)
    dispose = _dispose(LocalLibvirtExternalBoot(io), disposition)
    observed = LocalLibvirtExternalBoot._quarantine_observation(receipt)
    authority = OpaqueProviderRef(ref="authority/current")

    with pytest.raises(ValueError, match="observation changed"):
        dispose(observed.binding, authority, "sha256:" + "0" * 64)
    assert resolutions == [authority.ref]
    assert io.open_pins_at_write == []

    dispose(observed.binding, authority, observed.observed_digest)

    assert resolutions == [authority.ref] * 4
    assert factory.expected == []
    assert factory.pinned == [_EXPECTED_OWNERSHIP] * 4
    assert factory.pin_closes == 4
    assert io.open_pins_at_write == [1]
    assert io.open_sessions_at_write == [0]
    assert session.close_attempts == 0
    _assert_disposed(root, point, disposition)


class _SecondPinRefused(_RealSessionFactory):
    def open_pinned(
        self,
        lease: LocalExternalBootOperationLease,
        expected: ExpectedOperationOwnership,
    ) -> _RealPin:
        if len(self.pinned) == 1:
            raise ValueError("operation lease does not match expected ownership")
        return super().open_pinned(lease, expected)


@pytest.mark.parametrize("disposition", ["delete", "adopt"])
@pytest.mark.parametrize("refusal", ["lease", "ownership"])
def test_recovery_object_writes_refuse_when_the_write_session_cannot_open(
    tmp_path: Path, disposition: str, refusal: str
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    point, receipt = _quarantined(root)
    host = _RealPreparation(_metadata("recovered"), root)
    session = _RealSession(host)
    factory = _SecondPinRefused(session) if refusal == "ownership" else _RealSessionFactory(session)
    resolutions: list[str] = []

    def resolve(reference: OpaqueProviderRef) -> LocalExternalBootOperationLease:
        resolutions.append(reference.ref)
        if refusal == "lease" and len(resolutions) == 2:
            raise RuntimeError("operation lease is not active")
        return cast(LocalExternalBootOperationLease, object())

    io = _WriteObservingIO(session, root, host, resolve, factory)
    dispose = _dispose(LocalLibvirtExternalBoot(io), disposition)
    observed = LocalLibvirtExternalBoot._quarantine_observation(receipt)

    with pytest.raises((RuntimeError, ValueError), match="lease is not active|does not match"):
        dispose(
            observed.binding, OpaqueProviderRef(ref="authority/current"), observed.observed_digest
        )

    assert len(resolutions) == 2
    assert io.open_pins_at_write == []
    with RecoveryMetadataStore(root) as store:
        assert store.read_cleanup_quarantine(point.binding) == receipt
        assert store.cleanup_complete(point.recovery_ref, point)


@pytest.mark.parametrize("disposition", ["delete", "adopt"])
def test_session_pinned_recovery_object_writes_with_the_production_factory(
    tmp_path: Path, disposition: str
) -> None:
    """#3045: one lease per port call, as `_offload_recovery_object` issues it."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    point, receipt = _quarantined(root)
    events: list[str] = []
    ports, scope = _production_ports(root, events)
    dispose = _dispose(ports, disposition)
    observed = LocalLibvirtExternalBoot._quarantine_observation(receipt)
    authority = OpaqueProviderRef(ref="authority/current")

    with pytest.raises(RuntimeError, match="operation lease is not active"):
        dispose(observed.binding, authority, observed.observed_digest)
    with RecoveryMetadataStore(root) as store:
        assert store.read_cleanup_quarantine(point.binding) == receipt

    with scope.issue(authority, _BINDING):
        result = dispose(observed.binding, authority, observed.observed_digest)

    assert not [event for event in events if event.startswith("domain.open")]
    _assert_disposed(root, point, disposition)
    if disposition == "adopt":
        assert result.present and result.managed
        return
    assert not result.present
    assert list(root.iterdir()) == []
    with scope.issue(authority, _BINDING):
        assert not ports.observe_object(observed.binding, authority).present


@pytest.mark.parametrize("disposition", ["delete", "adopt"])
def test_quarantine_port_reaches_an_unmanaged_receipt_after_teardown(
    tmp_path: Path, disposition: str
) -> None:
    """#3489: no domain, overlay or libvirt connection is needed to dispose of a row."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    point, receipt = _quarantined(root)
    ports, scope = _production_ports(root, [], torn_down=True)
    authority = OpaqueProviderRef(ref="authority/current")
    observed = LocalLibvirtExternalBoot._quarantine_observation(receipt)

    with scope.issue(authority, _BINDING):
        assert ports.quarantined_objects(point.binding, authority) == (observed,)
        assert ports.observe_object(observed.binding, authority) == observed
        _dispose(ports, disposition)(observed.binding, authority, observed.observed_digest)

    _assert_disposed(root, point, disposition)


@pytest.mark.parametrize("swap", ["other-proof", "already-managed"])
def test_adopt_refuses_a_receipt_replaced_between_observe_and_the_pin(
    tmp_path: Path, swap: str
) -> None:
    """#3518: the digest is rechecked inside the pin, as delete_recovery_object does."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    point, receipt = _quarantined(root)
    ports, scope = _production_ports(root, [], torn_down=True)
    authority = OpaqueProviderRef(ref="authority/current")
    observed = LocalLibvirtExternalBoot._quarantine_observation(receipt)
    other = _cleanup_proof_for(point).model_copy(update={"journal_digest": "sha256:" + "8" * 64})
    io = ports._io
    real_open_pinned = io.open_pinned
    pins: list[int] = []

    def swapping_open_pinned(*args: Any) -> Any:
        pins.append(1)
        if len(pins) == 2:
            with RecoveryMetadataStore(root) as store:
                if swap == "other-proof":
                    store.record_cleanup_quarantine(point, other)
                else:
                    store.adopt_cleanup_quarantine(receipt)
        return real_open_pinned(*args)

    setattr(io, "open_pinned", swapping_open_pinned)  # noqa: B010
    with (
        scope.issue(authority, _BINDING),
        pytest.raises(ValueError, match="observation changed before adopt"),
    ):
        ports.adopt_object(observed.binding, authority, observed.observed_digest)

    with RecoveryMetadataStore(root) as store:
        kept = store.read_cleanup_quarantine(point.binding)
    assert kept is not None
    if swap == "other-proof":
        assert not kept.managed and kept.proof == other
    else:
        assert kept.managed and kept.proof == receipt.proof


def test_quarantine_port_observes_a_kept_managed_receipt_after_teardown(tmp_path: Path) -> None:
    """#3489: the receipt #3467 keeps is observable, not listable, and never deleted."""
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    point, receipt = _quarantined(root)
    with RecoveryMetadataStore(root) as store:
        store.adopt_cleanup_quarantine(receipt)
    ports, scope = _production_ports(root, [], torn_down=True)
    authority = OpaqueProviderRef(ref="authority/current")

    with scope.issue(authority, _BINDING):
        assert ports.quarantined_objects(point.binding, authority) == ()
        kept = ports.observe_object(
            LocalLibvirtExternalBoot._quarantine_observation(
                receipt.model_copy(update={"managed": True})
            ).binding,
            authority,
        )
        assert kept.present and kept.managed
        with pytest.raises(ValueError, match="observation changed before delete"):
            ports.delete_recovery_object(kept.binding, authority, kept.observed_digest)
        assert ports.adopt_object(kept.binding, authority, kept.observed_digest).managed

    with RecoveryMetadataStore(root) as store:
        assert store.read_cleanup_quarantine(point.binding) is not None


def test_open_pinned_closes_the_pin_and_notes_a_failed_close() -> None:
    class FailingPin(_RealPin):
        def close(self) -> None:
            super().close()
            raise OSError("close secondary")

    class Factory(_RealSessionFactory):
        def open_pinned(
            self, lease: LocalExternalBootOperationLease, expected: ExpectedOperationOwnership
        ) -> _RealPin:
            del lease
            self.pinned.append(expected)
            return FailingPin(self)

    factory = Factory(cast(_RealSession, object()))
    io = RealLocalExternalBootIO(
        Path("/unused"),
        cast(LocalExternalBootMaterializer, object()),
        cast(GuestRecoveryWriter, object()),
        lambda _authority: cast(LocalExternalBootOperationLease, object()),
        cast(LocalExternalBootSessionFactory, factory),
        1024,
    )

    with (
        pytest.raises(RuntimeError, match="body") as raised,
        io.open_pinned(OpaqueProviderRef(ref="authority/current"), _EXPECTED_OWNERSHIP),
    ):
        raise RuntimeError("body")

    assert factory.pin_closes == 1
    assert any("close secondary" in note for note in raised.value.__notes__)


def _preparation_request(phase: str) -> ExternalBootPreparationRequest:
    return ExternalBootPreparationRequest(
        phase=cast(Literal["materialize", "prepare"], phase),
        plan=_plan(),
        binding=_BINDING,
        authority=OpaqueProviderRef(ref="authority/current"),
        operation_identity=f"{phase}-operation",
    )


def test_preparation_receipt_store_reopens_canonical_partial_and_complete_records(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    request = _preparation_request("materialize")
    receipt = ExternalBootPreparationObservation(
        state="materialized",
        binding=request.binding,
        plan_identity=request.plan.identity,
        authority=request.authority,
        operation_identity=request.operation_identity,
        materialization=_materialization().model_copy(
            update={"plan_identity": request.plan.identity}
        ),
    )
    assert receipt.materialization is not None
    with RecoveryMetadataStore(root) as store:
        store.publish_preparation(receipt)
        assert store.observe_preparation(request) == receipt
        store.publish_pre_stop(
            _pre_stop(_metadata()).model_copy(
                update={
                    "plan_identity": receipt.plan_identity,
                    "materialization_identity": receipt.materialization.identity,
                }
            )
        )
        assert store.observe_preparation(request) == receipt


def test_local_preparation_receipt_replay_avoids_second_provider_mutation() -> None:
    io = _ExternalIO(_metadata())
    ports = LocalLibvirtExternalBoot(io)
    request = _preparation_request("materialize")

    first = ports.execute_preparation(request)
    second = ports.execute_preparation(request)

    assert first == second == ports.observe_preparation(request)
    assert io.actions == ["materialize"]


def test_preparation_receipt_adoption_rebinds_without_materialization(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    predecessor = _preparation_request("materialize")
    materialization = _materialization().model_copy(
        update={"plan_identity": predecessor.plan.identity}
    )
    receipt = ExternalBootPreparationObservation(
        state="materialized",
        binding=predecessor.binding,
        plan_identity=predecessor.plan.identity,
        authority=predecessor.authority,
        operation_identity=predecessor.operation_identity,
        materialization=materialization,
    )
    successor = predecessor.model_copy(
        update={
            "authority": OpaqueProviderRef(ref="authority/successor"),
            "operation_identity": "materialize-successor",
        }
    )

    with RecoveryMetadataStore(root) as store:
        store.publish_preparation(receipt)
        with pytest.raises(ValueError, match="cannot be adopted"):
            store.adopt_preparation(successor, predecessor, "sha256:" + "0" * 64)
        assert store.observe_preparation(predecessor) == receipt
        adopted = store.adopt_preparation(successor, predecessor, receipt.identity)

    assert adopted.materialization == materialization
    assert adopted.authority == successor.authority
    assert adopted.operation_identity == successor.operation_identity

    foreign = predecessor.model_copy(
        update={"authority": OpaqueProviderRef(ref="authority/foreign")}
    )
    with RecoveryMetadataStore(root) as store:
        with pytest.raises(ValueError, match="identity conflicts"):
            store.adopt_preparation(successor, foreign, receipt.identity)
        assert store.observe_preparation(successor) == adopted


def test_local_prepare_receipt_replay_avoids_second_provider_mutation() -> None:
    io = _ExternalIO(_metadata())
    ports = LocalLibvirtExternalBoot(io)
    ports.execute_preparation(_preparation_request("materialize"))
    request = _preparation_request("prepare")

    first = ports.execute_preparation(request)
    second = ports.execute_preparation(request)

    assert first == second == ports.observe_preparation(request)
    assert io.actions == ["materialize", "prepare"]


def test_accounted_cleanup_removes_preparation_receipt(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    point = _point(metadata)
    request = _preparation_request("materialize")
    receipt = ExternalBootPreparationObservation(
        state="materialized",
        binding=metadata.binding,
        plan_identity=metadata.plan_identity,
        authority=request.authority,
        operation_identity=request.operation_identity,
        materialization=_materialization().model_copy(
            update={"plan_identity": metadata.plan_identity}
        ),
    )
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
        store.publish_preparation(receipt)
        store.publish_tombstone(reference, metadata.binding, metadata, recovery_point_digest(point))
        assert store.observe_preparation(request).state == "absent"


def test_six_port_activation_recovery_and_cleanup_ordering() -> None:
    io = _ExternalIO(_metadata())
    ports = LocalLibvirtExternalBoot(io)
    point = _point(io.metadata)
    authority = OpaqueProviderRef(ref="authority/current")

    ports.activate(point, authority)
    assert io.actions == [
        "reopen",
        "activate-modules",
        "phase:module-restored",
        "reopen",
        "define-target",
        "phase:target-defined",
    ]
    io.actions.clear()
    assert ports.observe(point, authority).identity.release == "6.12.0"
    assert io.actions == ["reopen", "observe-running"]

    io.actions.clear()
    ports.recover(point, authority)
    assert io.actions == [
        "reopen",
        "recover-modules",
        "phase:module-restored",
        "reopen",
        "define-source",
        "phase:source-restored",
        "reopen",
        "restore-power",
        "phase:recovered",
    ]
    io.actions.clear()
    ports.cleanup(point, authority)
    assert io.actions == ["reopen", "cleanup"]


@pytest.mark.parametrize("phase", ["target-defined", "module-restored", "source-restored"])
def test_teardown_recovery_records_recovered_without_restoring_power(phase: str) -> None:
    """#2898: a teardown settles recovery without booting the domain it will destroy."""
    io = _ExternalIO(_metadata().model_copy(update={"phase": phase, "prior_power": "running"}))
    ports = LocalLibvirtExternalBoot(io)
    point = _point(io.metadata)

    ports.recover(point, OpaqueProviderRef(ref="authority/current"), restore_power=False)

    assert "restore-power" not in io.actions
    assert io.actions[-1] == "phase:recovered"
    assert io.metadata.phase == "recovered"


def test_recovery_restores_power_by_default_from_source_restored() -> None:
    io = _ExternalIO(
        _metadata().model_copy(update={"phase": "source-restored", "prior_power": "running"})
    )
    ports = LocalLibvirtExternalBoot(io)

    ports.recover(_point(io.metadata), OpaqueProviderRef(ref="authority/current"))

    assert io.actions == ["reopen", "restore-power", "phase:recovered"]


def test_reopen_rejects_complete_point_substitution_before_mutation() -> None:
    io = _ExternalIO(_metadata())
    ports = LocalLibvirtExternalBoot(io)
    point = _point(io.metadata).model_copy(update={"plan_identity": "sha256:" + "f" * 64})
    with pytest.raises(ValueError, match="does not match"):
        ports.activate(point, OpaqueProviderRef(ref="authority/current"))
    assert io.actions == ["reopen"]


def test_observe_requires_durable_target_definition() -> None:
    io = _ExternalIO(_metadata("module-restored"))
    with pytest.raises(ValueError, match="target-defined"):
        LocalLibvirtExternalBoot(io).observe(
            _point(io.metadata), OpaqueProviderRef(ref="authority/current")
        )
    assert io.actions == ["reopen"]


def test_finalize_requires_exact_cleanup_proof_binding_and_point() -> None:
    io = _ExternalIO(_metadata("recovered"))
    ports = LocalLibvirtExternalBoot(io)
    point = _point(io.metadata)
    ports.cleanup(point, OpaqueProviderRef(ref="authority/current"))
    proof = FinalizeCleanupProof(
        point_digest=recovery_point_digest(point),
        binding=point.binding,
        operation_id="00000000-0000-0000-0000-000000000004",
        attempt_id="00000000-0000-0000-0000-000000000005",
        journal_sequence=1,
        journal_digest="sha256:" + "d" * 64,
        phase="mutation-started",
    )
    ports.finalize_cleanup_tombstone(point, proof, OpaqueProviderRef(ref="authority/current"))
    assert io.actions[-2:] == ["cleanup", "finalize"]

    wrong = proof.model_copy(update={"point_digest": "sha256:" + "e" * 64})
    with pytest.raises(ValueError, match="proof"):
        ports.finalize_cleanup_tombstone(point, wrong, OpaqueProviderRef(ref="authority/current"))


def test_finalize_passes_authenticated_journal_fields_without_local_interpretation() -> None:
    io = _ExternalIO(_metadata("recovered"))
    ports = LocalLibvirtExternalBoot(io)
    point = _point(io.metadata)
    proof = FinalizeCleanupProof(
        point_digest=recovery_point_digest(point),
        binding=point.binding,
        operation_id="00000000-0000-0000-0000-000000000099",
        attempt_id="00000000-0000-0000-0000-000000000098",
        journal_sequence=999,
        journal_digest="sha256:" + "f" * 64,
        phase="mutation-started",
    )
    authority = OpaqueProviderRef(ref="authority/current")
    ports.finalize_cleanup_tombstone(point, proof, authority)
    assert io.finalized_proof is proof

    crossed = proof.model_copy(
        update={
            "binding": proof.binding.model_copy(
                update={"activation_id": "00000000-0000-0000-0000-000000000097"}
            )
        }
    )
    with pytest.raises(ValueError, match="proof"):
        ports.finalize_cleanup_tombstone(point, crossed, authority)


def test_recovery_metadata_refuses_a_substituted_target_xml() -> None:
    values = _metadata().model_dump(mode="json", by_alias=True)
    values["target_xml"] = values["target_xml"] + " "
    with pytest.raises(ValidationError, match="target domain XML digest"):
        LocalRecoveryMetadataV1.model_validate(values)


def test_pre_stop_intent_refuses_a_substituted_target_xml() -> None:
    values = _pre_stop(_metadata()).model_dump(mode="json", by_alias=True)
    values["target_xml"] = values["target_xml"] + " "
    with pytest.raises(ValidationError, match="target domain XML digest"):
        LocalPreStopIntentV1.model_validate(values)


def _substitute_target_xml_on_disk(root: Path, name: str) -> str:
    """Rewrite ``target_xml`` in a published record, leaving every other field alone."""
    record = root / name / "intent.json"
    payload = json.loads(record.read_text())
    payload["target_xml"] = payload["target_xml"] + " "
    record.write_text(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    return cast(str, payload["target_xml"])


def test_a_target_xml_substituted_on_disk_is_refused_at_reopen(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
        name = recovery_directory_name(reference, metadata.binding)
        _substitute_target_xml_on_disk(root, name)
        with pytest.raises(ValidationError, match="target domain XML digest"):
            store.reopen(reference, metadata.binding)


def test_activate_never_defines_a_target_xml_substituted_on_disk(tmp_path: Path) -> None:
    """The digest binding stops a substituted record before the coordinator can use it.

    ``define_target`` reaches ``self._session.define_xml(metadata.target_xml)``, and
    ``_host_state`` compares ``inspection.xml`` against ``metadata.target_xml.encode()``, so
    both take a ``LocalRecoveryMetadataV1``. Binding ``target_xml`` to its own digest means no
    such instance can carry substituted bytes: the store refuses to rebuild one, and
    ``activate`` fails at ``_reopen`` before any host access.

    The discriminating assertion is the ``match``, not the absent ``define:`` action. Delete
    the ``target_xml_sha256`` comparison from the validator and the substituted record
    validates, so the failure changes to ``_host_state``'s "observed domain XML does not
    match recovery metadata" and this test goes red on the message it required.
    """
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("module-restored")
    host = _RealPreparation(metadata, root)
    io, _session = _real_io(root, host)
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
        name = recovery_directory_name(reference, metadata.binding)
    _substitute_target_xml_on_disk(root, name)

    with pytest.raises(ValidationError, match="target domain XML digest"):
        LocalLibvirtExternalBoot(io).activate(
            _point(metadata), OpaqueProviderRef(ref="authority/current")
        )

    assert [action for action in host.actions if action.startswith("define:")] == []


def test_finalization_continues_a_matching_recovery_record_left_by_publication(
    tmp_path: Path,
) -> None:
    """`publish_tombstone` writes the tombstone and *then* unlinks `intent.json`.

    A crash between those two writes leaves both files present. Accounting remains read-only,
    while proof-gated finalization validates and completes the exact producer transition.
    """
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("recovered")
    point = _point(metadata)
    digest = recovery_point_digest(point)
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
        name = recovery_directory_name(reference, metadata.binding)
        store.publish_tombstone(reference, metadata.binding, metadata, digest)
        # Restore the record `publish_tombstone` unlinked, reproducing the interrupted state.
        record = root / name / "intent.json"
        record.write_bytes(recovery_store_module._canonical_record_bytes(metadata))
        record.chmod(0o600)

        assert sorted(path.name for path in (root / name).iterdir()) == [
            "intent.json",
            "tombstone.json",
        ]
        assert store.cleanup_complete(reference, point) is True

        proof = FinalizeCleanupProof(
            point_digest=digest,
            binding=point.binding,
            operation_id="op-1",
            attempt_id="00000000-0000-0000-0000-000000000005",
            journal_sequence=1,
            journal_digest="sha256:" + "4" * 64,
            phase="mutation-started",
        )
        store.finalize_tombstone(reference, point, proof)

    assert not (root / name).exists()


def _tombstone_residue_fixture(
    root: Path,
    *,
    intent: bool = True,
    preparation: bool = True,
) -> tuple[OpaqueProviderRef, RecoveryPoint, FinalizeCleanupProof, Path]:
    metadata = _metadata("recovered")
    point = _point(metadata)
    authority = OpaqueProviderRef(ref="authority/current")
    materialization = _materialization().model_copy(
        update={
            "ownership": ActivationOwnership(
                system_id=metadata.binding.system_id,
                run_id=metadata.binding.run_id,
            ),
            "plan_identity": metadata.plan_identity,
        }
    )
    prepared = ExternalBootPreparationObservation(
        state="prepared",
        binding=metadata.binding,
        plan_identity=metadata.plan_identity,
        authority=authority,
        operation_identity="prepare-operation",
        materialization=materialization,
        recovery_point=point.model_copy(
            update={"materialization_identity": materialization.identity}
        ),
    )
    metadata = metadata.model_copy(update={"materialization_identity": materialization.identity})
    point = _point(metadata)
    prepared = prepared.model_copy(update={"recovery_point": point})
    materialized = prepared.model_copy(update={"state": "materialized", "recovery_point": None})
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
        store.publish_preparation(materialized)
        store.publish_preparation(prepared)
        directory = root / recovery_directory_name(reference, metadata.binding)
        intent_bytes = (directory / "intent.json").read_bytes()
        preparation_bytes = (directory / "preparation-result.json").read_bytes()
        store.publish_tombstone(
            reference,
            metadata.binding,
            metadata,
            recovery_point_digest(point),
        )
    if intent:
        (directory / "intent.json").write_bytes(intent_bytes)
        (directory / "intent.json").chmod(0o600)
    if preparation:
        (directory / "preparation-result.json").write_bytes(preparation_bytes)
        (directory / "preparation-result.json").chmod(0o600)
    proof = FinalizeCleanupProof(
        point_digest=recovery_point_digest(point),
        binding=point.binding,
        operation_id="cleanup-operation",
        attempt_id="00000000-0000-0000-0000-000000000005",
        journal_sequence=1,
        journal_digest="sha256:" + "4" * 64,
        phase="mutation-started",
    )
    return reference, point, proof, directory


def test_cleanup_accounting_is_read_only_for_interrupted_publication(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    reference, point, _proof, directory = _tombstone_residue_fixture(root)
    before = {path.name: path.read_bytes() for path in directory.iterdir()}

    with RecoveryMetadataStore(root) as store:
        assert store.cleanup_complete(reference, point) is True

    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before


@pytest.mark.parametrize("residual", ["intent.json", "preparation-result.json"])
def test_finalization_retries_each_residual_unlink_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    residual: str,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    reference, point, proof, directory = _tombstone_residue_fixture(root)
    real_unlink = os.unlink
    interrupted = False

    def interrupt_after_unlink(path: str, *, dir_fd: int | None = None) -> None:
        nonlocal interrupted
        real_unlink(path, dir_fd=dir_fd)
        if path == residual and not interrupted:
            interrupted = True
            raise OSError("injected interruption after residual unlink")

    monkeypatch.setattr(os, "unlink", interrupt_after_unlink)
    with (
        RecoveryMetadataStore(root) as store,
        pytest.raises(OSError, match="injected interruption"),
    ):
        store.finalize_tombstone(reference, point, proof)
    assert residual not in {path.name for path in directory.iterdir()}

    with RecoveryMetadataStore(root) as store:
        store.finalize_tombstone(reference, point, proof)
    assert not directory.exists()


@pytest.mark.parametrize(
    "corruption",
    ["unknown", "malformed", "changed", "changed-preparation", "symlink", "non-private"],
)
def test_finalization_refuses_untrusted_tombstone_residue(
    tmp_path: Path,
    corruption: str,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    reference, point, proof, directory = _tombstone_residue_fixture(root)
    intent = directory / "intent.json"
    if corruption == "unknown":
        (directory / "foreign").write_bytes(b"unowned")
    elif corruption == "malformed":
        intent.write_bytes(b'{"schema":')
    elif corruption == "changed":
        changed = _metadata("recovered").model_copy(update={"plan_identity": "sha256:" + "e" * 64})
        intent.write_bytes(recovery_store_module._canonical_record_bytes(changed))
    elif corruption == "changed-preparation":
        intent.unlink()
        preparation = directory / "preparation-result.json"
        payload = json.loads(preparation.read_text())
        payload["prepare"]["recovery_point"]["source_state"]["definition"] = "sha256:" + "e" * 64
        preparation.write_text(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    elif corruption == "symlink":
        intent.unlink()
        intent.symlink_to(directory / "tombstone.json")
    else:
        intent.chmod(0o644)
    before = sorted(path.name for path in directory.iterdir())

    with (
        RecoveryMetadataStore(root) as store,
        pytest.raises((OSError, ValueError, ValidationError)),
    ):
        store.finalize_tombstone(reference, point, proof)

    assert sorted(path.name for path in directory.iterdir()) == before
    assert (directory / "tombstone.json").is_file()


def test_target_projection_digest_still_measures_projection_inputs() -> None:
    projection = _projection()
    canonical = projection.canonical_bytes()

    assert projection.digest == "sha256:" + hashlib.sha256(canonical).hexdigest()
    assert "<domain" not in canonical.decode()
    changed = projection.model_copy(update={"cmdline": projection.cmdline + " quiet"})
    assert changed.digest != projection.digest


@pytest.mark.parametrize("boundary", ["partial-rmdir", "abort-unlink", "after-abort-unlink"])
def test_partial_abort_receipt_survives_final_removal_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    intent = _pre_stop(_metadata().model_copy(update={"prior_power": "inactive"}))
    authority = OpaqueProviderRef(ref="authority/current")
    with RecoveryMetadataStore(root) as store:
        store.publish_pre_stop(intent)
    partial_name = f".{_BINDING.system_id}.{_BINDING.activation_id}.partial"
    abort_name = f".{_BINDING.system_id}.{_BINDING.activation_id}.abort.json"
    real_unlink = os.unlink
    real_rmdir = os.rmdir
    interrupted = False

    def interrupt_unlink(path: str, *, dir_fd: int) -> None:
        nonlocal interrupted
        if path == abort_name and boundary == "abort-unlink" and not interrupted:
            interrupted = True
            raise OSError("injected abort unlink interruption")
        real_unlink(path, dir_fd=dir_fd)
        if path == abort_name and boundary == "after-abort-unlink" and not interrupted:
            interrupted = True
            raise OSError("injected post-abort unlink interruption")

    def interrupt_rmdir(path: str, *, dir_fd: int) -> None:
        nonlocal interrupted
        if path == partial_name and boundary == "partial-rmdir" and not interrupted:
            interrupted = True
            raise OSError("injected partial rmdir interruption")
        real_rmdir(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", interrupt_unlink)
    monkeypatch.setattr(os, "rmdir", interrupt_rmdir)
    with RecoveryMetadataStore(root) as store, pytest.raises(OSError, match="injected"):
        store.remove_abortable_partial(_BINDING, intent.plan_identity, authority)

    monkeypatch.setattr(os, "unlink", real_unlink)
    monkeypatch.setattr(os, "rmdir", real_rmdir)
    with RecoveryMetadataStore(root) as restarted:
        restarted.remove_abortable_partial(_BINDING, intent.plan_identity, authority)
        assert restarted.exact_recovery_absence(_BINDING)


@pytest.mark.parametrize("name", [".intent.complete", "intent.json"])
def test_interrupted_publication_preserves_partial_metadata(tmp_path: Path, name: str) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata()
    intent = _pre_stop(metadata)
    with RecoveryMetadataStore(root) as store:
        store.publish_pre_stop(intent)
        partial = root / f".{_BINDING.system_id}.{_BINDING.activation_id}.partial"
        published = partial / name
        published.write_bytes(metadata.model_dump_json(by_alias=True).encode())
        published.chmod(0o600)
        original = {entry.name: entry.read_bytes() for entry in partial.iterdir()}
        with pytest.raises(ValueError):
            store.inspect_abortable_partial(
                _BINDING,
                intent.plan_identity,
                OpaqueProviderRef(ref="authority/current"),
                materialization_receipt="sha256:" + "3" * 64,
            )
        assert {entry.name: entry.read_bytes() for entry in partial.iterdir()} == original


@pytest.mark.parametrize("removal", ["partial-rmdir", "abort-unlink"])
def test_partial_abort_receipt_rejects_foreign_request_after_last_owned_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, removal: str
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    intent = _pre_stop(_metadata().model_copy(update={"prior_power": "inactive"}))
    authority = OpaqueProviderRef(ref="authority/current")
    with RecoveryMetadataStore(root) as store:
        store.publish_pre_stop(intent)
    partial_name = f".{_BINDING.system_id}.{_BINDING.activation_id}.partial"
    abort_name = f".{_BINDING.system_id}.{_BINDING.activation_id}.abort.json"
    real_rmdir, real_unlink = os.rmdir, os.unlink

    def interrupt_rmdir(path: str, *, dir_fd: int) -> None:
        if removal == "partial-rmdir" and path == partial_name:
            raise OSError("injected partial rmdir interruption")
        real_rmdir(path, dir_fd=dir_fd)

    def interrupt_unlink(path: str, *, dir_fd: int) -> None:
        if removal == "abort-unlink" and path == abort_name:
            raise OSError("injected abort receipt unlink interruption")
        real_unlink(path, dir_fd=dir_fd)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(os, "rmdir", interrupt_rmdir)
        interrupted.setattr(os, "unlink", interrupt_unlink)
        with RecoveryMetadataStore(root) as store, pytest.raises(OSError, match="injected"):
            store.remove_abortable_partial(_BINDING, intent.plan_identity, authority)
    original = (root / abort_name).read_bytes()
    with (
        RecoveryMetadataStore(root) as restarted,
        pytest.raises(ValueError, match="does not match"),
    ):
        restarted.remove_abortable_partial(
            _BINDING, intent.plan_identity, OpaqueProviderRef(ref="authority/foreign")
        )
    assert (root / partial_name).is_dir() == (removal == "partial-rmdir")
    assert (root / abort_name).read_bytes() == original


def _abortable_activation(
    root: Path,
) -> tuple[TargetProjectionV1, ExternalBootMaterialization, OpaqueProviderRef]:
    projection = _projection()
    with TargetProjectionStore(root) as projections:
        kernel = projections.publish(projection)
    activation = root / _BINDING.system_id / _BINDING.run_id / _BINDING.activation_id
    digest_dir = activation / projection.digest.removeprefix("sha256:")
    for name in ("kernel", "modules"):
        (digest_dir / name).write_bytes(b"owned")
        (digest_dir / name).chmod(0o600)
    materialization = _materialization().model_copy(
        update={
            "plan_identity": projection.plan_identity,
            "artifacts": MaterializedArtifacts(
                kernel=kernel,
                modules=recovery_store_module._projection_ref(projection, "modules"),
                initrd=None,
            ),
        }
    )
    request = _preparation_request("materialize")
    receipt = ExternalBootPreparationObservation(
        state="materialized",
        binding=_BINDING,
        plan_identity=projection.plan_identity,
        authority=request.authority,
        operation_identity=request.operation_identity,
        materialization=materialization,
    )
    with RecoveryMetadataStore(root) as store:
        store.publish_preparation(receipt)
        partial = store.inspect_abortable_partial(
            _BINDING, projection.plan_identity, request.authority
        )
        assert not isinstance(partial, str) and partial.materialization is not None
    return projection, materialization, request.authority


def test_authenticated_partial_abort_removes_activation_artifacts_before_absence(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    projection, materialization, authority = _abortable_activation(root)
    with RecoveryMetadataStore(root) as store:
        store.remove_abortable_activation(_BINDING, projection.plan_identity, materialization)
        assert not store.exact_recovery_absence(_BINDING)
        store.remove_abortable_partial(_BINDING, projection.plan_identity, authority)
        assert store.exact_recovery_absence(_BINDING)


@pytest.mark.parametrize("parent_sentinel", [False, True])
def test_teardown_checks_original_receipt_before_removing_only_owned_payloads(
    tmp_path: Path, parent_sentinel: bool
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    projection, materialization, original = _abortable_activation(root)
    digest = _digest_directory(root, projection)
    sentinel = digest.parent / "kernel"
    if parent_sentinel:
        sentinel.write_bytes(b"foreign parent object")
    intent = _pre_stop(_metadata()).model_copy(
        update={
            "plan_identity": projection.plan_identity,
            "materialization_identity": materialization.identity,
        }
    )
    teardown = OpaqueProviderRef(ref="authority/teardown/2/attempt")
    original_receipt = ExternalBootPreparationObservation(
        state="materialized",
        binding=_BINDING,
        plan_identity=projection.plan_identity,
        authority=original,
        operation_identity=_preparation_request("materialize").operation_identity,
        materialization=materialization,
    )
    with RecoveryMetadataStore(root) as store:
        store.publish_pre_stop(intent)
        for bad_receipt in (
            original_receipt.model_copy(update={"authority": teardown}),
            original_receipt.model_copy(update={"operation_identity": "different-operation"}),
        ):
            with pytest.raises(ValueError, match="differs from committed"):
                store.inspect_abortable_partial(
                    _BINDING,
                    projection.plan_identity,
                    teardown,
                    materialization_receipt=bad_receipt.identity,
                )
            assert (digest / "kernel").read_bytes() == b"owned"
        checked = store.inspect_abortable_partial(
            _BINDING,
            projection.plan_identity,
            teardown,
            materialization_receipt=original_receipt.identity,
        )
        assert not isinstance(checked, str) and checked.materialization == materialization
        store.remove_abortable_activation(_BINDING, projection.plan_identity, materialization)
        store.remove_abortable_partial(
            _BINDING,
            projection.plan_identity,
            teardown,
            materialization_receipt=original_receipt.identity,
        )
        assert not digest.exists()
        assert store.exact_recovery_absence(_BINDING) is (not parent_sentinel)
        if parent_sentinel:
            assert sentinel.read_bytes() == b"foreign parent object"


def _digest_directory(root: Path, projection: TargetProjectionV1) -> Path:
    return (
        root
        / _BINDING.system_id
        / _BINDING.run_id
        / _BINDING.activation_id
        / projection.digest.removeprefix("sha256:")
    )


@pytest.mark.parametrize("projection_present", [True, False], ids=["projection", "no-projection"])
def test_partial_abort_removes_interrupted_temporaries_in_the_digest_directory(
    tmp_path: Path, projection_present: bool
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    projection, materialization, authority = _abortable_activation(root)
    digest = _digest_directory(root, projection)
    if not projection_present:
        (digest / "target-projection.json").unlink()
    for name in (".bundle.verify", ".kernel.next.part"):
        (digest / name).write_bytes(b"interrupted")
        (digest / name).chmod(0o600)
    with RecoveryMetadataStore(root) as store:
        store.remove_abortable_activation(_BINDING, projection.plan_identity, materialization)
        store.remove_abortable_partial(_BINDING, projection.plan_identity, authority)
        assert store.exact_recovery_absence(_BINDING)
    assert not digest.exists()


def test_partial_abort_leaves_an_unowned_digest_entry_for_quarantine(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    projection, materialization, _ = _abortable_activation(root)
    digest = _digest_directory(root, projection)
    (digest / ".bundle.verify").write_bytes(b"interrupted")
    (digest / ".bundle.verify").chmod(0o600)
    (digest / "residue").write_bytes(b"unowned")
    with (
        RecoveryMetadataStore(root) as store,
        pytest.raises(OSError, match="not empty") as refused,
    ):
        store.remove_abortable_activation(_BINDING, projection.plan_identity, materialization)
    assert refused.value.errno == errno.ENOTEMPTY
    assert (digest / "residue").read_bytes() == b"unowned"


def test_partial_abort_refuses_an_owned_temporary_that_is_not_private(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    projection, materialization, _ = _abortable_activation(root)
    digest = _digest_directory(root, projection)
    (digest / ".initrd.verify").write_bytes(b"shared")
    (digest / ".initrd.verify").chmod(0o644)
    with (
        RecoveryMetadataStore(root) as store,
        pytest.raises(ValueError, match="not a private regular file"),
    ):
        store.remove_abortable_activation(_BINDING, projection.plan_identity, materialization)
    assert (digest / ".initrd.verify").read_bytes() == b"shared"


def test_partial_abort_does_not_open_a_fifo_under_an_owned_temporary_name(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    projection, materialization, _ = _abortable_activation(root)
    digest = _digest_directory(root, projection)
    os.mkfifo(digest / ".bundle.next", 0o600)
    with (
        RecoveryMetadataStore(root) as store,
        pytest.raises(ValueError, match="not a private regular file"),
    ):
        store.remove_abortable_activation(_BINDING, projection.plan_identity, materialization)


@pytest.mark.parametrize(
    ("sibling", "parent_steps"),
    [
        (
            Path(_BINDING.system_id) / _BINDING.run_id / str(UUID(int=0xA11)),
            [
                ("rmdir", _BINDING.activation_id, True),
                ("fsync",),
                ("rmdir", _BINDING.run_id, False),
            ],
        ),
        (
            Path(_BINDING.system_id) / str(UUID(int=0xB22)),
            [
                ("rmdir", _BINDING.activation_id, True),
                ("fsync",),
                ("rmdir", _BINDING.run_id, True),
                ("fsync",),
                ("rmdir", _BINDING.system_id, False),
            ],
        ),
        (
            Path(_BINDING.system_id) / _BINDING.run_id / _BINDING.activation_id / "residue",
            [("rmdir", _BINDING.activation_id, False)],
        ),
    ],
    ids=["activation-under-shared-run", "run-under-shared-system", "residue-in-activation"],
)
def test_partial_abort_leaves_a_shared_parent_holding_a_sibling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sibling: Path,
    parent_steps: list[tuple[object, ...]],
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    projection, materialization, authority = _abortable_activation(root)
    (root / sibling).mkdir(mode=0o700)
    (root / sibling / "kernel").write_bytes(b"sibling")
    steps: list[tuple[object, ...]] = []
    real_rmdir, real_fsync = os.rmdir, os.fsync

    def tracking_rmdir(path: str, *, dir_fd: int) -> None:
        try:
            real_rmdir(path, dir_fd=dir_fd)
        except OSError:
            steps.append(("rmdir", path, False))
            raise
        steps.append(("rmdir", path, True))

    def tracking_fsync(descriptor: int) -> None:
        real_fsync(descriptor)
        steps.append(("fsync",))

    with RecoveryMetadataStore(root) as store:
        monkeypatch.setattr(os, "rmdir", tracking_rmdir)
        monkeypatch.setattr(os, "fsync", tracking_fsync)
        store.remove_abortable_activation(_BINDING, projection.plan_identity, materialization)
        monkeypatch.undo()
        # A parent is fsynced only after its child's rmdir succeeded, never after the stop.
        first = next(
            i for i, step in enumerate(steps) if step[:2] == ("rmdir", _BINDING.activation_id)
        )
        assert steps[first:] == parent_steps
        store.remove_abortable_partial(_BINDING, projection.plan_identity, authority)
        # Residue the activation does not own stays behind for quarantine (ADR-0710).
        residue_in_activation = _BINDING.activation_id in sibling.parts
        assert store.exact_recovery_absence(_BINDING) is not residue_in_activation
    assert (root / sibling / "kernel").read_bytes() == b"sibling"


def test_partial_abort_propagates_a_parent_rmdir_failure_other_than_not_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    projection, materialization, _ = _abortable_activation(root)
    real_rmdir = os.rmdir

    def refuse_run_rmdir(path: str, *, dir_fd: int) -> None:
        if path == _BINDING.run_id:
            raise PermissionError(errno.EACCES, "injected run rmdir refusal")
        real_rmdir(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "rmdir", refuse_run_rmdir)
    with RecoveryMetadataStore(root) as store, pytest.raises(PermissionError, match="injected"):
        store.remove_abortable_activation(_BINDING, projection.plan_identity, materialization)
    assert (root / _BINDING.system_id / _BINDING.run_id).is_dir()


def _phase_authority(generation: int, attempt: int) -> OpaqueProviderRef:
    # Migration 0135 binds each phase receipt to its own operation attempt within the generation.
    return OpaqueProviderRef(ref=f"authority/{UUID(int=1)}/{generation}/{UUID(int=100 + attempt)}")


def test_prepare_reads_the_materialize_receipt_of_its_authority_generation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    plan = external_boot_plan(UUID(_BINDING.system_id), UUID(_BINDING.run_id))
    materialization = external_boot_materialization(plan)
    metadata = _metadata().model_copy(
        update={
            "plan_identity": plan.identity,
            "materialization_identity": materialization.identity,
        }
    )
    materialized = ExternalBootPreparationObservation(
        state="materialized",
        binding=_BINDING,
        plan_identity=plan.identity,
        authority=_phase_authority(7, 1),
        operation_identity="materialize-operation",
        materialization=materialization,
    )
    prepared = materialized.model_copy(
        update={
            "state": "prepared",
            "authority": _phase_authority(7, 2),
            "operation_identity": "prepare-operation",
            "recovery_point": _point(metadata),
        }
    )

    def prepare_request(authority: OpaqueProviderRef) -> ExternalBootPreparationRequest:
        return ExternalBootPreparationRequest(
            phase="prepare",
            plan=plan,
            binding=_BINDING,
            authority=authority,
            operation_identity="prepare-operation",
        )

    with RecoveryMetadataStore(root) as store:
        store.publish_preparation(materialized)
        assert store.preparation_materialization(prepare_request(_phase_authority(7, 2))) == (
            materialization
        )
        with pytest.raises(ValueError, match="matching durable materialization receipt"):
            store.preparation_materialization(prepare_request(_phase_authority(8, 2)))
        with pytest.raises(ValueError, match="conflicting ownership"):
            store.publish_preparation(
                prepared.model_copy(update={"authority": _phase_authority(8, 2)})
            )
        assert store.publish_preparation(prepared) == prepared


def _direct_root_plan(device: str = "/dev/vda") -> ExternalBootPlan:
    plan = external_boot_plan(UUID(_BINDING.system_id), UUID(_BINDING.run_id))
    return plan.model_copy(
        update={"platform_arguments": (f"root={device}",), "cmdline": f"root={device}"}
    )


def test_projection_carries_the_root_uuid_a_direct_root_plan_must_prove() -> None:
    assert staging_module._whole_disk_root_uuid(_direct_root_plan()) == "x"
    plan = external_boot_plan(UUID(_BINDING.system_id), UUID(_BINDING.run_id))
    assert staging_module._whole_disk_root_uuid(plan) is None


def test_projection_refuses_a_direct_root_other_than_the_local_disk() -> None:
    with pytest.raises(ValueError, match="/dev/vda"):
        staging_module._whole_disk_root_uuid(_direct_root_plan("/dev/vdb"))


@pytest.mark.parametrize(("observed", "accepted"), [("x", True), ("y", False), (None, False)])
def test_prepare_requires_the_inspected_root_to_fill_the_disk_without_an_initrd(
    tmp_path: Path, observed: str | None, accepted: bool
) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    materialization = _materialization()
    metadata = _metadata().model_copy(update={"materialization_identity": materialization.identity})
    host = _RealPreparation(metadata, root)
    io, session = _real_io(root, host)
    session.projection = _projection().model_copy(update={"whole_disk_root_uuid": "x"})
    session.guest_handle.root_uuid = observed

    if accepted:
        assert _real_prepare(io, materialization) == metadata
        return
    with pytest.raises(ValueError, match="supply an initrd"):
        _real_prepare(io, materialization)


class _ObservingRecoveryWriter(_RecordingRecoveryWriter):
    def __init__(self, observed: ComponentState) -> None:
        super().__init__()
        self.observed = observed
        self.observations = 0

    def observe(self, tree: AuthenticatedGuestTree, release: str) -> ComponentState:
        del tree, release
        self.observations += 1
        return self.observed


def _observing_operation(
    tmp_path: Path, metadata: LocalRecoveryMetadataV1, *, active: bool
) -> tuple[
    external_boot_module._RealLocalExternalBootOperation, _RealSession, _ObservingRecoveryWriter
]:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    session = _RealSession(_RealPreparation(metadata, root))
    session.inspection = replace(session.inspection, active=active)
    writer = _ObservingRecoveryWriter(PresentComponentState(manifest="sha256:" + "4" * 64))
    operation = external_boot_module._RealLocalExternalBootOperation(
        root,
        cast(external_boot_module.LocalExternalBootMaterializer, object()),
        cast(RealGuestRecoveryWriter, writer),
        cast(external_boot_module.LocalExternalBootSession, session),
        32 * 1024**3,
    )
    return operation, session, writer


def test_running_domain_observes_the_modules_recorded_at_the_last_inactive_point(
    tmp_path: Path,
) -> None:
    recorded = PresentComponentState(manifest="sha256:" + "3" * 64)
    metadata = _metadata("target-defined").model_copy(update={"inactive_modules": recorded})
    operation, session, writer = _observing_operation(tmp_path, metadata, active=True)
    session.guest_fault = True

    observed = operation.observe_state(metadata)

    assert observed.modules == recorded
    assert observed.active is True
    assert writer.observations == 0


def test_running_domain_without_a_recorded_observation_is_unreadable(tmp_path: Path) -> None:
    operation, session, _writer = _observing_operation(tmp_path, _metadata(), active=True)
    session.guest_fault = True

    assert operation.observe_state(_metadata()).modules is None


def test_inactive_domain_reads_the_module_tree(tmp_path: Path) -> None:
    recorded = PresentComponentState(manifest="sha256:" + "3" * 64)
    metadata = _metadata("target-defined").model_copy(update={"inactive_modules": recorded})
    operation, _session, writer = _observing_operation(tmp_path, metadata, active=False)

    observed = operation.observe_state(metadata)

    assert observed.modules == writer.observed
    assert writer.observations == 1


def test_recorded_inactive_modules_survive_phase_publication(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata("publication-complete")
    reference = _point(metadata).recovery_ref
    observed = PresentComponentState(manifest="sha256:" + "3" * 64)
    with RecoveryMetadataStore(root) as store:
        store.publish_pre_stop(_pre_stop(metadata))
        store.complete_preparation(reference, _pre_stop(metadata), metadata)
        updated = store.record_phase(
            reference, metadata.binding, metadata, "module-restored", inactive_modules=observed
        )
        assert store.reopen(reference, metadata.binding) == updated
    assert updated.inactive_modules == observed


@pytest.mark.parametrize("value", [b"plain", b"", "é".encode()])
@pytest.mark.parametrize("kind", ["directory", "regular", "symlink"])
def test_restore_supported_xattrs_use_exact_binding_text(value: bytes, kind: str) -> None:
    guest = _GuestTreeHandle()
    tree = LibguestfsAuthenticatedGuestTree(
        guest,
        binding=_BINDING,
        release="6.12.0",
        root=f"/lib/modules/.kdive-{_BINDING.activation_id}-staging",
        mutable=True,
    )
    entry = recovery_validation.GuestTreeEntry.model_validate(
        {
            "path": "entry",
            "kind": kind,
            "mode": "0644",
            "uid": 0,
            "gid": 0,
            "size": 0,
            "target": "target" if kind == "symlink" else None,
            "xattrs_supported": True,
            "xattrs": {"user.test": value},
        }
    )
    tree.prepare_restore(iter([entry]))
    if kind == "regular":
        tree.create_regular(entry, io.BytesIO())
    elif kind == "directory":
        tree.create_directory(entry)
    else:
        tree.create_symlink(entry)
    calls = [call for call in guest.calls if call[0] == "xattr"]
    assert len(calls) == 1
    assert calls[0][2:4] == (value.decode(), len(value))


@pytest.mark.parametrize(
    "name,value",
    [
        ("user.test", b"a\0b"),
        ("user.test", b"a\0"),
        ("user.test", b"\xff"),
        ("security.selinux", b"bad"),
        ("security.selinux", b"\xff\0"),
    ],
)
def test_restore_preflights_final_xattr_before_first_mutation(name: str, value: bytes) -> None:
    guest = _GuestTreeHandle()
    tree = LibguestfsAuthenticatedGuestTree(
        guest,
        binding=_BINDING,
        release="6.12.0",
        root=f"/lib/modules/.kdive-{_BINDING.activation_id}-staging",
        mutable=True,
    )
    first = recovery_validation.GuestTreeEntry(
        path="a",
        kind="directory",
        mode="0755",
        uid=0,
        gid=0,
        size=0,
        target=None,
        xattrs_supported=False,
        xattrs={},
    )
    last = first.model_copy(update={"path": "z", "xattrs_supported": True, "xattrs": {name: value}})
    with pytest.raises(ValueError):
        tree.prepare_restore(iter([first, last]))
    assert guest.calls == []


_DEBUGINFO = b"dwarf vmlinux for #3130"
_DEBUGINFO_TARGET = external_boot_module.debuginfo_file_state(
    size=len(_DEBUGINFO),
    sha256="sha256:" + hashlib.sha256(_DEBUGINFO).hexdigest(),
    mode=0o644,
    uid=0,
    gid=0,
)


def _debuginfo_names(metadata: LocalRecoveryMetadataV1) -> tuple[str, str]:
    directory = f"/usr/lib/debug/lib/modules/{metadata.release}"
    return f"{directory}/vmlinux", f"{directory}/.kdive-{_BINDING.activation_id}-vmlinux-staging"


def test_activation_stages_and_publishes_debuginfo_and_recovery_restores_absence(
    tmp_path: Path,
) -> None:
    harness = _FreshRestartHarness.create(
        tmp_path,
        phase="pre-stop-intent",
        source_present=True,
        debuginfo=(AbsentComponentState(), _DEBUGINFO_TARGET),
    )
    live, _staging = _debuginfo_names(harness.metadata)

    harness.activate()
    assert harness.guest.files == {live: _DEBUGINFO}
    actions = [action.split("#")[0] for action in harness.faults.actions]
    assert actions.index("upload-debuginfo") < actions.index(
        "move:6.12.0->.kdive-" + (f"{_BINDING.activation_id}-old")
    )
    assert _recovery_phase(harness.root, harness.metadata) == "target-defined"

    harness.recover()

    assert harness.guest.files == {}
    assert _recovery_phase(harness.root, harness.metadata) == "recovered"


def test_activation_refuses_a_guest_without_room_for_the_artifact_before_uploading(
    tmp_path: Path,
) -> None:
    harness = _FreshRestartHarness.create(
        tmp_path,
        phase="pre-stop-intent",
        source_present=True,
        debuginfo=(AbsentComponentState(), _DEBUGINFO_TARGET),
    )
    harness.guest.free_bytes = VMLINUX_HEADROOM_BYTES

    with pytest.raises(GuestFreeSpaceRefusal) as caught:
        harness.activate()

    assert caught.value.category is ErrorCategory.INSTALL_FAILURE
    assert caught.value.details["vmlinux_bytes"] != 0
    assert "upload-debuginfo" not in [a.split("#")[0] for a in harness.faults.actions]
    assert _recovery_phase(harness.root, harness.metadata) == "pre-stop-intent"


def test_a_failed_debuginfo_upload_stays_in_pre_stop_intent_and_recovery_settles(
    tmp_path: Path,
) -> None:
    harness = _FreshRestartHarness.create(
        tmp_path,
        phase="pre-stop-intent",
        source_present=True,
        debuginfo=(AbsentComponentState(), _DEBUGINFO_TARGET),
    )
    _live, staging = _debuginfo_names(harness.metadata)
    harness.faults.failures["upload-debuginfo#1"] = "os-after"

    with pytest.raises(OSError, match="upload-debuginfo#1 failed after effect"):
        harness.activate()
    assert _recovery_phase(harness.root, harness.metadata) == "pre-stop-intent"
    assert harness.guest.files == {staging: _DEBUGINFO}
    harness.recover()

    assert harness.guest.files == {}
    assert _recovery_phase(harness.root, harness.metadata) == "recovered"


def test_recovery_restores_debuginfo_even_when_the_modules_are_already_terminal(
    tmp_path: Path,
) -> None:
    # The module rows return early when the source tree is already live; the debuginfo restore
    # runs before them, so a matching module tree cannot skip it (#3130).
    harness = _FreshRestartHarness.create(
        tmp_path,
        phase="module-restored",
        source_present=True,
        debuginfo=(AbsentComponentState(), _DEBUGINFO_TARGET),
        prior_power="inactive",
    )
    live, _staging = _debuginfo_names(harness.metadata)
    harness.guest.states[f"/lib/modules/{harness.metadata.release}"] = cast(
        PresentComponentState, harness.metadata.source_state.modules
    )
    harness.guest.directories.update(
        {"/usr/lib/debug/lib/modules", f"/usr/lib/debug/lib/modules/{harness.metadata.release}"}
    )
    harness.guest.files[live] = _DEBUGINFO

    harness.recover()

    assert harness.guest.files == {}


def test_a_record_without_debuginfo_never_touches_the_debug_tree(tmp_path: Path) -> None:
    harness = _FreshRestartHarness.create(tmp_path, phase="pre-stop-intent", source_present=True)

    harness.activate()
    harness.recover()

    assert _recovery_phase(harness.root, harness.metadata) == "recovered"
    assert not [path for path in harness.guest.paths if path.startswith("/usr/lib/debug")]


def test_recovery_metadata_from_before_debuginfo_parses_unchanged(tmp_path: Path) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    metadata = _metadata()
    with RecoveryMetadataStore(root) as store:
        reference = store.publish(metadata)
    stored = root / recovery_directory_name(reference, metadata.binding) / "intent.json"

    assert b"debuginfo" not in stored.read_bytes()
    with RecoveryMetadataStore(root) as store:
        reopened = store.reopen(reference, metadata.binding)
    assert reopened == metadata
    assert reopened.target_state.debuginfo is None


class _DebuginfoPrepareSession(_RealSession):
    def __init__(self, preparation: _RealPreparation, payload: Path) -> None:
        super().__init__(preparation)
        self.payload = payload

    def open_projection_artifact(self, artifact: OpaqueProviderRef, flags: int) -> int:
        assert artifact.ref.endswith("/debuginfo")
        return os.open(self.payload, flags)


@pytest.mark.parametrize("with_member", [True, False])
def test_prepare_records_the_debuginfo_source_and_target(tmp_path: Path, with_member: bool) -> None:
    root = tmp_path / "recovery"
    root.mkdir(mode=0o700)
    payload = tmp_path / "debuginfo"
    payload.write_bytes(_DEBUGINFO)
    materialization = _materialization()
    if with_member:
        materialization = materialization.model_copy(
            update={
                "verified_debuginfo_sha256": "sha256:" + hashlib.sha256(_DEBUGINFO).hexdigest(),
                "artifacts": materialization.artifacts.model_copy(
                    update={
                        "debuginfo": OpaqueProviderRef(
                            ref=materialization.artifacts.kernel.ref.rsplit("/", 1)[0]
                            + "/debuginfo"
                        )
                    }
                ),
            }
        )
    metadata = _metadata().model_copy(update={"materialization_identity": materialization.identity})
    preparation = _RealPreparation(metadata, root)
    session = _DebuginfoPrepareSession(preparation, payload)
    io = RealLocalExternalBootIO(
        root,
        preparation,
        _RecordingRecoveryWriter(preparation),
        lambda _authority: cast(LocalExternalBootOperationLease, object()),
        cast(LocalExternalBootSessionFactory, _RealSessionFactory(session)),
        32 * 1024**3,
    )

    prepared = _real_prepare(io, materialization)

    if with_member:
        assert prepared.source_state.debuginfo == AbsentComponentState()
        assert prepared.target_state.debuginfo == _DEBUGINFO_TARGET
    else:
        assert prepared == metadata
        assert prepared.target_state.debuginfo is None
