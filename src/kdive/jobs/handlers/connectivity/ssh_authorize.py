"""Worker handler: append an agent public key to a guest's root authorized_keys (ADR-0271).

The worker loads the System's per-System SSH bootstrap private key (ADR-0289, #963) and can
root-SSH that guest over its SSH forward (ADR-0218). This handler uses that identity to
append the agent's validated public key to ``/root/.ssh/authorized_keys`` — a flock-serialized,
idempotent append — so the agent can then SSH in with its own private key. KDIVE never holds the
agent's private key.
"""

from __future__ import annotations

import subprocess  # noqa: S404 - ssh uses fixed argv, no shell  # nosec B404
from collections.abc import Callable
from uuid import UUID

from psycopg import AsyncConnection

from kdive.db.repositories import SYSTEMS
from kdive.domain.capacity.state import SystemState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import System
from kdive.domain.operations.jobs import Job
from kdive.jobs.context import invocation_from_job
from kdive.jobs.handlers.connectivity.ssh_reachable import ProbeFn, ReachResult, _real_probe
from kdive.jobs.payloads import AuthorizeSshKeyPayload, load_payload
from kdive.providers.core.resolver import ProviderResolver
from kdive.providers.shared.console_evidence import redacted_console_tail
from kdive.providers.shared.ssh_connect_retry import (
    SshFailureReason,
    SshRetryPolicy,
    run_ssh_with_retry,
    ssh_failure_details,
)
from kdive.security.secrets.secret_registry import SecretRegistry
from kdive.security.secrets.system_bootstrap_key import (
    load_system_bootstrap_private_key,
    materialized_private_key,
)
from kdive.services.effects import require_free

type SshExec = Callable[[list[str], str], None]

_SSH_USER = "root"
_SSH_CONNECT_TIMEOUT_S = 10
_SSH_RUN_TIMEOUT_S = 30
AUTHORIZE_PREFLIGHT_DEADLINE_S = 30.0
_LOCK = "/root/.ssh/.kdive-authz.lock"
# A freshly-`ready` System's guest sshd may not be accepting yet (readiness is the boot marker,
# ~46 ms before sshd binds — ADR-0289 live proof), so the first authorize SSH is refused. Retry
# connection-level failures over this window; auth/host-key errors still fail fast.
_AUTHORIZE_SSH_RETRY = SshRetryPolicy()

# The reachability pre-flight (ADR-0305, #1012) maps the probe's fixed unreachable verdicts onto the
# shared #1008 reason vocabulary so a fast-fail names *why* in the same terms as the append path.
# The remote append script (ADR-0271). The key is **never** in this string: `ssh host CMD` joins
# any post-host argv into one string the remote login shell re-parses, so an argv-positioned key
# would not be isolated. Instead the worker pipes the validated key on the SSH session's stdin and
# the script reads it with `key=$(cat)` — there is no command-string position for the key to break
# out of. `umask 077` makes ~/.ssh 0700 and a freshly created authorized_keys 0600; `flock` on a
# dedicated FD serializes concurrent authorize jobs so the read-modify-write cannot interleave;
# `grep -qxF` keeps the append idempotent (re-authorizing the same key is a no-op).
_REMOTE_SCRIPT = (
    "set -e\n"
    "umask 077\n"
    "mkdir -p /root/.ssh\n"
    "key=$(cat)\n"
    f"exec 9>{_LOCK}\n"
    "flock -w 5 9\n"
    "touch /root/.ssh/authorized_keys\n"
    'grep -qxF "$key" /root/.ssh/authorized_keys '
    "|| printf '%s\\n' \"$key\" >> /root/.ssh/authorized_keys\n"
)


async def _real_authorize_probe(host: str, port: int) -> ReachResult:
    """Probe within the authorize flow's longer supported-guest startup window (ADR-0672)."""
    return await _real_probe(host, port, deadline_s=AUTHORIZE_PREFLIGHT_DEADLINE_S)


