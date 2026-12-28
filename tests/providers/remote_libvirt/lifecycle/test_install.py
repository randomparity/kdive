"""Unit tests for the remote-libvirt Install + Boot plane (issue #204, ADR-0082).

Drive the full install/boot orchestration with a scripted guest-agent double and a fake
store; no libvirt host, no MinIO. The scripted agent implements GuestAgentExec's two-phase
guest-exec / guest-exec-status protocol so the tests exercise the real seam, not a mock of it.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import libvirt
import pytest

from kdive.artifacts.storage import ArtifactWriteRequest, HeadResult, StoredArtifact
from kdive.domain.capture import CaptureMethod
from kdive.domain.errors import CategorizedError, ErrorCategory, retryable_category
from kdive.providers.ports.lifecycle import InstallRequest
from kdive.providers.remote_libvirt.config import RemoteLibvirtConfig, TlsCertRefs
from kdive.providers.remote_libvirt.lifecycle.install import (
    _HELPER_EX_TEMPFAIL,
    RemoteLibvirtInstall,
)
from kdive.providers.shared.guest_agent import AgentExecResult
from kdive.security.secrets.redaction import REDACTION
from kdive.security.secrets.secret_registry import SecretRegistry
from tests.providers.remote_libvirt.conftest import RecordingBackend, libvirt_error

_URL = "https://store.example/t/runs/r1/kernel?X-Amz-Signature=deadbeefcafe&X-Amz-Expires=3600"

_DEBUG_URL = "https://store.example/object-2?capability=second-secret"

type _Handler = Callable[[list[str]], AgentExecResult]


class _ScriptedAgent:
    """A qemu_agent_command double implementing the two-phase guest-exec protocol.

    ``handler(argv)`` returns the command's AgentExecResult or raises libvirt.libvirtError
    to simulate an unreachable agent (raised on the guest-exec spawn, the way a real torn-down
    agent surfaces). Records every argv it ran.
    """

    def __init__(self, handler: _Handler) -> None:
        self._handler = handler
        self._pending: dict[int, AgentExecResult] = {}
        self._next_pid = 1
        self.argvs: list[list[str]] = []

    def __call__(self, domain: object, command: str, timeout: int, flags: int) -> str:
        payload = json.loads(command)
        if payload["execute"] == "guest-exec":
            args = payload["arguments"]
            argv = [args["path"], *args["arg"]]
            result = self._handler(argv)  # may raise libvirtError
            self.argvs.append(argv)
            pid = self._next_pid
            self._next_pid += 1
            self._pending[pid] = result
            return json.dumps({"return": {"pid": pid}})
        if payload["execute"] == "guest-exec-status":
            result = self._pending.pop(payload["arguments"]["pid"])
            return json.dumps(
                {
                    "return": {
                        "exited": True,
                        "exitcode": result.exit_status,
                        "out-data": base64.b64encode(result.stdout).decode(),
                        "err-data": base64.b64encode(result.stderr).decode(),
                    }
                }
            )
        raise AssertionError(payload)


class _RecordingAgent(_ScriptedAgent):
    """A scripted agent that records the domain name handed to each guest-exec spawn."""

    def __init__(self, handler: _Handler, seen_domains: list[str]) -> None:
        super().__init__(handler)
        self._seen_domains = seen_domains

    def __call__(self, domain: object, command: str, timeout: int, flags: int) -> str:
        payload = json.loads(command)
        if payload["execute"] == "guest-exec":
            self._seen_domains.append(domain.name())  # ty: ignore[unresolved-attribute]
        return super().__call__(domain, command, timeout, flags)


class _FakeDomain:
    def __init__(self, name: str) -> None:
        self._name = name

    def name(self) -> str:
        return self._name


class _FakeStore:
    """Mints a fixed presigned GET and records the persisted redacted transcript."""

    def __init__(self) -> None:
        self.writes: list[ArtifactWriteRequest] = []
        self.presigned: list[tuple[str, int, str | None]] = []

    def head(self, key: str, *, version_id: str | None = None) -> HeadResult | None:
        assert key in {"build/vmlinux", "remote-libvirt/runs/r1/kernel"}
        return HeadResult(123, None, "etag", datetime.now(UTC), version_id or "current-version")

    def presign_get(self, key: str, *, expires_in: int, version_id: str) -> str:
        self.presigned.append((key, expires_in, version_id))
        return _DEBUG_URL if key == "build/vmlinux" else _URL

    def put_artifact(self, request: ArtifactWriteRequest) -> StoredArtifact:
        self.writes.append(request)
        return StoredArtifact(
            request.key(),
            "etag",
            request.sensitivity,
            request.retention_class,
            version_id="test-version",
        )


class _FakeConn:
    def __init__(self) -> None:
        self.closed = False

    def lookupByName(self, name: str) -> _FakeDomain:  # noqa: N802 - libvirt binding name
        return _FakeDomain(name)

    def close(self) -> None:
        self.closed = True


def _config() -> RemoteLibvirtConfig:
    return RemoteLibvirtConfig(
        uri="qemu+tls://host.example/system",
        cert_refs=TlsCertRefs("cc", "ck", "ca"),
        concurrent_allocation_cap=1,
        gdb_addr="127.0.0.1",
    )


def _backend() -> RecordingBackend:
    # The conftest SecretBackend double; materialized_pkipath resolves the cert refs through it
    # into a real temp pkipath (created+deleted per op) without touching a real secrets root.
    return RecordingBackend()


def _install(
    handler: _Handler, store: _FakeStore, registry: SecretRegistry, *, install_timeout_s: float = 60
) -> RemoteLibvirtInstall:
    return RemoteLibvirtInstall(
        secret_registry=registry,
        config_factory=_config,
        open_connection=lambda _uri: _FakeConn(),
        store_factory=lambda: store,
        agent_command=_ScriptedAgent(handler),
        secret_backend_factory=_backend,
        sleep=lambda _s: None,
        install_timeout_s=install_timeout_s,
    )


def _request(method: CaptureMethod, cmdline: str) -> InstallRequest:
    return InstallRequest(
        system_id=uuid4(),
        run_id=uuid4(),
        kernel_ref="remote-libvirt/runs/r1/kernel",
        cmdline=cmdline,
        method=method,
    )


def test_install_composes_helper_argv_with_url_cmdline_and_method() -> None:
    seen: list[list[str]] = []

    def handler(argv: list[str]) -> AgentExecResult:
        seen.append(argv)
        return AgentExecResult(0, b"installed", b"")

    store = _FakeStore()
    agent = _ScriptedAgent(handler)
    inst = RemoteLibvirtInstall(
        secret_registry=SecretRegistry(),
        config_factory=_config,
        open_connection=lambda _uri: _FakeConn(),
        store_factory=lambda: store,
        agent_command=agent,
        secret_backend_factory=_backend,
        sleep=lambda _s: None,
    )
    inst.install(_request(CaptureMethod.HOST_DUMP, "console=ttyS0 root=/dev/vda"))
    assert seen[0] == [
        "/usr/local/sbin/kdive-install-kernel",
        "install",
        "--url",
        _URL,
        "--cmdline",
        "console=ttyS0 root=/dev/vda",
        "--method",
        "host_dump",
    ]
    assert store.presigned == [("remote-libvirt/runs/r1/kernel", 3600, "current-version")]


@pytest.mark.parametrize("version", ["recorded-version", None])
def test_install_stages_version_pinned_debug_object_and_masks_both_urls(
    version: str | None,
) -> None:
    store = _FakeStore()
    registry = SecretRegistry()
    seen = []

    def helper(argv: list[str]) -> AgentExecResult:
        seen.append(argv)
        assert {_URL, _DEBUG_URL} <= registry.snapshot()
        return AgentExecResult(0, _DEBUG_URL.encode(), _URL.encode())

    request = replace(
        _request(CaptureMethod.HOST_DUMP, "console=hvc0"),
        debuginfo_ref="build/vmlinux",
        artifact_versions={"vmlinux": version} if version else None,
    )
    _install(helper, store, registry, install_timeout_s=42.5).install(request)
    assert store.presigned[-1] == ("build/vmlinux", 3600, version or "current-version")
    assert seen[0][-6:] == [
        "--debuginfo-url",
        _DEBUG_URL,
        "--debuginfo-bytes",
        "123",
        "--install-timeout-seconds",
        "42.5",
    ]
    assert not {_URL, _DEBUG_URL} & registry.snapshot()
    assert all(url.encode() not in store.writes[0].data for url in (_URL, _DEBUG_URL))


def test_missing_kernel_bundle_fails_before_guest_exec(monkeypatch) -> None:
    store = _FakeStore()
    monkeypatch.setattr(store, "head", lambda *a, **kw: None)

    def unexpected(argv: list[str]) -> AgentExecResult:
        pytest.fail("a missing bundle must fail before guest exec")

    with pytest.raises(CategorizedError, match="kernel bundle of this Run is missing") as caught:
        _install(unexpected, store, SecretRegistry()).install(
            _request(CaptureMethod.HOST_DUMP, "console=hvc0")
        )
    assert caught.value.category is ErrorCategory.STALE_HANDLE
    assert store.presigned == []


def test_missing_vmlinux_version_fails_before_guest_exec(monkeypatch) -> None:
    store = _FakeStore()
    monkeypatch.setattr(store, "head", lambda *a, **kw: None)
    request = replace(
        _request(CaptureMethod.HOST_DUMP, "console=hvc0"),
        debuginfo_ref="build/vmlinux",
        artifact_versions={"kernel": "kernel-v1", "vmlinux": "missing-version"},
    )

    def unexpected(argv: list[str]) -> AgentExecResult:
        pytest.fail("missing DWARF must fail before guest exec")

    recovery = r"vmlinux version is missing.*fresh Investigation.*new Run.*upload and complete"
    with pytest.raises(CategorizedError, match=recovery) as caught:
        _install(unexpected, store, SecretRegistry()).install(request)
    assert caught.value.category is ErrorCategory.STALE_HANDLE
    assert not store.writes


@pytest.mark.parametrize("flag", ["--debuginfo-url", "--install-timeout-seconds"])
def test_old_image_explains_how_to_restore_vmlinux_support(flag: str) -> None:
    def legacy(argv: list[str]) -> AgentExecResult:
        return AgentExecResult(
            1, b"", f"kdive-install-kernel: unknown install arg: {flag}".encode()
        )

    request = replace(
        _request(CaptureMethod.HOST_DUMP, "console=hvc0"), debuginfo_ref="build/vmlinux"
    )
    with pytest.raises(CategorizedError, match="rebuild.*provision a fresh System") as caught:
        _install(legacy, _FakeStore(), SecretRegistry()).install(request)
    assert caught.value.category is ErrorCategory.INSTALL_FAILURE


def test_install_presigns_the_catalogued_kernel_version() -> None:
    store = _FakeStore()
    request = replace(
        _request(CaptureMethod.HOST_DUMP, "console=ttyS0"),
        artifact_versions={"kernel": "kernel-v1"},
    )

    _install(lambda _argv: AgentExecResult(0, b"ok", b""), store, SecretRegistry()).install(request)

    assert store.presigned == [("remote-libvirt/runs/r1/kernel", 3600, "kernel-v1")]


def test_install_carries_crashkernel_cmdline_only_for_kdump() -> None:
    captured: dict[str, list[str]] = {}

    def handler(argv: list[str]) -> AgentExecResult:
        captured["argv"] = argv
        return AgentExecResult(0, b"ok", b"")

    store = _FakeStore()
    kdump_cmdline = "console=ttyS0 root=/dev/vda crashkernel=256M"
    _install(handler, store, SecretRegistry()).install(_request(CaptureMethod.KDUMP, kdump_cmdline))
    assert any("crashkernel=256M" in tok for tok in captured["argv"])
    captured.clear()
    _install(handler, store, SecretRegistry()).install(
        _request(CaptureMethod.HOST_DUMP, "console=ttyS0 root=/dev/vda")
    )
    assert not any("crashkernel" in tok for tok in captured["argv"])


def test_install_registers_and_redacts_the_capability_url() -> None:
    registry = SecretRegistry()

    def handler(argv: list[str]) -> AgentExecResult:
        # The helper echoes the URL on stderr (a curl progress line).
        return AgentExecResult(0, b"ok", f"GET {_URL}".encode())

    store = _FakeStore()
    _install(handler, store, registry).install(_request(CaptureMethod.HOST_DUMP, "console=ttyS0"))
    assert len(store.writes) == 1
    persisted = store.writes[0].data.decode("utf-8")
    assert _URL not in persisted
    assert REDACTION in persisted
    assert _URL not in registry.snapshot()  # released after persist


def test_install_loopback_endpoint_fails_before_touching_the_guest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A loopback object-store endpoint the remote guest cannot reach must fail fast as a
    # configuration_error, before the presigned GET is minted or the guest agent is run
    # (ADR-0105, #375).
    monkeypatch.setenv("KDIVE_S3_ENDPOINT_URL", "http://localhost:9000")
    agent = _ScriptedAgent(lambda _argv: AgentExecResult(0, b"ok", b""))
    store = _FakeStore()
    inst = RemoteLibvirtInstall(
        secret_registry=SecretRegistry(),
        config_factory=_config,
        open_connection=lambda _uri: _FakeConn(),
        store_factory=lambda: store,
        agent_command=agent,
        secret_backend_factory=_backend,
        sleep=lambda _s: None,
    )
    with pytest.raises(CategorizedError) as excinfo:
        inst.install(_request(CaptureMethod.HOST_DUMP, "console=ttyS0"))
    assert excinfo.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert excinfo.value.details["env_var"] == "KDIVE_S3_ENDPOINT_URL"
    assert agent.argvs == []  # never reached the guest
    assert store.presigned == []  # never minted the GET


def test_install_targets_the_requests_domain_and_owner() -> None:
    # The install op must look up and exec against the System's own domain (kdive-<id>) and
    # persist the transcript under that System's owner id, never a null/other identity.
    seen_domains: list[str] = []

    def handler(argv: list[str]) -> AgentExecResult:
        return AgentExecResult(0, b"ok", b"")

    store = _FakeStore()
    agent = _RecordingAgent(handler, seen_domains)
    inst = RemoteLibvirtInstall(
        secret_registry=SecretRegistry(),
        config_factory=_config,
        open_connection=lambda _uri: _FakeConn(),
        store_factory=lambda: store,
        agent_command=agent,
        secret_backend_factory=_backend,
        sleep=lambda _s: None,
    )
    request = _request(CaptureMethod.HOST_DUMP, "console=ttyS0")
    inst.install(request)

    expected_domain = f"kdive-{request.system_id}"
    assert seen_domains == [expected_domain]
    assert store.writes[0].owner_id == str(request.system_id)
    assert store.writes[0].owner_kind == "systems"


def test_install_opens_connection_with_pkipath_under_configured_base_dir(tmp_path) -> None:  # noqa: ANN001
    # The injected pki_base_dir governs where the per-op TLS materials are staged; the opener
    # must receive a URI whose pkipath lives under tmp_path, not the system temp dir.
    seen: dict[str, str] = {}

    def _opener(uri: str) -> _FakeConn:
        seen["uri"] = uri
        return _FakeConn()

    inst = RemoteLibvirtInstall(
        secret_registry=SecretRegistry(),
        config_factory=_config,
        open_connection=_opener,
        store_factory=_FakeStore,
        agent_command=_ScriptedAgent(lambda _argv: AgentExecResult(0, b"ok", b"")),
        secret_backend_factory=_backend,
        pki_base_dir=tmp_path,
        sleep=lambda _s: None,
    )
    inst.install(_request(CaptureMethod.HOST_DUMP, "console=ttyS0"))

    assert f"pkipath={tmp_path}" in seen["uri"]


def test_install_nonzero_helper_exit_is_install_failure() -> None:
    def handler(argv: list[str]) -> AgentExecResult:
        return AgentExecResult(3, b"", b"curl: (22) 404")

    request = _request(CaptureMethod.HOST_DUMP, "console=ttyS0")
    with pytest.raises(CategorizedError) as excinfo:
        _install(handler, _FakeStore(), SecretRegistry()).install(request)
    assert excinfo.value.category is ErrorCategory.INSTALL_FAILURE
    assert str(excinfo.value) == "in-guest kernel install exited non-zero"
    assert excinfo.value.details["system_id"] == str(request.system_id)
    assert excinfo.value.details["exit_status"] == 3


def _install_failure_category(exit_status: int) -> CategorizedError:
    """Drive one non-zero helper exit through install() and return the raised error."""
    with pytest.raises(CategorizedError) as excinfo:
        _install(
            lambda _argv: AgentExecResult(exit_status, b"", b"helper stderr"),
            _FakeStore(),
            SecretRegistry(),
        ).install(_request(CaptureMethod.HOST_DUMP, "console=ttyS0"))
    return excinfo.value


def test_helper_exit_code_decides_whether_the_install_may_be_retried() -> None:
    # The whole point of #1653: since ADR-0483 the category decides dead-letter-on-attempt-1 vs a
    # retry that re-mints the presigned GET and self-heals. Drive both codes down the SAME path
    # and assert they land on OPPOSITE sides of the retry boundary — a lost bundle fetch is
    # transient, dracut/grubby are not.
    transient = _install_failure_category(_HELPER_EX_TEMPFAIL)
    deterministic = _install_failure_category(1)

    assert transient.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert retryable_category(transient.category) is True
    assert deterministic.category is ErrorCategory.INSTALL_FAILURE
    assert retryable_category(deterministic.category) is False


@pytest.mark.parametrize(
    ("exit_status", "condition"),
    [
        (1, "an OLD guest image, built before ADR-0489: exit 1 for every failure"),
        (2, "a `set -e` propagation from an unguarded in-guest command"),
        (137, "the helper was SIGKILLed (128+9)"),
        (76, "a code a NEWER helper may add that this worker has not learned"),
    ],
)
def test_unrecognised_helper_exit_keeps_the_pre_contract_install_failure(
    exit_status: int, condition: str
) -> None:
    # The helper ships baked into an operator-built base image, so the worker and the code it
    # reads are separately versioned in BOTH directions. Anything the worker does not recognise
    # falls back to install_failure — exactly the pre-#1653 behaviour, so an old image degrades
    # rather than being misclassified, and no unknown code is ever assumed retryable.
    error = _install_failure_category(exit_status)
    assert error.category is ErrorCategory.INSTALL_FAILURE, condition
    assert retryable_category(error.category) is False
    assert error.details["exit_status"] == exit_status
    # Discriminating, not a restatement of the default: an old guest emitting a bare 1 for a
    # transient bundle fetch must NOT be read as the code a new guest would have used for it.
    # Widen the mapping to cover this code and the assertion below breaks.
    assert error.category is not _install_failure_category(_HELPER_EX_TEMPFAIL).category


def test_remote_domain_lookup_failure_is_retryable_infrastructure_failure() -> None:
    # This site had NO test and was `install_failure` — non-retryable, so under ADR-0483 a
    # libvirtd restart or network blip on the qemu+tls socket would have permanently stranded
    # the Run instead of self-healing on attempt 2. The lookup is infrastructure, not the
    # in-guest install (which keeps `install_failure`, above).
    class _FailingLookupConn:
        def lookupByName(self, name: str) -> _FakeDomain:  # noqa: N802 - libvirt binding name
            raise libvirt_error(libvirt.VIR_ERR_INTERNAL_ERROR)

        def close(self) -> None:
            return None

    inst = RemoteLibvirtInstall(
        secret_registry=SecretRegistry(),
        config_factory=_config,
        open_connection=lambda _uri: _FailingLookupConn(),
        store_factory=_FakeStore,
        agent_command=_ScriptedAgent(lambda _argv: AgentExecResult(0, b"", b"")),
        secret_backend_factory=_backend,
        sleep=lambda _s: None,
    )
    with pytest.raises(CategorizedError) as excinfo:
        inst.boot(uuid4())
    assert excinfo.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert retryable_category(excinfo.value.category) is True
    assert str(excinfo.value) == "remote domain lookup failed for install/boot"


def test_install_failure_surfaces_the_redacted_transcript() -> None:
    # Regression for #386: the in-guest failure reason must be diagnosable from the worker log,
    # so install_failure carries the in-guest transcript — but the *redacted* one. Guest stderr
    # echoes the presigned capability URL (a curl progress line), which must never reach the
    # error details (CategorizedError.details must be secret-free).
    def handler(argv: list[str]) -> AgentExecResult:
        return AgentExecResult(1, b"removing old kdive slot", f"dracut failed; GET {_URL}".encode())

    with pytest.raises(CategorizedError) as excinfo:
        _install(handler, _FakeStore(), SecretRegistry()).install(
            _request(CaptureMethod.HOST_DUMP, "console=ttyS0")
        )
    details = excinfo.value.details
    transcript = str(details["transcript"])
    assert details["exit_status"] == 1
    assert "dracut failed" in transcript  # the diagnostic reason survives
    assert "removing old kdive slot" in transcript  # stdout is included too
    assert _URL not in transcript  # the capability URL is masked
    assert REDACTION in transcript


def test_install_failure_bounds_the_transcript_tail() -> None:
    # The transcript tail is bounded so a runaway helper log cannot bloat the job error.
    def handler(argv: list[str]) -> AgentExecResult:
        return AgentExecResult(1, b"", b"E" * 10_000)

    with pytest.raises(CategorizedError) as excinfo:
        _install(handler, _FakeStore(), SecretRegistry()).install(
            _request(CaptureMethod.HOST_DUMP, "console=ttyS0")
        )
    assert len(str(excinfo.value.details["transcript"])) <= 2048


def test_install_unreachable_agent_is_transport_failure() -> None:
    def handler(argv: list[str]) -> AgentExecResult:
        raise libvirt_error(libvirt.VIR_ERR_AGENT_UNRESPONSIVE)

    with pytest.raises(CategorizedError) as excinfo:
        _install(handler, _FakeStore(), SecretRegistry()).install(
            _request(CaptureMethod.HOST_DUMP, "console=ttyS0")
        )
    assert excinfo.value.category is ErrorCategory.TRANSPORT_FAILURE


class _FakeClock:
    """A monotonic fake advancing a fixed step per read (shared by GuestAgentExec + the poller)."""

    def __init__(self, step: float = 1.0) -> None:
        self._t = 0.0
        self._step = step

    def __call__(self) -> float:
        self._t += self._step
        return self._t


def _boot_install(handler: _Handler, *, boot_timeout_s: float = 60.0) -> RemoteLibvirtInstall:
    return RemoteLibvirtInstall(
        secret_registry=SecretRegistry(),
        config_factory=_config,
        open_connection=lambda _uri: _FakeConn(),
        store_factory=_FakeStore,
        agent_command=_ScriptedAgent(handler),
        secret_backend_factory=_backend,
        boot_timeout_s=boot_timeout_s,
        boot_poll_s=0.0,
        sleep=lambda _s: None,
        monotonic=_FakeClock(),
    )


def test_boot_ready_when_boot_id_changes_after_reboot() -> None:
    state = {"reboots": 0, "down": 0}

    def handler(argv: list[str]) -> AgentExecResult:
        sub = argv[1]
        if sub == "boot":
            state["reboots"] += 1
            raise libvirt_error(libvirt.VIR_ERR_AGENT_UNRESPONSIVE)  # reboot tears down the agent
        # boot-id
        if state["reboots"] == 0:
            return AgentExecResult(0, b"BASELINE-ID\n", b"")
        state["down"] += 1
        if state["down"] <= 2:
            raise libvirt_error(libvirt.VIR_ERR_AGENT_UNRESPONSIVE)  # still rebooting
        return AgentExecResult(0, b"FRESH-ID\n", b"")

    _boot_install(handler).boot(uuid4())  # returns -> ready
    assert state["reboots"] == 1


def test_boot_runs_baseline_reboot_and_poll_against_the_systems_domain() -> None:
    # boot() reads a baseline boot-id, triggers the reboot, then polls boot-id until it
    # changes — all helper subcommands run against the System's own domain (kdive-<id>).
    system_id = uuid4()
    seen_domains: list[str] = []
    argv_subs: list[str] = []
    state = {"reboots": 0}

    def handler(argv: list[str]) -> AgentExecResult:
        argv_subs.append(argv[1])
        if argv[1] == "boot":
            state["reboots"] += 1
            return AgentExecResult(0, b"scheduled", b"")
        return AgentExecResult(0, (b"BASELINE-ID" if state["reboots"] == 0 else b"FRESH-ID"), b"")

    inst = RemoteLibvirtInstall(
        secret_registry=SecretRegistry(),
        config_factory=_config,
        open_connection=lambda _uri: _FakeConn(),
        store_factory=_FakeStore,
        agent_command=_RecordingAgent(handler, seen_domains),
        secret_backend_factory=_backend,
        boot_timeout_s=60.0,
        boot_poll_s=0.0,
        sleep=lambda _s: None,
        monotonic=_FakeClock(),
    )
    inst.boot(system_id)

    expected_domain = f"kdive-{system_id}"
    assert set(seen_domains) == {expected_domain}  # every helper call hit the right domain
    assert argv_subs[0] == "boot-id"  # baseline read first
    assert "boot" in argv_subs  # reboot triggered
    # A fresh boot-id confirms the reboot, then the kdump arming gate has the last word (#1610).
    assert argv_subs[-2] == "boot-id"
    assert argv_subs[-1] == "kdump-status"


def test_boot_times_out_when_boot_id_never_changes() -> None:
    def handler(argv: list[str]) -> AgentExecResult:
        if argv[1] == "boot":
            return AgentExecResult(0, b"scheduled", b"")  # clean detached return
        return AgentExecResult(0, b"SAME-ID\n", b"")  # never changes

    system_id = uuid4()
    with pytest.raises(CategorizedError) as excinfo:
        _boot_install(handler, boot_timeout_s=5.0).boot(system_id)
    assert excinfo.value.category is ErrorCategory.BOOT_TIMEOUT
    assert str(excinfo.value) == (
        "system did not reboot into a fresh kernel within the boot window"
    )
    assert excinfo.value.details == {"system_id": str(system_id), "timeout_s": 5.0}


def test_boot_tolerates_clean_nonzero_reboot_exit() -> None:
    state = {"reboots": 0}

    def handler(argv: list[str]) -> AgentExecResult:
        if argv[1] == "boot":
            state["reboots"] += 1
            return AgentExecResult(1, b"", b"reboot returned 1 but took effect")
        return AgentExecResult(0, (b"BASELINE-ID" if state["reboots"] == 0 else b"FRESH-ID"), b"")

    _boot_install(handler).boot(uuid4())  # tolerated -> ready on boot-id change


def test_boot_retry_waits_for_a_still_booting_guest_before_the_baseline_read() -> None:
    # A retry after boot_timeout starts while the earlier attempt's reboot may still be in
    # progress, so the guest agent is down. The baseline read waits for it inside the boot
    # window instead of failing the retry with transport_failure before its own boot wait
    # (#3118); the baseline is whatever boot the guest finally came up on.
    state = {"reboots": 0, "baseline_down": 3, "post_reboot_down": 1}
    argv_subs: list[str] = []

    def handler(argv: list[str]) -> AgentExecResult:
        argv_subs.append(argv[1])
        if argv[1] == "boot":
            state["reboots"] += 1
            raise libvirt_error(libvirt.VIR_ERR_AGENT_UNRESPONSIVE)
        if state["reboots"] == 0:
            if state["baseline_down"] > 0:
                state["baseline_down"] -= 1
                raise libvirt_error(libvirt.VIR_ERR_AGENT_UNRESPONSIVE)
            return AgentExecResult(0, b"EARLIER-ATTEMPT-ID\n", b"")
        if state["post_reboot_down"] > 0:
            state["post_reboot_down"] -= 1
            raise libvirt_error(libvirt.VIR_ERR_AGENT_UNRESPONSIVE)
        return AgentExecResult(0, b"FRESH-ID\n", b"")

    _boot_install(handler).boot(uuid4())
    assert state["reboots"] == 1
    assert argv_subs[:4] == ["boot-id", "boot-id", "boot-id", "boot-id"]
    assert argv_subs[4] == "boot"


def test_boot_agent_silent_through_the_baseline_window_is_boot_timeout() -> None:
    # An agent that never answers the baseline read within the boot window is a guest that did
    # not come up in time — the same boot_timeout as a fresh boot that never appears — and no
    # reboot is attempted against a guest whose state was never read.
    argv_subs: list[str] = []

    def handler(argv: list[str]) -> AgentExecResult:
        argv_subs.append(argv[1])
        raise libvirt_error(libvirt.VIR_ERR_AGENT_UNRESPONSIVE)

    system_id = uuid4()
    with pytest.raises(CategorizedError) as excinfo:
        _boot_install(handler, boot_timeout_s=5.0).boot(system_id)
    assert excinfo.value.category is ErrorCategory.BOOT_TIMEOUT
    assert str(excinfo.value) == (
        "guest agent did not answer the pre-reboot boot-id read within the boot window"
    )
    assert excinfo.value.details == {
        "system_id": str(system_id),
        "timeout_s": 5.0,
        "last_agent_category": "transport_failure",
        "last_agent_error": "qemu-guest-agent command failed (agent unreachable or not connected)",
    }
    assert "boot" not in argv_subs


def test_boot_baseline_refused_program_is_not_waited_out() -> None:
    # Only the agent-down categories mean "still booting"; any other fault from the baseline
    # read surfaces at once, exactly as before the wait existed.
    calls: list[str] = []

    def handler(argv: list[str]) -> AgentExecResult:
        calls.append(argv[1])
        raise CategorizedError("refused", category=ErrorCategory.CONFIGURATION_ERROR)

    with pytest.raises(CategorizedError) as excinfo:
        _boot_install(handler).boot(uuid4())
    assert excinfo.value.category is ErrorCategory.CONFIGURATION_ERROR
    assert calls == ["boot-id"]


def test_boot_nonzero_baseline_boot_id_is_install_failure() -> None:
    # A non-zero boot-id baseline read is a fault before any reboot; it surfaces as an
    # install_failure naming the System whose baseline could not be read.
    system_id = uuid4()

    def handler(argv: list[str]) -> AgentExecResult:
        return AgentExecResult(2, b"", b"boot-id read failed")

    with pytest.raises(CategorizedError) as excinfo:
        _boot_install(handler).boot(system_id)
    assert excinfo.value.category is ErrorCategory.INSTALL_FAILURE
    assert excinfo.value.details == {"system_id": str(system_id), "exit_status": 2}


def test_boot_baseline_read_shares_the_helper_exit_code_contract() -> None:
    # Both sites that read a helper exit go through one mapping (ADR-0489), so they cannot drift
    # into disagreeing about what a code means: a tempfail exit from the baseline read is
    # retryable here for the same reason it is on the install path.
    system_id = uuid4()

    def handler(argv: list[str]) -> AgentExecResult:
        return AgentExecResult(_HELPER_EX_TEMPFAIL, b"", b"")

    with pytest.raises(CategorizedError) as excinfo:
        _boot_install(handler).boot(system_id)
    assert excinfo.value.category is ErrorCategory.INFRASTRUCTURE_FAILURE
    assert retryable_category(excinfo.value.category) is True
    assert excinfo.value.details == {
        "system_id": str(system_id),
        "exit_status": _HELPER_EX_TEMPFAIL,
    }


def test_boot_sleeps_the_configured_poll_interval_between_boot_id_polls() -> None:
    # The await loop waits boot_poll_s between polls; assert the configured interval flows
    # through to sleep (not None / not some other value).
    slept: list[float] = []
    state = {"reboots": 0, "polls": 0}

    def handler(argv: list[str]) -> AgentExecResult:
        if argv[1] == "boot":
            state["reboots"] += 1
            return AgentExecResult(0, b"scheduled", b"")
        if state["reboots"] == 0:
            return AgentExecResult(0, b"BASELINE-ID", b"")
        state["polls"] += 1
        # Stay on the baseline for one poll (forcing a sleep), then flip.
        return AgentExecResult(0, (b"BASELINE-ID" if state["polls"] == 1 else b"FRESH-ID"), b"")

    inst = RemoteLibvirtInstall(
        secret_registry=SecretRegistry(),
        config_factory=_config,
        open_connection=lambda _uri: _FakeConn(),
        store_factory=_FakeStore,
        agent_command=_ScriptedAgent(handler),
        secret_backend_factory=_backend,
        boot_timeout_s=60.0,
        boot_poll_s=7.0,
        sleep=slept.append,
        monotonic=_FakeClock(),
    )
    inst.boot(uuid4())

    assert 7.0 in slept


# --- boot gates on kdump arming (#1610) -----------------------------------------------------
#
# runs.boot used to report ready while the guest's capture kernel was still loading, so a
# force_crash straight after boot panicked a guest with no kdump behind it: no vmcore, and with
# the default kernel.panic=0 the guest hung, surfacing much later as a capture readiness_failure.


def _kdump_handler(
    *, crash_size: int, loaded_sequence: list[int], state: dict[str, int]
) -> _Handler:
    """A boot handler that also answers the helper's kdump-status subcommand."""

    def handler(argv: list[str]) -> AgentExecResult:
        sub = argv[1]
        if sub == "kdump-status":
            state["status_reads"] += 1
            idx = min(state["status_reads"] - 1, len(loaded_sequence) - 1)
            body = f"crash_size={crash_size}\ncrash_loaded={loaded_sequence[idx]}\n"
            return AgentExecResult(0, body.encode(), b"")
        if sub == "boot":
            state["reboots"] += 1
            raise libvirt_error(libvirt.VIR_ERR_AGENT_UNRESPONSIVE)
        return AgentExecResult(0, b"BASELINE-ID\n" if state["reboots"] == 0 else b"FRESH-ID\n", b"")

    return handler


