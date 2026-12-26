"""Coverage anchor for the split boot run handler module, plus the runs registrar facade."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import cast
from uuid import UUID, uuid4

import pytest
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr

from kdive.artifacts.storage import StoredArtifact
from kdive.domain.capture import CaptureMethod
from kdive.domain.catalog.artifacts import Sensitivity
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import Run
from kdive.domain.lifecycle.run_steps import BootStepResult
from kdive.domain.operations.jobs import Job, JobKind
from kdive.jobs.handlers.external_boot.operations import ExternalBootOperations
from kdive.jobs.handlers.runs import boot as runs_boot
from kdive.jobs.handlers.runs import boot_evidence
from kdive.jobs.handlers.runs import registrar as runs
from kdive.jobs.handlers.runs import registrar as runs_registrar
from kdive.jobs.models import HandlerRegistry, JobHandlerResult
from kdive.profiles.provider_policy import ProfilePolicy
from kdive.profiles.provisioning import ProvisioningProfile
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.core.runtime import SystemHandleResolver
from kdive.providers.local_libvirt import console as local_console
from kdive.providers.ports.console import ConsoleSnapshot, ConsoleSnapshotter
from kdive.providers.ports.handles import SystemHandle
from kdive.providers.ports.lifecycle import Booter, Connector
from kdive.providers.shared import console_evidence
from kdive.providers.shared.runtime_paths import libvirt_system_handle
from kdive.security.artifacts.artifact_search import (
    ArtifactSearchInputError,
    search_text,
)
from kdive.security.authz.context import RequestContext
from kdive.security.secrets.secret_registry import SecretRegistry


def test_boot_handler_facade_and_leaf_console_patch_surface() -> None:
    assert runs.boot_handler is runs_boot.boot_handler
    assert console_evidence.console_log_path is not None
    assert console_evidence.read_console_log is not None


def test_capture_without_console_port_never_reads_local_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[object] = []

    async def read_local(system_id: UUID, secret_registry: SecretRegistry) -> bytes:
        reads.append(system_id)
        return b"unrelated worker-local console"

    monkeypatch.setattr(local_console, "read_redacted_console", read_local)
    result = asyncio.run(
        boot_evidence.capture_run_console(
            cast(AsyncConnection, object()),
            uuid4(),
            uuid4(),
            snapshotter=None,
            mark=0,
        )
    )
    assert result is None
    assert reads == [], "absence of a provider port must not read local storage"


class _FakeRun:
    """Stand-in carrying the fields the boot handler reads (expected crash + run id)."""

    def __init__(self, expected_boot_failure: object) -> None:
        self.expected_boot_failure = expected_boot_failure
        self.id = uuid4()


_CONSOLE = b"line1\nkernel BUG at mm/slub.c:1\nline3\n"


def test_expected_crash_returns_matched_line_when_pattern_is_found() -> None:
    # The matched line (not just a bool) is returned so runs.get can surface *which* line
    # matched — the whole point of #840. The pattern is a substring of one line; the full
    # matched line text comes back.
    run = cast(Run, _FakeRun({"kind": "console_crash", "pattern": "BUG at"}))
    assert boot_evidence.expected_crash_matched_line(run, _CONSOLE) == "kernel BUG at mm/slub.c:1"


def test_expected_crash_none_when_pattern_absent() -> None:
    run = cast(Run, _FakeRun({"kind": "console_crash", "pattern": "no-such-marker"}))
    assert boot_evidence.expected_crash_matched_line(run, _CONSOLE) is None


def test_expected_crash_none_when_no_expected_failure_declared() -> None:
    run = cast(Run, _FakeRun(None))
    assert boot_evidence.expected_crash_matched_line(run, _CONSOLE) is None


def test_expected_crash_none_for_non_console_crash_kind() -> None:
    run = cast(Run, _FakeRun({"kind": "exit_code", "pattern": "BUG at"}))
    assert boot_evidence.expected_crash_matched_line(run, _CONSOLE) is None


def test_expected_crash_matches_resolved_panic_preset() -> None:
    # A persisted preset doc carries its resolved canonical pattern; the matcher treats a preset
    # kind identically to console_crash (ADR-0266).
    console = b"line1\nKernel panic - not syncing: Attempted to kill init!\nline3\n"
    run = cast(Run, _FakeRun({"kind": "panic", "pattern": "Kernel panic"}))
    matched = boot_evidence.expected_crash_matched_line(run, console)
    assert matched == "Kernel panic - not syncing: Attempted to kill init!"


def test_expected_crash_matches_resolved_oops_preset_el8_wording() -> None:
    console = b"prior\nBUG: unable to handle kernel paging request at 0000000000000010\nafter\n"
    run = cast(
        Run,
        _FakeRun(
            {
                "kind": "oops",
                "pattern": (
                    "Oops:|BUG: unable to handle page fault for address"
                    "|BUG: kernel NULL pointer dereference|BUG: unable to handle kernel"
                    "|kernel BUG at"
                ),
            }
        ),
    )
    matched = boot_evidence.expected_crash_matched_line(run, console)
    assert matched == "BUG: unable to handle kernel paging request at 0000000000000010"


def test_expected_crash_none_when_pattern_is_not_a_string() -> None:
    run = cast(Run, _FakeRun({"kind": "console_crash", "pattern": 123}))
    assert boot_evidence.expected_crash_matched_line(run, _CONSOLE) is None


def test_expected_crash_none_on_invalid_search_pattern() -> None:
    # A trailing '|' yields an empty term, so parse_literal_terms raises
    # ArtifactSearchInputError inside search_text. The handler must catch it and
    # fail closed (no matched line) rather than let it propagate out.
    run = cast(Run, _FakeRun({"kind": "console_crash", "pattern": "BUG at|"}))
    # Guard: the pattern truly drives search_text into the raising path.
    with pytest.raises(ArtifactSearchInputError):
        search_text(_CONSOLE, pattern="BUG at|", max_matches=1)
    assert boot_evidence.expected_crash_matched_line(run, _CONSOLE) is None


def test_expected_crash_fails_closed_when_search_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Even if search_text raises for some other reason, the except branch must
    # swallow it and return None — a mutant deleting the try/except is killed here.
    def _boom(*_args: object, **_kwargs: object) -> object:
        raise ArtifactSearchInputError("forced")

    monkeypatch.setattr(boot_evidence, "search_text", _boom)
    run = cast(Run, _FakeRun({"kind": "console_crash", "pattern": "BUG at"}))
    assert boot_evidence.expected_crash_matched_line(run, _CONSOLE) is None


def test_expected_crash_matched_line_is_redacted_at_source() -> None:
    # Redaction is by sourcing: the searched bytes are the already-redacted console, so a
    # secret the Redactor replaced upstream is the placeholder by the time the line is returned.
    redacted_console = b"line1\nkernel BUG at token=[REDACTED]\nline3\n"
    run = cast(Run, _FakeRun({"kind": "console_crash", "pattern": "BUG at"}))
    matched = boot_evidence.expected_crash_matched_line(run, redacted_console)
    assert matched == "kernel BUG at token=[REDACTED]"


def _ports() -> runs.RunHandlerPorts:
    return runs.RunHandlerPorts(
        resolver=cast(ProviderResolver, object()),
        incarnation_credential=SecretStr("worker-test-incarnation-credential"),
        secret_registry=SecretRegistry(),
    )


def test_register_handlers_binds_each_run_kind_to_its_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The facade must bind exactly install/boot, each to its own leaf handler — a
    # mis-wired lambda (wrong kind, wrong handler) would let the worker dispatch a job to the
    # wrong run phase.
    calls: dict[str, tuple[object, object, dict[str, object]]] = {}

    async def _fake(label: str, conn: object, job: object, **kwargs: object) -> str:
        calls[label] = (conn, job, kwargs)
        return label

    monkeypatch.setattr(
        runs_registrar,
        "install_handler",
        lambda conn, job, **kw: _fake("install", conn, job, **kw),
    )
    monkeypatch.setattr(
        runs_registrar,
        "boot_handler",
        lambda conn, job, **kw: _fake("boot", conn, job, **kw),
    )

    registry = HandlerRegistry()
    ports = _ports()
    runs.register_handlers(registry, ports=ports, external_boot=ExternalBootOperations())

    claimed = {JobKind.INSTALL, JobKind.BOOT}
    for kind in claimed:
        assert registry.get(kind) is not None
    # Every other JobKind must remain unclaimed by this facade — a mutant that
    # additionally registered some unrelated kind is caught here.
    for kind in JobKind:
        if kind not in claimed:
            assert registry.get(kind) is None, f"facade should not claim {kind}"

    conn = cast(AsyncConnection, object())
    # The BOOT binding now dispatches through ``route_marked``, which reads ``job.payload`` to
    # decide whether the job is authority-marked. An unmarked payload is what routes to
    # ``boot_handler``, so the stand-in carries an empty one; the identity assertions below still
    # hold because the router threads the same object through.
    job = cast(Job, SimpleNamespace(payload={}))

    def _dispatch(kind: JobKind) -> JobHandlerResult:
        handler = registry.get(kind)
        assert handler is not None
        return asyncio.run(handler(conn, job))

    assert _dispatch(JobKind.INSTALL) == "install"
    assert _dispatch(JobKind.BOOT) == "boot"

    # Each lambda threads the shared conn/job plus the ports the leaf handler needs.
    assert calls["install"][0] is conn and calls["install"][1] is job
    assert calls["install"][2] == {
        "resolver": ports.resolver,
        "incarnation_credential": ports.incarnation_credential,
        "secret_registry": ports.secret_registry,
    }
    assert calls["boot"][0] is conn and calls["boot"][1] is job
    assert calls["boot"][2] == {
        "resolver": ports.resolver,
    }


# --- crashed_halted_live recording (ADR-0233, #747) ----------------------------------------

_PANIC_CONSOLE = b"[ 1.45] Kernel panic - not syncing: VFS: Unable to mount root fs\n"

_PROFILE_DICT: dict[str, object] = {
    "schema_version": 1,
    "arch": "x86_64",
    "vcpu": 4,
    "memory_mb": 4096,
    "disk_gb": 20,
    "boot_method": "direct-kernel",
    "kernel_source_ref": "git+https://git.kernel.org/pub/scm/linux.git#v6.9",
    "provider": {
        "local-libvirt": {
            "domain_xml_params": {"machine": "pc-q35-9.0"},
            "rootfs": {"kind": "local", "path": "/var/lib/kdive/rootfs/fedora-40.qcow2"},
        }
    },
}


class _Pol:
    """Fake ProfilePolicy carrying just the predicates the recording path reads."""

    def __init__(
        self, *, gdbstub: bool, host_dump: bool, kdump: bool = False, fadump: bool = False
    ) -> None:
        self._gdbstub, self._host_dump, self._kdump = gdbstub, host_dump, kdump
        self._fadump = fadump

    def gdbstub_provisioned(self, _profile: object) -> bool:
        return self._gdbstub

    def host_dump_provisioned(self, _profile: object) -> bool:
        return self._host_dump

    def capture_method(self, _profile: object) -> CaptureMethod:
        if self._fadump:
            return CaptureMethod.FADUMP
        return CaptureMethod.KDUMP if self._kdump else CaptureMethod.CONSOLE


class _Connector:
    """Fake Connector: open_transport raises when the stub is unreachable, and records calls."""

    def __init__(
        self,
        *,
        raises: bool,
        category: ErrorCategory = ErrorCategory.DEBUG_ATTACH_FAILURE,
    ) -> None:
        self._raises = raises
        self._category = category
        self.opened: list[object] = []

    def open_transport(self, _system: object, _kind: object) -> object:
        self.opened.append(_kind)
        if self._raises:
            raise CategorizedError("no stub", category=self._category)
        return object()

    def close_transport(self, _handle: object) -> None: ...


def _pol(*, gdbstub: bool, host_dump: bool) -> ProfilePolicy:
    return cast(ProfilePolicy, _Pol(gdbstub=gdbstub, host_dump=host_dump))


def test_available_capture_without_preserve() -> None:
    out = boot_evidence.available_capture(
        _pol(gdbstub=True, host_dump=False), cast(ProvisioningProfile, object())
    )
    assert out == ["gdbstub", "console"]


def test_available_capture_with_preserve() -> None:
    out = boot_evidence.available_capture(
        _pol(gdbstub=True, host_dump=True), cast(ProvisioningProfile, object())
    )
    assert out == ["gdbstub", "console", "host_dump"]


def test_inert_capture_empty_for_console_only_profile() -> None:
    out = boot_evidence.inert_capture(
        _pol(gdbstub=False, host_dump=False), cast(ProvisioningProfile, object())
    )
    assert out == []


def test_inert_capture_orders_gdbstub_host_dump_kdump() -> None:
    pol = cast(ProfilePolicy, _Pol(gdbstub=True, host_dump=True, kdump=True))
    out = boot_evidence.inert_capture(pol, cast(ProvisioningProfile, object()))
    assert out == ["gdbstub", "host_dump", "kdump"]


def test_inert_capture_kdump_only_when_crashkernel_set() -> None:
    pol = cast(ProfilePolicy, _Pol(gdbstub=False, host_dump=False, kdump=True))
    out = boot_evidence.inert_capture(pol, cast(ProvisioningProfile, object()))
    assert out == ["kdump"]


def test_inert_capture_reports_fadump_for_a_fadump_system() -> None:
    # A fadump System resolves to FADUMP; inert_capture reports the resolved method (ADR-0349).
    pol = cast(ProfilePolicy, _Pol(gdbstub=False, host_dump=False, fadump=True))
    out = boot_evidence.inert_capture(pol, cast(ProvisioningProfile, object()))
    assert out == ["fadump"]


def test_gdbstub_reachable_true_when_open_succeeds() -> None:
    conn = cast(Connector, _Connector(raises=False))
    assert boot_evidence.gdbstub_reachable(conn, SystemHandle("opaque-target")) is True


def test_gdbstub_reachable_false_when_open_raises() -> None:
    conn = cast(Connector, _Connector(raises=True))
    assert boot_evidence.gdbstub_reachable(conn, SystemHandle("opaque-target")) is False


def test_gdbstub_reachable_preserves_transport_failure_category() -> None:
    conn = cast(Connector, _Connector(raises=True, category=ErrorCategory.TRANSPORT_FAILURE))
    with pytest.raises(CategorizedError) as exc:
        boot_evidence.gdbstub_reachable(conn, SystemHandle("opaque-target"))
    assert exc.value.category is ErrorCategory.TRANSPORT_FAILURE


@dataclass
class _FakeSystem:
    provisioning_profile: dict[str, object]
    id: UUID = field(default_factory=uuid4)
    domain_name: str | None = "boot-provider-target"


def _record(
    monkeypatch: pytest.MonkeyPatch,
    *,
    gdbstub: bool,
    host_dump: bool,
    console: bytes | None,
    reachable: bool,
    failure_category: ErrorCategory = ErrorCategory.DEBUG_ATTACH_FAILURE,
    system_handle: SystemHandleResolver = libvirt_system_handle,
) -> tuple[BootStepResult | None, list[object]]:
    audits: list[object] = []

    async def _fake_get(_conn: object, _system_id: object) -> _FakeSystem:
        return _FakeSystem(_PROFILE_DICT)

    async def _fake_capture(*_a: object, **_k: object) -> object:
        if console is None:
            return None
        return ConsoleSnapshot(uuid4(), "tenant/console", console)

    async def _fake_audit(_conn: object, _ctx: object, run: object) -> None:
        audits.append(run)

    monkeypatch.setattr(boot_evidence.SYSTEMS, "get", _fake_get)
    monkeypatch.setattr(boot_evidence, "capture_run_console", _fake_capture)
    monkeypatch.setattr(boot_evidence, "record_boot_audit", _fake_audit)

    async def _run() -> BootStepResult | None:
        return await boot_evidence.record_crash_halted_live(
            cast(AsyncConnection, object()),
            cast(RequestContext, object()),
            cast(Run, _FakeRun(None)),
            system_id=uuid4(),
            connector=cast(Connector, _Connector(raises=not reachable, category=failure_category)),
            profile_policy=cast(ProfilePolicy, _Pol(gdbstub=gdbstub, host_dump=host_dump)),
            snapshotter=None,
            mark=0,
            system_handle=system_handle,
        )

    return asyncio.run(_run()), audits


def test_records_crashed_halted_live_on_panic_with_reachable_stub(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, audits = _record(
        monkeypatch, gdbstub=True, host_dump=False, console=_PANIC_CONSOLE, reachable=True
    )
    assert result is not None
    assert result["boot_outcome"] == "crashed_halted_live"
    assert result["available_capture"] == ["gdbstub", "console"]
    assert len(audits) == 1  # the gate reversal is audited like the other outcomes


def test_available_capture_includes_host_dump_when_preserve_provisioned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, _ = _record(
        monkeypatch, gdbstub=True, host_dump=True, console=_PANIC_CONSOLE, reachable=True
    )
    assert result is not None
    assert result["available_capture"] == ["gdbstub", "console", "host_dump"]


def test_no_record_when_stub_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    result, audits = _record(
        monkeypatch, gdbstub=True, host_dump=False, console=_PANIC_CONSOLE, reachable=False
    )
    assert result is None and audits == []


def test_transport_failure_propagates_from_crashed_halted_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(CategorizedError) as exc:
        _record(
            monkeypatch,
            gdbstub=True,
            host_dump=False,
            console=_PANIC_CONSOLE,
            reachable=False,
            failure_category=ErrorCategory.TRANSPORT_FAILURE,
        )
    assert exc.value.category is ErrorCategory.TRANSPORT_FAILURE


def test_no_record_when_console_has_no_panic(monkeypatch: pytest.MonkeyPatch) -> None:
    # Panic signature, not the probe, is the crash signal: a reachable stub is not enough.
    result, audits = _record(
        monkeypatch, gdbstub=True, host_dump=False, console=b"[ 2.0] systemd up\n", reachable=True
    )
    assert result is None and audits == []


def test_no_record_when_gdbstub_not_provisioned(monkeypatch: pytest.MonkeyPatch) -> None:
    result, audits = _record(
        monkeypatch, gdbstub=False, host_dump=False, console=_PANIC_CONSOLE, reachable=True
    )
    assert result is None and audits == []


def _record_expected(
    monkeypatch: pytest.MonkeyPatch,
    *,
    gdbstub: bool,
    host_dump: bool,
    kdump: bool,
    system_present: bool,
    console: bytes = _PANIC_CONSOLE,
    connector: _Connector | None = None,
    system_handle: SystemHandleResolver = libvirt_system_handle,
) -> tuple[BootStepResult | None, list[object]]:
    audits: list[object] = []

    async def _fake_get(_conn: object, _system_id: object) -> _FakeSystem | None:
        return _FakeSystem(_PROFILE_DICT) if system_present else None

    async def _fake_audit(_conn: object, _ctx: object, run: object) -> None:
        audits.append(run)

    monkeypatch.setattr(boot_evidence.SYSTEMS, "get", _fake_get)
    monkeypatch.setattr(boot_evidence, "record_boot_audit", _fake_audit)

    artifact = ConsoleSnapshot(uuid4(), "tenant/console", console)

    async def _run() -> BootStepResult | None:
        return await boot_evidence.record_expected_crash(
            cast(AsyncConnection, object()),
            cast(RequestContext, object()),
            cast(Run, _FakeRun({"kind": "console_crash", "pattern": "panic"})),
            system_id=uuid4(),
            profile_policy=cast(
                ProfilePolicy, _Pol(gdbstub=gdbstub, host_dump=host_dump, kdump=kdump)
            ),
            artifact=artifact,
            matched_line="Kernel panic - not syncing: matched line",
            connector=None if connector is None else cast(Connector, connector),
            system_handle=system_handle,
        )

    return asyncio.run(_run()), audits


def test_record_expected_crash_discloses_console_and_inert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No connector supplied: the ADR-0383 post-ready call site never probes, so a provisioned
    # stub stays inert exactly as it did before ADR-0628.
    result, audits = _record_expected(
        monkeypatch, gdbstub=True, host_dump=True, kdump=False, system_present=True
    )
    assert result is not None
    assert result["boot_outcome"] == "expected_crash_observed"
    assert result["expectation_matched"] is True
    assert result["available_capture"] == ["console"]
    assert result["inert_capture"] == ["gdbstub", "host_dump"]
    assert result["matched_line"] == "Kernel panic - not syncing: matched line"
    assert len(audits) == 1


def test_record_expected_crash_admits_a_reachable_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    # ADR-0628: a readiness-failure crash on a provisioned, answering stub is live-debuggable.
    conn_fake = _Connector(raises=False)
    result, _ = _record_expected(
        monkeypatch,
        gdbstub=True,
        host_dump=True,
        kdump=False,
        system_present=True,
        connector=conn_fake,
    )
    assert result is not None
    assert result["boot_outcome"] == "expected_crash_observed"
    # Ordered like the crashed_halted_live path's available_capture() helper.
    assert result["available_capture"] == ["gdbstub", "console"]
    assert result["inert_capture"] == ["host_dump"]
    assert conn_fake.opened == ["gdbstub"]


def test_record_expected_crash_keeps_an_unreachable_stub_inert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn_fake = _Connector(raises=True)
    result, _ = _record_expected(
        monkeypatch,
        gdbstub=True,
        host_dump=True,
        kdump=False,
        system_present=True,
        connector=conn_fake,
    )
    assert result is not None
    assert result["available_capture"] == ["console"]
    assert result["inert_capture"] == ["gdbstub", "host_dump"]
    assert conn_fake.opened == ["gdbstub"]


def test_record_expected_crash_survives_a_non_attach_probe_fault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # gdbstub_reachable re-raises anything that is not DEBUG_ATTACH_FAILURE. On the
    # crashed_halted_live path that is harmless — the caller is already unwinding a failed boot,
    # and test_transport_failure_propagates_from_crashed_halted_probe pins it. Here the caller is
    # about to return a successful BootStepResult, so a socket fault against a panicked guest
    # whose QEMU has gone would destroy the reproduction verdict. The probe fails closed instead.
    conn_fake = _Connector(raises=True, category=ErrorCategory.TRANSPORT_FAILURE)
    result, audits = _record_expected(
        monkeypatch,
        gdbstub=True,
        host_dump=True,
        kdump=False,
        system_present=True,
        connector=conn_fake,
    )
    assert result is not None
    assert result["boot_outcome"] == "expected_crash_observed"
    assert result["available_capture"] == ["console"]
    assert result["inert_capture"] == ["gdbstub", "host_dump"]
    assert conn_fake.opened == ["gdbstub"]
    assert len(audits) == 1


def test_record_expected_crash_does_not_probe_an_unprovisioned_stub(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn_fake = _Connector(raises=False)
    result, _ = _record_expected(
        monkeypatch,
        gdbstub=False,
        host_dump=True,
        kdump=False,
        system_present=True,
        connector=conn_fake,
    )
    assert result is not None
    assert result["available_capture"] == ["console"]
    assert result["inert_capture"] == ["host_dump"]
    assert conn_fake.opened == []


def test_record_expected_crash_does_not_probe_without_a_panic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ADR-0233 decision 3: an RSP connect stops the vCPU, and a declared expectation is a
    # caller-supplied literal rather than a panic signature, so the panic gates the probe.
    conn_fake = _Connector(raises=False)
    result, _ = _record_expected(
        monkeypatch,
        gdbstub=True,
        host_dump=True,
        kdump=False,
        system_present=True,
        console=b"[ 2.0] dhash_entries=1 applied\n",
        connector=conn_fake,
    )
    assert result is not None
    assert result["available_capture"] == ["console"]
    assert result["inert_capture"] == ["gdbstub", "host_dump"]
    assert conn_fake.opened == []


def test_record_expected_crash_degrades_when_system_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn_fake = _Connector(raises=False)
    result, _ = _record_expected(
        monkeypatch,
        gdbstub=True,
        host_dump=True,
        kdump=True,
        system_present=False,
        connector=conn_fake,
    )
    assert result is not None
    assert result["available_capture"] == ["console"]
    assert result["inert_capture"] == []
    assert conn_fake.opened == []


def test_record_expected_crash_degrades_when_profile_unparseable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise(_profile: object) -> object:
        raise CategorizedError("bad profile", category=ErrorCategory.CONFIGURATION_ERROR)

    monkeypatch.setattr(boot_evidence.ProvisioningProfile, "parse", staticmethod(_raise))
    # System present + capture flags provisioned, but the profile fails to parse: the outcome is
    # still recorded (best-effort disclosure), inert set empty (ADR-0239).
    conn_fake = _Connector(raises=False)
    result, audits = _record_expected(
        monkeypatch,
        gdbstub=True,
        host_dump=True,
        kdump=True,
        system_present=True,
        connector=conn_fake,
    )
    assert result is not None
    assert result["boot_outcome"] == "expected_crash_observed"
    assert result["available_capture"] == ["console"]
    assert result["inert_capture"] == []
    assert conn_fake.opened == []
    assert len(audits) == 1


def test_local_console_artifact_is_per_run_immutable(migrated_url: str) -> None:
    # ADR-0235: two Runs against one System write distinct, immutable console rows; a same-Run
    # re-boot refreshes that Run's own row rather than inserting a duplicate, so an earlier Run's
    # evidence id never resolves to a later boot's bytes.
    system_id = uuid4()
    run_a, run_b = uuid4(), uuid4()

    def _stored(run_id: object, etag: str) -> StoredArtifact:
        key = f"local/systems/{system_id}/console-{run_id}"
        return StoredArtifact(key, etag, Sensitivity.REDACTED, "console", version_id="test-version")

    async def _seed(conn: AsyncConnection) -> None:
        # run_id is an FK (ADR-0279); both Runs must exist for their console rows to insert.
        resource_id, allocation_id, investigation_id = uuid4(), uuid4(), uuid4()
        await conn.execute(
            "INSERT INTO resources (id, kind, pool, cost_class, status, host_uri) VALUES "
            "(%s, 'local-libvirt', 'default', 'standard', 'available', 'qemu:///system')",
            (resource_id,),
        )
        await conn.execute(
            "INSERT INTO allocations (id, resource_id, state, principal, project) "
            "VALUES (%s, %s, 'granted', 'p', 'proj')",
            (allocation_id, resource_id),
        )
        await conn.execute(
            "INSERT INTO systems (id, allocation_id, state, provisioning_profile, principal, "
            "project) VALUES (%s, %s, 'ready', '{}'::jsonb, 'p', 'proj')",
            (system_id, allocation_id),
        )
        await conn.execute(
            "INSERT INTO investigations (id, principal, project, title, state) "
            "VALUES (%s, 'p', 'proj', 't', 'open')",
            (investigation_id,),
        )
        for run_id in (run_a, run_b):
            await conn.execute(
                "INSERT INTO runs (id, investigation_id, system_id, target_kind, state, "
                "build_profile, principal, project) "
                "VALUES (%s, %s, %s, 'local-libvirt', 'created', '{}'::jsonb, 'p', 'proj')",
                (run_id, investigation_id, system_id),
            )

    async def _run() -> tuple[ConsoleSnapshot, ...]:
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            async with pool.connection() as conn:
                await _seed(conn)
                a1 = await local_console._upsert_console_artifact_row(
                    conn, system_id, run_a, _stored(run_a, "etag-a"), b"crash-A"
                )
                b1 = await local_console._upsert_console_artifact_row(
                    conn, system_id, run_b, _stored(run_b, "etag-b"), b"boot-B"
                )
                a2 = await local_console._upsert_console_artifact_row(
                    conn, system_id, run_a, _stored(run_a, "etag-a2"), b"crash-A"
                )
        return a1, b1, a2

    a1, b1, a2 = asyncio.run(_run())
    assert a1.id != b1.id  # distinct Runs -> distinct rows (no cross-Run overwrite)
    assert a2.id == a1.id  # same Run re-boot -> refreshes its own row, no duplicate
    assert a1.object_key.endswith(f"console-{run_a}")
    assert b1.object_key.endswith(f"console-{run_b}")


def test_mark_boot_window_local_is_zero_regardless_of_log_size(tmp_path, monkeypatch) -> None:
    # The explicit local snapshotter takes no slice: per-start truncation makes the file
    # one boot window (ADR-0258), even when a previous boot left bytes on disk.
    system_id = uuid4()
    log = tmp_path / f"{system_id}.log"
    log.write_bytes(b"prior boot bytes\n")
    monkeypatch.setattr(console_evidence, "console_log_path", lambda sid: log)

    snapshotter = local_console.LocalLibvirtConsoleSnapshotter(secret_registry=SecretRegistry())
    assert asyncio.run(boot_evidence.mark_boot_window(system_id, snapshotter)) == 0


def test_mark_boot_window_remote_uses_snapshotter() -> None:
    class _Snap:
        async def mark_boot_window(self, system_id):
            return 7

        async def snapshot(self, conn, system_id, run_id, start_index=0):
            return None

    assert asyncio.run(boot_evidence.mark_boot_window(uuid4(), _Snap())) == 7


def test_mark_boot_window_degrades_to_zero_on_failure() -> None:
    class _Boom:
        async def mark_boot_window(self, system_id):
            raise RuntimeError("s3 down")

        async def snapshot(self, conn, system_id, run_id, start_index=0):
            return None

    # Best-effort: a mark-read failure must not propagate; it degrades to cumulative (0).
    assert asyncio.run(boot_evidence.mark_boot_window(uuid4(), _Boom())) == 0


def test_local_capture_excludes_prior_boot_panic_via_truncation(tmp_path, monkeypatch) -> None:
    system_id = uuid4()
    log = tmp_path / f"{system_id}.log"
    monkeypatch.setattr(console_evidence, "console_log_path", lambda sid: log)

    # Run B power-cycles the domain; the worker's per-start truncate resets the serial <log>
    # (ADR-0258), so by capture time the per-System log holds ONLY this boot's bytes — Run A's
    # prior panic is gone from disk, not merely sliced off by an offset.
    log.write_bytes(b"[run B] booted clean READY\n")

    snapshotter = local_console.LocalLibvirtConsoleSnapshotter(secret_registry=SecretRegistry())
    mark_b = asyncio.run(boot_evidence.mark_boot_window(system_id, snapshotter))
    assert mark_b == 0  # local takes no slice

    redacted_b = asyncio.run(console_evidence.read_redacted_console(system_id, SecretRegistry()))

    assert redacted_b == b"[run B] booted clean READY\n"
    assert not boot_evidence.generic_panic_matches(redacted_b)


# --- accel threading for TCG deadline scaling (ADR-0341, #1143) ------------------------------


@dataclass
class _FakeSystemAccel:
    accel: str | None


class _SpyBooter:
    """Booter that records the accel it was called with (the fact under test)."""

    def __init__(self) -> None:
        self.accel_seen: object = "UNSET"

    def boot(self, system_id: UUID, *, accel: str | None = None) -> None:
        del system_id
        self.accel_seen = accel


class _AccelRun:
    """Minimal Run carrying just what _run_boot_and_capture_outcome reads on the ready path."""

    def __init__(self, system_id: UUID) -> None:
        self._system_id = system_id
        self.id = uuid4()
        self.expected_boot_failure: object = None

    def require_system_id(self) -> UUID:
        return self._system_id


def test_resolve_system_accel_returns_persisted(monkeypatch: pytest.MonkeyPatch) -> None:
    get_calls: list[tuple[object, object]] = []

    async def _get(conn: object, sid: object) -> _FakeSystemAccel:
        get_calls.append((conn, sid))
        return _FakeSystemAccel("tcg")

    monkeypatch.setattr(runs_boot.SYSTEMS, "get", _get)
    conn = cast(AsyncConnection, object())
    system_id = uuid4()
    got = asyncio.run(runs_boot._resolve_system_accel(conn, system_id))
    assert got == "tcg"
    # The System is read with the handler's own (conn, system_id), not None/some other id.
    assert get_calls == [(conn, system_id)]


def test_resolve_system_accel_none_when_system_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    # A vanished System must not crash the boot; it degrades to None → the safe (scaled) window.
    async def _get(_conn: object, _sid: object) -> None:
        return None

    monkeypatch.setattr(runs_boot.SYSTEMS, "get", _get)
    got = asyncio.run(runs_boot._resolve_system_accel(cast(AsyncConnection, object()), uuid4()))
    assert got is None


def test_boot_and_capture_forwards_accel_to_booter(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = _SpyBooter()

    async def _cap(*_a: object, **_k: object) -> None:
        return None

    async def _audit(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(boot_evidence, "capture_run_console", _cap)
    monkeypatch.setattr(boot_evidence, "record_boot_audit", _audit)

    result = asyncio.run(
        runs_boot._run_boot_and_capture_outcome(
            cast(AsyncConnection, object()),
            cast(RequestContext, object()),
            cast(Run, _AccelRun(uuid4())),
            cast(Booter, spy),
            cast(Connector, object()),
            cast(ProfilePolicy, object()),
            None,
            0,
            accel="tcg",
            system_handle=libvirt_system_handle,
        )
    )
    assert spy.accel_seen == "tcg"
    assert result["boot_outcome"] == "ready"


class _SpyBooterFull:
    """Booter recording both the system_id and accel it was driven with."""

    def __init__(self) -> None:
        self.system_id_seen: object = "UNSET"
        self.accel_seen: object = "UNSET"

    def boot(self, system_id: UUID, *, accel: str | None = None) -> None:
        self.system_id_seen = system_id
        self.accel_seen = accel


def test_ready_path_threads_collaborator_args_and_builds_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The ready path drives booter.boot(system_id) and threads (conn, system_id, run.id, deps)
    # verbatim into capture_run_console / evaluate_expected_failure_after_ready / record_boot_audit,
    # then returns {system_id, boot_outcome, evidence_artifact_id} — pin every one so an arg swapped
    # to None or a mistyped result key is caught.
    system_id = uuid4()
    run = _AccelRun(system_id)
    conn = cast(AsyncConnection, object())
    job_ctx = cast(RequestContext, object())
    profile_policy = cast(ProfilePolicy, object())
    artifact = ConsoleSnapshot(uuid4(), "tenant/console", b"[ 1.0] kdive-ready\n")
    booter = _SpyBooterFull()
    # A non-None sentinel snapshotter so a snapshotter=None arg swap is observable.
    snapshotter = cast(ConsoleSnapshotter, object())

    cap_calls: list[tuple[object, ...]] = []
    eval_calls: list[tuple[object, ...]] = []
    audit_calls: list[tuple[object, ...]] = []

    async def _cap(
        c: object,
        sid: object,
        rid: object,
        *,
        snapshotter: object,
        mark: object,
    ) -> object:
        cap_calls.append((c, sid, rid, snapshotter, mark))
        return artifact

    async def _eval(
        c: object,
        ctx: object,
        r: object,
        *,
        system_id: object,
        profile_policy: object,
        artifact: object,
        system_handle: object,
    ) -> object:
        assert system_handle is libvirt_system_handle
        eval_calls.append((c, ctx, r, system_id, profile_policy, artifact))
        return None

    async def _audit(c: object, ctx: object, r: object) -> None:
        audit_calls.append((c, ctx, r))

    monkeypatch.setattr(boot_evidence, "capture_run_console", _cap)
    monkeypatch.setattr(boot_evidence, "evaluate_expected_failure_after_ready", _eval)
    monkeypatch.setattr(boot_evidence, "record_boot_audit", _audit)

    result = asyncio.run(
        runs_boot._run_boot_and_capture_outcome(
            conn,
            job_ctx,
            cast(Run, run),
            cast(Booter, booter),
            cast(Connector, object()),
            profile_policy,
            snapshotter,
            0,
            accel="kvm",
            system_handle=libvirt_system_handle,
        )
    )

    assert booter.system_id_seen == system_id
    assert cap_calls == [(conn, system_id, run.id, snapshotter, 0)]
    assert eval_calls == [(conn, job_ctx, run, system_id, profile_policy, artifact)]
    assert audit_calls == [(conn, job_ctx, run)]
    assert result == {
        "system_id": str(system_id),
        "boot_outcome": "ready",
        "evidence_artifact_id": str(artifact.id),
    }


# --- expected_boot_failure evaluated on the ready path (ADR-0383, #1267) ---------------------


class _ExpectedFailureRun:
    """Run stand-in for the ready path carrying a declared expected_boot_failure."""

    def __init__(self, system_id: UUID, expected: object) -> None:
        self._system_id = system_id
        self.id = uuid4()
        self.expected_boot_failure = expected

    def require_system_id(self) -> UUID:
        return self._system_id


class _ReadyBooter:
    """Booter that returns cleanly — the readiness marker fired."""

    def boot(self, system_id: UUID, *, accel: str | None = None) -> None:
        del system_id, accel


def _run_ready_path(
    monkeypatch: pytest.MonkeyPatch,
    *,
    expected: object,
    console: bytes,
    connector: _Connector | None = None,
    system_present: bool = False,
    system_handle: SystemHandleResolver = libvirt_system_handle,
) -> tuple[BootStepResult, list[object]]:
    audits: list[object] = []

    async def _cap(*_a: object, **_k: object) -> object:
        return ConsoleSnapshot(uuid4(), "tenant/console", console)

    async def _audit(_conn: object, _ctx: object, run: object) -> None:
        audits.append(run)

    async def _system(_conn: object, _sid: object) -> _FakeSystem | None:
        return _FakeSystem(_PROFILE_DICT) if system_present else None

    monkeypatch.setattr(boot_evidence, "capture_run_console", _cap)
    monkeypatch.setattr(boot_evidence, "record_boot_audit", _audit)
    monkeypatch.setattr(boot_evidence.SYSTEMS, "get", _system)

    policy: object = (
        _Pol(gdbstub=True, host_dump=False) if system_present else cast(ProfilePolicy, object())
    )

    async def _go() -> BootStepResult:
        return await runs_boot._run_boot_and_capture_outcome(
            cast(AsyncConnection, object()),
            cast(RequestContext, object()),
            cast(Run, _ExpectedFailureRun(uuid4(), expected)),
            cast(Booter, _ReadyBooter()),
            cast(Connector, object() if connector is None else connector),
            cast(ProfilePolicy, policy),
            None,
            0,
            accel=None,
            system_handle=system_handle,
        )

    return asyncio.run(_go()), audits


_MARKER_THEN_UBSAN_PANIC = (
    b"[    1.0] booting\n"
    b"kdive-ready\n"
    b"[    2.0] UBSAN: shift-out-of-bounds in kernel/foo.c:12:34\n"
    b"[    2.1] Kernel panic - not syncing: sanitizer trap\n"
)


def test_ready_boot_downgrades_to_expected_crash_when_panic_declared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A regression run declaring an expected panic whose splat lands *after* the readiness
    # marker must record expected_crash_observed, not a false ready (#1267).
    result, audits = _run_ready_path(
        monkeypatch,
        expected={"kind": "panic", "pattern": "Kernel panic"},
        console=_MARKER_THEN_UBSAN_PANIC,
    )
    assert result["boot_outcome"] == "expected_crash_observed"
    assert result["expectation_matched"] is True
    assert "Kernel panic" in result["matched_line"]
    # record_expected_crash audits the outcome exactly once; the ready-path audit is skipped.
    assert len(audits) == 1


def test_ready_boot_downgrades_to_expected_crash_when_ubsan_declared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, audits = _run_ready_path(
        monkeypatch,
        expected={"kind": "ubsan", "pattern": "UBSAN:"},
        console=_MARKER_THEN_UBSAN_PANIC,
    )
    assert result["boot_outcome"] == "expected_crash_observed"
    assert "UBSAN:" in result["matched_line"]
    assert len(audits) == 1


def test_ready_boot_stays_ready_when_declared_signature_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Declared expectation, but the console never shows it: the boot is a genuine ready.
    result, audits = _run_ready_path(
        monkeypatch,
        expected={"kind": "panic", "pattern": "Kernel panic"},
        console=b"[    1.0] booting\nkdive-ready\n[    2.0] all services up\n",
    )
    assert result["boot_outcome"] == "ready"
    assert len(audits) == 1


def test_ready_boot_downgrade_never_probes_the_gdbstub(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ADR-0628 decision 1: the post-ready downgrade path (ADR-0383) reaches record_expected_crash
    # on a guest that already hit kdive-ready, so it may still be executing. An RSP connect stops
    # a live vCPU (ADR-0233 decision 3), and a post-marker panic string does not establish a halt
    # — so this path passes no connector and the stub stays inert even though it is provisioned
    # and would answer.
    conn_fake = _Connector(raises=False)
    result, _ = _run_ready_path(
        monkeypatch,
        expected={"kind": "panic", "pattern": "Kernel panic"},
        console=_MARKER_THEN_UBSAN_PANIC,
        connector=conn_fake,
        system_present=True,
    )
    assert result["boot_outcome"] == "expected_crash_observed"
    assert conn_fake.opened == []
    assert result["available_capture"] == ["console"]
    assert result["inert_capture"] == ["gdbstub"]


def test_ready_boot_stays_ready_without_expectation_even_with_post_marker_panic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Blast-radius guard: a Run with no expected_boot_failure is never reclassified, even if
    # its console shows a post-marker panic. Only declared-expectation Runs are downgraded.
    result, audits = _run_ready_path(
        monkeypatch,
        expected=None,
        console=_MARKER_THEN_UBSAN_PANIC,
    )
    assert result["boot_outcome"] == "ready"
    assert len(audits) == 1


# --- #1415 mutation sweep: pin collaborator wiring, result dicts, and probe arguments -----------


class _RecordingConnector:
    """Records the (handle, kind) open_transport was probed with; the stub is always reachable."""

    def __init__(self) -> None:
        self.calls: list[tuple[object, object]] = []

    def open_transport(self, system: object, kind: object) -> object:
        self.calls.append((system, kind))
        return object()

    def close_transport(self, _handle: object) -> None: ...


def test_gdbstub_reachable_preserves_opaque_handle_and_kind() -> None:
    conn = _RecordingConnector()
    assert (
        boot_evidence.gdbstub_reachable(cast(Connector, conn), SystemHandle("opaque-target"))
        is True
    )
    ((system, kind),) = conn.calls
    assert system == "opaque-target"
    assert kind == "gdbstub"


class _KeyedPol:
    """A ProfilePolicy whose predicates answer True only for the exact profile object handed in.

    Passing ``None`` (a mutated arg) therefore flips every predicate to False, so a dropped
    capture method in the output pins that the real profile was threaded through.
    """

    def __init__(
        self,
        profile: object,
        *,
        gdbstub: bool = False,
        host_dump: bool = False,
        method: CaptureMethod = CaptureMethod.CONSOLE,
    ) -> None:
        self._p = profile
        self._gdbstub, self._host_dump, self._method = gdbstub, host_dump, method

    def gdbstub_provisioned(self, profile: object) -> bool:
        return self._gdbstub and profile is self._p

    def host_dump_provisioned(self, profile: object) -> bool:
        return self._host_dump and profile is self._p

    def capture_method(self, profile: object) -> CaptureMethod:
        return self._method if profile is self._p else CaptureMethod.CONSOLE


def test_available_capture_threads_profile_to_host_dump_predicate() -> None:
    profile = object()
    pol = _KeyedPol(profile, gdbstub=True, host_dump=True)
    out = boot_evidence.available_capture(
        cast(ProfilePolicy, pol), cast(ProvisioningProfile, profile)
    )
    assert out == ["gdbstub", "console", "host_dump"]


def test_inert_capture_threads_profile_to_every_predicate() -> None:
    profile = object()
    pol = _KeyedPol(profile, gdbstub=True, host_dump=True, method=CaptureMethod.KDUMP)
    out = boot_evidence.inert_capture(cast(ProfilePolicy, pol), cast(ProvisioningProfile, profile))
    assert out == ["gdbstub", "host_dump", "kdump"]


class _RecordingSnap:
    def __init__(self, mark: int) -> None:
        self.mark = mark
        self.seen: list[object] = []

    async def mark_boot_window(self, system_id: object) -> int:
        self.seen.append(system_id)
        return self.mark

    async def snapshot(self, conn: object, system_id: object, run_id: object, start_index: int = 0):
        return None


def test_mark_boot_window_passes_system_id_to_snapshotter() -> None:
    snap = _RecordingSnap(7)
    sid = uuid4()
    assert asyncio.run(boot_evidence.mark_boot_window(sid, cast(ConsoleSnapshotter, snap))) == 7
    assert snap.seen == [sid]


def test_capture_run_console_threads_provider_snapshot_args() -> None:
    seen: list[tuple[object, ...]] = []
    conn, sid, rid = object(), uuid4(), uuid4()
    expected = ConsoleSnapshot(uuid4(), "k", b"x")

    class Snapshotter:
        async def snapshot(self, c, s, r, start_index=0):
            seen.append((c, s, r, start_index))
            return expected

    result = asyncio.run(
        boot_evidence.capture_run_console(
            cast(AsyncConnection, conn),
            sid,
            rid,
            snapshotter=cast(ConsoleSnapshotter, Snapshotter()),
            mark=7,
        )
    )
    assert result is expected
    assert seen == [(conn, sid, rid, 7)]


def _seed_system_and_run(conn: AsyncConnection, system_id: UUID, run_id: UUID):
    async def _seed() -> None:
        resource_id, allocation_id, investigation_id = uuid4(), uuid4(), uuid4()
        await conn.execute(
            "INSERT INTO resources (id, kind, pool, cost_class, status, host_uri) VALUES "
            "(%s, 'local-libvirt', 'default', 'standard', 'available', 'qemu:///system')",
            (resource_id,),
        )
        await conn.execute(
            "INSERT INTO allocations (id, resource_id, state, principal, project) "
            "VALUES (%s, %s, 'granted', 'p', 'proj')",
            (allocation_id, resource_id),
        )
        await conn.execute(
            "INSERT INTO systems (id, allocation_id, state, provisioning_profile, principal, "
            "project) VALUES (%s, %s, 'ready', '{}'::jsonb, 'p', 'proj')",
            (system_id, allocation_id),
        )
        await conn.execute(
            "INSERT INTO investigations (id, principal, project, title, state) "
            "VALUES (%s, 'p', 'proj', 't', 'open')",
            (investigation_id,),
        )
        await conn.execute(
            "INSERT INTO runs (id, investigation_id, system_id, target_kind, state, "
            "build_profile, principal, project) "
            "VALUES (%s, %s, %s, 'local-libvirt', 'created', '{}'::jsonb, 'p', 'proj')",
            (run_id, investigation_id, system_id),
        )

    return _seed()


def test_upsert_row_and_existing_row_carry_etag_key_and_data(migrated_url: str) -> None:
    """The console row round-trips its etag/object_key/bytes and refreshes a changed etag."""
    system_id, run_id = uuid4(), uuid4()
    key = f"local/systems/{system_id}/console-{run_id}"

    def _stored(etag: str) -> StoredArtifact:
        return StoredArtifact(key, etag, Sensitivity.REDACTED, "console", version_id="test-version")

    async def _run():
        async with AsyncConnectionPool(migrated_url, min_size=1, max_size=2, open=False) as pool:
            await pool.open()
            async with pool.connection() as conn:
                await _seed_system_and_run(conn, system_id, run_id)
                a1 = await local_console._upsert_console_artifact_row(
                    conn, system_id, run_id, _stored("etag-1"), b"AAAA"
                )
                existing = await local_console._existing_console_row(conn, system_id, key)
                a2 = await local_console._upsert_console_artifact_row(
                    conn, system_id, run_id, _stored("etag-2"), b"BBBB"
                )
                row = await (
                    await conn.execute("SELECT etag FROM artifacts WHERE id = %s", (a1.id,))
                ).fetchone()
            return a1, existing, a2, row

    a1, existing, a2, row = asyncio.run(_run())
    # Insert path returns the redacted bytes it stored, keyed by the stored object key.
    assert a1.data == b"AAAA"
    # _existing_console_row surfaces the exact persisted id + etag.
    assert existing is not None
    assert existing.id == a1.id
    assert existing.etag == "etag-1"
    # Same-Run refresh path keeps the row id + key and carries the new bytes.
    assert a2.id == a1.id
    assert a2.object_key == key
    assert a2.data == b"BBBB"
    # A changed etag is refreshed in place (the != guard fires, not its inverse).
    assert row is not None and row[0] == "etag-2"


def test_record_crash_halted_live_threads_args_and_pins_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, ctx = object(), object()
    run = _FakeRun(None)
    sid = uuid4()
    connector, snap = object(), object()
    artifact = ConsoleSnapshot(uuid4(), "tenant/console", _PANIC_CONSOLE)
    profile = object()
    profiles_seen: list[object] = []
    seen: dict[str, object] = {}

    async def _get(c, s):
        seen["get"] = (c, s)
        return _FakeSystem(_PROFILE_DICT)

    class _Pol2:
        def gdbstub_provisioned(self, p):
            profiles_seen.append(p)
            return True

        def host_dump_provisioned(self, p):
            profiles_seen.append(p)
            return True

        def capture_method(self, p):
            return CaptureMethod.CONSOLE

    async def _cap(c, s, r, *, snapshotter, mark):
        seen["cap"] = (c, s, r, snapshotter, mark)
        return artifact

    def _reach(connector_arg, system_id):
        seen["reach"] = (connector_arg, system_id)
        return True

    async def _audit(c, x, r):
        seen["audit"] = (c, x, r)

    monkeypatch.setattr(boot_evidence.SYSTEMS, "get", _get)
    monkeypatch.setattr(
        boot_evidence.ProvisioningProfile, "parse", staticmethod(lambda _pd: profile)
    )
    monkeypatch.setattr(boot_evidence, "capture_run_console", _cap)
    monkeypatch.setattr(boot_evidence, "gdbstub_reachable", _reach)
    monkeypatch.setattr(boot_evidence, "record_boot_audit", _audit)

    result = asyncio.run(
        boot_evidence.record_crash_halted_live(
            cast(AsyncConnection, conn),
            cast(RequestContext, ctx),
            cast(Run, run),
            system_id=sid,
            connector=cast(Connector, connector),
            profile_policy=cast(ProfilePolicy, _Pol2()),
            snapshotter=cast(ConsoleSnapshotter, snap),
            mark=5,
            system_handle=libvirt_system_handle,
        )
    )
    assert result == {
        "system_id": str(sid),
        "boot_outcome": "crashed_halted_live",
        "evidence_kind": "console",
        "evidence_artifact_id": str(artifact.id),
        "available_capture": ["gdbstub", "console", "host_dump"],
    }
    assert seen["get"] == (conn, sid)
    assert seen["cap"] == (conn, sid, run.id, snap, 5)
    assert seen["reach"] == (connector, "boot-provider-target")
    assert seen["audit"] == (conn, ctx, run)
    assert None not in profiles_seen  # the parsed profile threads into every predicate


def test_record_crash_halted_live_returns_none_when_no_console(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _get(_c, _s):
        return _FakeSystem(_PROFILE_DICT)

    async def _cap(*_a, **_k):
        return None  # no console artifact captured

    monkeypatch.setattr(boot_evidence.SYSTEMS, "get", _get)
    monkeypatch.setattr(boot_evidence, "capture_run_console", _cap)

    result = asyncio.run(
        boot_evidence.record_crash_halted_live(
            cast(AsyncConnection, object()),
            cast(RequestContext, object()),
            cast(Run, _FakeRun(None)),
            system_id=uuid4(),
            connector=cast(Connector, _Connector(raises=False)),
            profile_policy=cast(ProfilePolicy, _Pol(gdbstub=True, host_dump=False)),
            snapshotter=None,
            mark=0,
            system_handle=libvirt_system_handle,
        )
    )
    assert result is None  # a missing artifact short-circuits without dereferencing None.data


def test_record_expected_crash_threads_args_and_pins_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, ctx = object(), object()
    run = _FakeRun({"kind": "console_crash", "pattern": "panic"})
    sid = uuid4()
    pol = object()
    artifact = ConsoleSnapshot(uuid4(), "k", _PANIC_CONSOLE)
    seen: dict[str, object] = {}

    async def _capture(c, s, p, *, connector, panicked, system_handle):
        assert system_handle is libvirt_system_handle
        seen["capture"] = (c, s, p, connector, panicked)
        return ["console"], ["gdbstub"]

    async def _audit(c, x, r):
        seen["audit"] = (c, x, r)

    monkeypatch.setattr(boot_evidence, "_expected_crash_capture", _capture)
    monkeypatch.setattr(boot_evidence, "record_boot_audit", _audit)

    result = asyncio.run(
        boot_evidence.record_expected_crash(
            cast(AsyncConnection, conn),
            cast(RequestContext, ctx),
            cast(Run, run),
            system_id=sid,
            profile_policy=cast(ProfilePolicy, pol),
            artifact=artifact,
            matched_line="the panic line",
            system_handle=libvirt_system_handle,
        )
    )
    assert result == {
        "system_id": str(sid),
        "boot_outcome": "expected_crash_observed",
        "expectation_matched": True,
        "evidence_kind": "console",
        "evidence_artifact_id": str(artifact.id),
        "available_capture": ["console"],
        "inert_capture": ["gdbstub"],
        "matched_line": "the panic line",
    }
    # The panic-signature gate is computed by record_expected_crash and threaded in, and the
    # connector reaches the helper verbatim (ADR-0628).
    assert seen["capture"] == (conn, sid, pol, None, True)
    assert seen["audit"] == (conn, ctx, run)


def test_expected_crash_capture_threads_args(monkeypatch: pytest.MonkeyPatch) -> None:
    conn, sid, profile = object(), uuid4(), object()
    profiles_seen: list[object] = []
    seen: dict[str, object] = {}

    async def _get(c, s):
        seen["get"] = (c, s)
        return _FakeSystem(_PROFILE_DICT)

    class _Pol3:
        def gdbstub_provisioned(self, p):
            profiles_seen.append(p)
            return True

        def host_dump_provisioned(self, p):
            profiles_seen.append(p)
            return False

        def capture_method(self, p):
            return CaptureMethod.CONSOLE

    monkeypatch.setattr(boot_evidence.SYSTEMS, "get", _get)
    monkeypatch.setattr(
        boot_evidence.ProvisioningProfile, "parse", staticmethod(lambda _pd: profile)
    )
    out = asyncio.run(
        boot_evidence._expected_crash_capture(
            cast(AsyncConnection, conn),
            sid,
            cast(ProfilePolicy, _Pol3()),
            connector=None,
            panicked=True,
            system_handle=libvirt_system_handle,
        )
    )
    assert out == (["console"], ["gdbstub"])
    assert seen["get"] == (conn, sid)
    assert None not in profiles_seen  # the parsed profile threads into inert_capture


def test_expected_crash_capture_omits_invalid_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _get(_conn: object, _system_id: UUID) -> _FakeSystem:
        return _FakeSystem(_PROFILE_DICT)

    def _invalid(_data: object) -> ProvisioningProfile:
        raise CategorizedError(
            "invalid provisioning profile",
            category=ErrorCategory.CONFIGURATION_ERROR,
        )

    monkeypatch.setattr(boot_evidence.SYSTEMS, "get", _get)
    monkeypatch.setattr(boot_evidence.ProvisioningProfile, "parse", staticmethod(_invalid))

    result = asyncio.run(
        boot_evidence._expected_crash_capture(
            cast(AsyncConnection, object()),
            uuid4(),
            cast(ProfilePolicy, object()),
            connector=None,
            panicked=True,
            system_handle=libvirt_system_handle,
        )
    )

    assert result == (["console"], [])


def test_expected_crash_capture_propagates_unexpected_parser_fault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _get(_conn: object, _system_id: UUID) -> _FakeSystem:
        return _FakeSystem(_PROFILE_DICT)

    def _fault(_data: object) -> ProvisioningProfile:
        raise RuntimeError("parser fault")

    monkeypatch.setattr(boot_evidence.SYSTEMS, "get", _get)
    monkeypatch.setattr(boot_evidence.ProvisioningProfile, "parse", staticmethod(_fault))

    with pytest.raises(RuntimeError, match="parser fault"):
        asyncio.run(
            boot_evidence._expected_crash_capture(
                cast(AsyncConnection, object()),
                uuid4(),
                cast(ProfilePolicy, object()),
                connector=None,
                panicked=True,
                system_handle=libvirt_system_handle,
            )
        )


def test_evaluate_expected_failure_none_when_artifact_missing() -> None:
    run = _FakeRun({"kind": "console_crash", "pattern": "panic"})  # expectation declared
    out = asyncio.run(
        boot_evidence.evaluate_expected_failure_after_ready(
            cast(AsyncConnection, object()),
            cast(RequestContext, object()),
            cast(Run, run),
            system_id=uuid4(),
            profile_policy=cast(ProfilePolicy, object()),
            artifact=None,
            system_handle=libvirt_system_handle,
        )
    )
    assert out is None  # a declared expectation with no artifact must not deref None.data


def test_evaluate_expected_failure_threads_args_to_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, ctx = object(), object()
    run = _FakeRun({"kind": "console_crash", "pattern": "Kernel panic"})
    sid, pol = uuid4(), object()
    artifact = ConsoleSnapshot(uuid4(), "k", _PANIC_CONSOLE)
    seen: dict[str, object] = {}

    async def _record_exp(
        c, x, r, *, system_id, profile_policy, artifact, matched_line, system_handle
    ):
        assert system_handle is libvirt_system_handle
        seen.update(c=c, x=x, r=r, sid=system_id, pol=profile_policy, art=artifact, ml=matched_line)
        return {"ok": True}

    monkeypatch.setattr(boot_evidence, "record_expected_crash", _record_exp)
    out = asyncio.run(
        boot_evidence.evaluate_expected_failure_after_ready(
            cast(AsyncConnection, conn),
            cast(RequestContext, ctx),
            cast(Run, run),
            system_id=sid,
            profile_policy=cast(ProfilePolicy, pol),
            artifact=artifact,
            system_handle=libvirt_system_handle,
        )
    )
    assert out == {"ok": True}
    assert seen == {
        "c": conn,
        "x": ctx,
        "r": run,
        "sid": sid,
        "pol": pol,
        "art": artifact,
        "ml": "[ 1.45] Kernel panic - not syncing: VFS: Unable to mount root fs",
    }


@pytest.mark.parametrize(
    "gdbstub,console,connector_present",
    [
        (False, _PANIC_CONSOLE, True),
        (True, b"healthy boot", True),
        (True, _PANIC_CONSOLE, False),
        (True, _PANIC_CONSOLE, True),
    ],
)
def test_expected_crash_target_refusal_respects_probe_gates(
    monkeypatch: pytest.MonkeyPatch, gdbstub: bool, console: bytes, connector_present: bool
) -> None:
    calls: list[UUID] = []

    def refuse(system_id: UUID, name: str | None) -> SystemHandle:
        assert name == "boot-provider-target"
        calls.append(system_id)
        raise CategorizedError("target unavailable", category=ErrorCategory.NOT_IMPLEMENTED)

    result, audits = _record_expected(
        monkeypatch,
        gdbstub=gdbstub,
        host_dump=False,
        kdump=False,
        system_present=True,
        console=console,
        connector=_Connector(raises=False) if connector_present else None,
        system_handle=refuse,
    )
    assert result is not None and result["available_capture"] == ["console"]
    assert len(audits) == 1
    assert len(calls) == int(gdbstub and connector_present and console == _PANIC_CONSOLE)


def test_halted_crash_propagates_target_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_id: UUID, _name: str | None) -> SystemHandle:
        raise CategorizedError("target unavailable", category=ErrorCategory.NOT_IMPLEMENTED)

    with pytest.raises(CategorizedError) as caught:
        _record(
            monkeypatch,
            gdbstub=True,
            host_dump=False,
            console=_PANIC_CONSOLE,
            reachable=True,
            system_handle=refuse,
        )
    assert caught.value.category is ErrorCategory.NOT_IMPLEMENTED


def test_ready_boot_never_resolves_an_operation_target(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(_id: UUID, _name: str | None) -> SystemHandle:
        raise AssertionError("a ready guest must not be probed")

    result, audits = _run_ready_path(
        monkeypatch,
        expected={"kind": "console_crash", "pattern": "Kernel panic"},
        console=_PANIC_CONSOLE,
        connector=_Connector(raises=False),
        system_present=True,
        system_handle=forbidden,
    )
    assert result["boot_outcome"] == "expected_crash_observed"
    assert result["available_capture"] == ["console"]
    assert len(audits) == 1