def build_authorize_argv(host: str, port: int, key_path: str) -> list[str]:
    """Build the fixed SSH argv that runs the append script (key arrives on stdin).

    ``host`` is the recorded SSH endpoint host: ``127.0.0.1`` for local-libvirt's loopback
    forward, or the operator-ACL'd ``ssh_addr`` for a remote-libvirt System (ADR-0291). The
    remote path is unspoofable-loopback no longer, so ``StrictHostKeyChecking=no`` is an accepted,
    ACL-mitigated risk (ADR-0291); host-key pinning is a named future hardening.
    """
    return [
        "ssh",
        "-i",
        key_path,
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        f"ConnectTimeout={_SSH_CONNECT_TIMEOUT_S}",
        "-p",
        str(port),
        f"{_SSH_USER}@{host}",
        # Exactly one post-host argument: ssh sends it verbatim; the remote login shell runs it as a
        # single `-c` script. Adding more argv here would be space-joined and re-parsed remotely.
        _REMOTE_SCRIPT,
    ]


def _raise_on_authorize_failure(proc: subprocess.CompletedProcess[str]) -> None:
    """Raise a diagnosable ``TRANSPORT_FAILURE`` when the authorize ssh exited non-zero (#1008).

    Classifies ssh's stderr into a closed reason vocabulary and attaches a length-capped,
    downstream-redacted stderr tail so ``jobs.wait`` reports *why* it failed, not just
    exit ``255``. Split out from :func:`_real_ssh_exec` (whose ssh subprocess is ``live_vm``-only)
    so the classify-and-raise path is unit-tested.
    """
    if proc.returncode != 0:
        raise CategorizedError(
            "ssh authorize-key command failed in the guest",
            category=ErrorCategory.TRANSPORT_FAILURE,
            details=ssh_failure_details(proc.returncode, proc.stderr),
        )


def _real_ssh_exec(argv: list[str], key: str) -> None:  # pragma: no cover - live_vm
    def run_once() -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(  # noqa: S603 - fixed argv; key via stdin  # nosec B603
                argv,
                input=key,
                text=True,
                timeout=_SSH_RUN_TIMEOUT_S,
                check=False,
                capture_output=True,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise CategorizedError(
                "ssh to the guest to authorize the key timed out or could not launch",
                category=ErrorCategory.TRANSPORT_FAILURE,
            ) from exc

    _raise_on_authorize_failure(run_ssh_with_retry(run_once, policy=_AUTHORIZE_SSH_RETRY))


async def _preflight_reachable(probe: ProbeFn, host: str, port: int) -> None:
    """Fast-fail before the append retry when the guest SSH endpoint is unreachable (ADR-0305).

    Reuses the ``check_ssh_reachable`` banner probe (ADR-0298, #972) as an authoritative pre-flight:
    the authorize flow gives it a 30-second monotonic deadline (ADR-0672), so a still-unreachable
    verdict is definitive for this job rather than an ordinary supported-guest startup race. The
    raised error is ``terminal`` so the worker dead-letters it instead of requeuing — a doomed
    authorize must not re-run the append window once per attempt (the observed ~230 s overrun was
    ``max_attempts`` requeues, each burning the ~90 s in-handler window; #1012). The ``reason``
    comes from the shared #1008 vocabulary.
    """
    result = await probe(host, port)
    if result.reachable:
        return
    raise CategorizedError(
        "guest SSH endpoint is unreachable; not attempting the authorized-keys append",
        category=ErrorCategory.TRANSPORT_FAILURE,
        details={"reason": _preflight_reason(result), "detail": result.detail},
        terminal=True,
    )


def _preflight_reason(result: ReachResult) -> SshFailureReason:
    failed_layer = result.failed_layer
    if failed_layer == "tcp_connect":
        return "unreachable"
    if failed_layer == "ssh_banner":
        return "banner_timeout"
    raise CategorizedError(
        "reachability pre-flight reported unreachable without a failed layer",
        category=ErrorCategory.TRANSPORT_FAILURE,
        details={"reason": "unreachable"},
        terminal=True,
    )


async def _attach_console_tail(
    exc: CategorizedError, system_id: UUID, secret_registry: SecretRegistry
) -> None:
    """Enrich a guest transport failure with a bounded, redacted console tail (ADR-0306).

    Only a ``TRANSPORT_FAILURE`` gets the tail: a ``CONFIGURATION_ERROR`` (e.g. no bootstrap key) is
    not a "what was the guest doing" question. Best-effort — :func:`redacted_console_tail` never
    raises, so a missing or unreadable console cannot mask the transport failure. The tail rides
    ``CategorizedError.details`` as ``console_tail``, which the worker's ``_failure_context``
    projects into ``failure_detail_console_tail`` on ``jobs.wait`` (beside #1008's
    ``reason``/``stderr_tail``).
    """
    if exc.category is not ErrorCategory.TRANSPORT_FAILURE:
        return
    tail = await redacted_console_tail(system_id, secret_registry)
    if tail is not None:
        exc.details["console_tail"] = tail


async def _system_for_authorization(
    conn: AsyncConnection, system_id: UUID, *, require_ready: bool
) -> System:
    """Load the operation identity; carried ports also require a live READY System."""
    system = await SYSTEMS.get(conn, system_id)
    if require_ready and (system is None or system.state is not SystemState.READY):
        raise CategorizedError(
            "system is no longer ready; cannot authorize a key over its reported SSH forward",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"reason": "system_not_ready"},
        )
    if system is None:
        raise CategorizedError(
            f"system {system_id} was not found",
            category=ErrorCategory.NOT_FOUND,
            details={"object_kind": "system", "object_id": str(system_id)},
        )
    return system