def test_boot_waits_until_the_capture_kernel_is_armed() -> None:
    state = {"reboots": 0, "status_reads": 0}
    handler = _kdump_handler(crash_size=268435456, loaded_sequence=[0, 0, 1], state=state)

    _boot_install(handler).boot(uuid4())

    assert state["status_reads"] >= 3, "boot returned before the capture kernel was loaded"


def test_boot_times_out_when_the_capture_kernel_never_arms() -> None:
    state = {"reboots": 0, "status_reads": 0}
    handler = _kdump_handler(crash_size=268435456, loaded_sequence=[0], state=state)

    with pytest.raises(CategorizedError) as excinfo:
        _boot_install(handler, boot_timeout_s=600.0).boot(uuid4())

    assert excinfo.value.category is ErrorCategory.BOOT_TIMEOUT
    assert "never armed" in str(excinfo.value)


def test_a_silent_agent_is_not_reported_as_an_unarmed_capture_kernel() -> None:
    """The timeout must name what was observed, not assume the reservation it never read.

    If the agent stops answering for the whole arming window, nothing about kdump was
    determined — the guest may reserve no crashkernel at all. Reporting "reserved but never
    armed" would point the operator at kdump.service for what is really a dead guest agent.
    """
    state = {"reboots": 0, "status_reads": 0}

    def handler(argv: list[str]) -> AgentExecResult:
        sub = argv[1]
        if sub == "kdump-status":
            state["status_reads"] += 1
            raise libvirt_error(libvirt.VIR_ERR_AGENT_UNRESPONSIVE)
        if sub == "boot":
            state["reboots"] += 1
            raise libvirt_error(libvirt.VIR_ERR_AGENT_UNRESPONSIVE)
        return AgentExecResult(0, b"BASELINE-ID\n" if state["reboots"] == 0 else b"FRESH-ID\n", b"")

    with pytest.raises(CategorizedError) as excinfo:
        _boot_install(handler, boot_timeout_s=600.0).boot(uuid4())

    assert excinfo.value.category is ErrorCategory.BOOT_TIMEOUT
    assert "never armed" not in str(excinfo.value), "claimed a reservation it never observed"
    assert "could not be determined" in str(excinfo.value)
    assert "kexec_crash_loaded" not in excinfo.value.details