async def authorize_ssh_key_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
    secret_registry: SecretRegistry,
    ssh_exec: SshExec = _real_ssh_exec,
    probe: ProbeFn = _real_authorize_probe,
) -> str | None:
    """Append the agent public key to the guest root authorized_keys over the bootstrap-key SSH.

    Pre-flights the recorded SSH endpoint with the reachability probe (ADR-0305, #1012) before the
    long append retry: an unreachable guest fails in seconds with a named reason instead of a
    multi-minute ``running``. On a guest ``TRANSPORT_FAILURE`` — the pre-flight fast-fail or the
    append itself — attaches a bounded, redacted console tail so "did sshd start?" is answerable
    from the failed job alone (ADR-0306). An authority-owned System's job, local or remote,
    carries the port the server resolved, because the worker role is refused the authority binding
    (ADR-0811, ADR-0815).

    Raises:
        CategorizedError: ``CONFIGURATION_ERROR`` ``reason="system_not_ready"`` when a job carrying
            a port meets a System that left ``ready``; ``reason="ssh_not_provisioned"`` when the
            System has no recorded SSH forward, or when it has no bootstrap key; the provider's own
            ``reason="system_domain_not_found"`` propagates unchanged when the System has no
            libvirt domain on the worker's connection, which is a different fault with a different
            fix (ADR-0658). The worker prefixes detail keys, so a client reads these as
            ``failure_detail_reason``. ``TRANSPORT_FAILURE`` when the guest sshd is unreachable (a
            terminal fast-fail from the pre-flight) or the append itself fails.
    """
    payload = load_payload(job, AuthorizeSshKeyPayload)
    system_id = UUID(payload.system_id)
    system = await _system_for_authorization(
        conn, system_id, require_ready=payload.ssh_forward_port is not None
    )
    await require_free(conn, system_id)
    binding = await resolver.binding_for_system(
        conn, system_id, invocation=invocation_from_job(job)
    )
    endpoint = binding.runtime.connector.recorded_ssh_endpoint(
        binding.runtime.system_handle(system.id, system.domain_name),
        ssh_forward_port=payload.ssh_forward_port,
    )
    if endpoint is None:
        # The local-libvirt forward is always rendered now (ADR-0281, #937); a None endpoint means
        # the System's provider exposes no SSH forward (a defensive guard for a remote instance
        # without SSH parity or fault-inject — the server tool already rejects before enqueue).
        raise CategorizedError(
            "This System's provider exposes no SSH forward; a remote-libvirt instance needs "
            "ssh_addr and ssh_range for direct SSH",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"reason": "ssh_not_provisioned"},
        )
    host, port = endpoint
    try:
        await _preflight_reachable(probe, host, port)
        private_key = await load_system_bootstrap_private_key(
            conn, system_id, secret_registry=secret_registry
        )
        with materialized_private_key(private_key) as key_path:
            ssh_exec(build_authorize_argv(host, port, str(key_path)), payload.public_key)
    except CategorizedError as exc:
        await _attach_console_tail(exc, system_id, secret_registry)
        raise
    return None