def test_boot_skips_the_kdump_gate_without_a_crashkernel_reservation() -> None:
    # No reservation => not a kdump System; the non-kdump path must not pay the arming wait.
    state = {"reboots": 0, "status_reads": 0}
    handler = _kdump_handler(crash_size=0, loaded_sequence=[0], state=state)

    _boot_install(handler).boot(uuid4())

    assert state["status_reads"] == 1, "should decide from one status read and move on"


# --- _parse_kdump_status (#1610) -------------------------------------------------------------
#
# The parser decides whether the arming gate runs at all: `None` means "cannot determine" and
# the caller skips the gate entirely. A malformed reply therefore disables a safety check
# silently, so the shapes that produce `None` are worth pinning explicitly.

_parse = RemoteLibvirtInstall._parse_kdump_status  # noqa: SLF001 - pinning the parse contract


def test_parse_kdump_status_reads_a_well_formed_reply() -> None:
    assert _parse(b"crash_size=268435456\ncrash_loaded=1\n") == (268435456, 1)


def test_parse_kdump_status_tolerates_surrounding_whitespace() -> None:
    assert _parse(b"  crash_size = 268435456  \n\tcrash_loaded =0\n") == (268435456, 0)


def test_parse_kdump_status_ignores_unrelated_lines() -> None:
    body = b"kdive helper v3\ncrash_size=1024\nnote: whatever\ncrash_loaded=0\n"
    assert _parse(body) == (1024, 0)


def test_a_non_numeric_value_cannot_determine_the_status() -> None:
    # Skipping the gate on this is deliberate, but it must be the `None` path, not a crash
    # and not a bogus number that would let an unarmed guest through as armed.
    assert _parse(b"crash_size=abc\ncrash_loaded=1\n") is None


def test_a_missing_field_cannot_determine_the_status() -> None:
    assert _parse(b"crash_size=268435456\n") is None
    assert _parse(b"crash_loaded=1\n") is None


def test_an_empty_reply_cannot_determine_the_status() -> None:
    assert _parse(b"") is None


def test_undecodable_bytes_cannot_determine_the_status() -> None:
    # errors="replace" must keep this a parse miss rather than a UnicodeDecodeError escaping
    # into the boot path.
    assert _parse(b"\xff\xfe crash_size=\xff\n") is None


def test_a_zero_reservation_parses_rather_than_failing() -> None:
    # crash_size=0 is the "not a kdump System" signal; it must reach the caller as a value.
    assert _parse(b"crash_size=0\ncrash_loaded=0\n") == (0, 0)
