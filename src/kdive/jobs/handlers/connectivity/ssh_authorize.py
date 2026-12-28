"""Worker handler: append an agent public key to a guest's root authorized_keys (ADR-0271).

The worker loads the System's per-System SSH bootstrap private key (ADR-0289, #963) and can
root-SSH that guest over its SSH forward (ADR-0218). This handler uses that identity to add the
agent's validated public key to ``/root/.ssh/authorized_keys``, so the agent can then SSH in with
its own private key. KDIVE never holds the agent's private key.

The SSH call is a recorded change (#3941), but one that ends with its worker: a repeat leaves the
key in the file once, and the connection reaches only the guest that accepted it (ADR 0902).
"""

from __future__ import annotations

import asyncio
import functools
import subprocess  # noqa: S404 - ssh uses fixed argv, no shell  # nosec B404
from collections.abc import Callable
from uuid import UUID

from psycopg import AsyncConnection
from pydantic import SecretStr

from kdive.db.repositories import SYSTEMS
from kdive.domain.capacity.state import SystemState
from kdive.domain.errors import CategorizedError, ErrorCategory
from kdive.domain.lifecycle.records import System
from kdive.domain.operations.jobs import Job
from kdive.jobs.context import invocation_from_job
from kdive.jobs.failures import describe_failure
from kdive.jobs.handlers.change_guard import require_proved
from kdive.jobs.handlers.connectivity.ssh_reachable import ProbeFn, ReachResult, _real_probe
from kdive.jobs.handlers.recorded import complete_job, fail_job, save_end
from kdive.jobs.models import Finalized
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
from kdive.services.effects import (
    EffectOperation,
    EffectResult,
    before_call,
    begin,
    current_guest,
    last_change_of_request,
    require_free,
)
from kdive.services.runs.guest_kernel import guest_unknown
from kdive.services.systems.reclaim import guest_is_leaving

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
# The remote script (ADR-0271). The key is **never** in this string: `ssh host CMD` joins any
# post-host argv into one string the remote login shell re-parses, so an argv-positioned key would
# not be isolated. Instead the worker pipes the validated key on the SSH session's stdin, where it
# cannot break out of a command. `read` fails unless the whole line arrived, so a connection that is
# lost early adds nothing.
# The lock serializes concurrent scripts. The new file replaces the old one in one step, so a script
# that is cut off at any point leaves the old file whole; `cp -a` keeps its owner, mode and label.
# The last line reads the key back, whether this script added it or an earlier one did.
_REMOTE_SCRIPT = (
    "set -e\n"
    "umask 077\n"
    "mkdir -p /root/.ssh\n"
    "IFS= read -r key\n"
    f"exec 9>{_LOCK}\n"
    "flock -w 5 9\n"
    "file=$(readlink -f /root/.ssh/authorized_keys)\n"
    'if ! grep -qxF -- "$key" "$file" 2>/dev/null; then\n'
    '  new="$file.kdive-new"\n'
    '  rm -f "$new"\n'
    '  if [ -e "$file" ]; then cp -a "$file" "$new"; else : >"$new"; fi\n'
    '  if [ -n "$(tail -c 1 "$new")" ]; then echo >>"$new"; fi\n'
    '  printf \'%s\\n\' "$key" >>"$new"\n'
    '  sync "$new" || sync\n'
    '  mv -f "$new" "$file"\n'
    '  sync "${file%/*}" || sync\n'
    "fi\n"
    'grep -qxF -- "$key" "$file" || { echo "the key is not in the file" >&2; exit 1; }\n'
)


async def _real_authorize_probe(host: str, port: int) -> ReachResult:
    """Probe within the authorize flow's longer supported-guest startup window (ADR-0672)."""
    return await _real_probe(host, port, deadline_s=AUTHORIZE_PREFLIGHT_DEADLINE_S)


def build_authorize_argv(host: str, port: int, key_path: str) -> list[str]:
    """Build the fixed SSH argv that runs the remote script (key arrives on stdin).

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
    exit ``255``.
    """
    if proc.returncode != 0:
        raise CategorizedError(
            "ssh authorize-key command failed in the guest",
            category=ErrorCategory.TRANSPORT_FAILURE,
            details=ssh_failure_details(proc.returncode, proc.stderr),
        )


def _real_ssh_exec(argv: list[str], key: str) -> None:
    def run_once() -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(  # noqa: S603 - fixed argv; key via stdin  # nosec B603
                argv,
                input=f"{key}\n",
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
    ``CategorizedError.details`` as ``console_tail``, which the worker's ``failure_context``
    projects into ``failure_detail_console_tail`` on ``jobs.wait`` (beside #1008's
    ``reason``/``stderr_tail``).
    """
    if exc.category is not ErrorCategory.TRANSPORT_FAILURE:
        return
    tail = await redacted_console_tail(system_id, secret_registry)
    if tail is not None:
        exc.details["console_tail"] = tail


async def _system_for_authorization(
    conn: AsyncConnection, system_id: UUID, payload: AuthorizeSshKeyPayload
) -> System:
    """Load the System if it is ``ready``, stays, and has the guest that the request was for."""
    system = await SYSTEMS.get(conn, system_id)
    if system is None:
        raise CategorizedError(
            f"system {system_id} was not found",
            category=ErrorCategory.NOT_FOUND,
            details={"object_kind": "system", "object_id": str(system_id)},
        )
    if payload.guest is not None and payload.guest != await current_guest(conn, system_id):
        raise CategorizedError(
            "the guest was replaced after this request, so the key was not added; run "
            "systems.authorize_ssh_key again",
            category=ErrorCategory.CONFLICT,
            details={"reason": "guest_replaced"},
            terminal=True,
        )
    if system.state is not SystemState.READY:
        raise CategorizedError(
            "system is no longer ready; cannot authorize a key in its guest",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"reason": "system_not_ready"},
        )
    # Each call holds the System, so a queue of them would keep a teardown waiting.
    if await guest_is_leaving(conn, system):
        raise CategorizedError(
            "this System is about to be torn down, so the key was not added",
            category=ErrorCategory.CONFIGURATION_ERROR,
            details={"reason": "system_not_ready"},
            terminal=True,
        )
    return system


def _add_key(ssh_exec: SshExec, host: str, port: int, private_key: str, public_key: str) -> None:
    """Make the SSH call, in a thread that owns the temporary private-key file."""
    with materialized_private_key(private_key) as key_path:
        ssh_exec(build_authorize_argv(host, port, str(key_path)), public_key)


async def authorize_ssh_key_handler(
    conn: AsyncConnection,
    job: Job,
    *,
    resolver: ProviderResolver,
    secret_registry: SecretRegistry,
    credential: SecretStr,
    ssh_exec: SshExec = _real_ssh_exec,
    probe: ProbeFn = _real_authorize_probe,
) -> Finalized:
    """Add the agent public key to the guest root authorized_keys over the bootstrap-key SSH.

    Pre-flights the recorded SSH endpoint with the reachability probe (ADR-0305, #1012) before the
    long SSH retry: an unreachable guest fails in seconds with a named reason instead of a
    multi-minute ``running``. On a guest ``TRANSPORT_FAILURE`` — the pre-flight fast-fail or the
    call itself — attaches a bounded, redacted console tail so "did sshd start?" is answerable
    from the failed job alone (ADR-0306). An authority-owned System's job, local or remote,
    carries the port the server resolved, because the worker role is refused the authority binding
    (ADR-0811, ADR-0815).

    The call is recorded before it is made and finished with the job in one transaction. It runs in
    a thread, so the job's heartbeat goes on, and takes at most about 120 seconds.

    Raises:
        CategorizedError: Nothing was changed. ``CONFLICT`` ``reason="guest_replaced"`` when the
            System got another guest after the request; ``CONFIGURATION_ERROR``
            ``reason="system_not_ready"`` when it left ``ready`` or is
            about to be torn down; ``reason="change_result_unknown"`` or
            ``"debugger_result_unknown"`` after another change with an unknown result;
            ``reason="ssh_not_provisioned"`` when it has no recorded SSH forward, or no
            bootstrap key; the provider's own
            ``reason="system_domain_not_found"`` propagates unchanged when the System has no
            libvirt domain on the worker's connection, which is a different fault with a different
            fix (ADR-0658). The worker prefixes detail keys, so a client reads these as
            ``failure_detail_reason``. ``TRANSPORT_FAILURE`` when the guest sshd is unreachable (a
            terminal fast-fail from the pre-flight). A failed call is saved, not raised.
    """
    payload = load_payload(job, AuthorizeSshKeyPayload)
    system_id = UUID(payload.system_id)
    system = await _system_for_authorization(conn, system_id, payload)
    await require_free(conn, system_id)
    complete = functools.partial(complete_job, conn, job, None, credential=credential)
    last = await last_change_of_request(conn, job.id)
    if last is not None and last.result == EffectResult.COMPLETED:
        return await save_end(
            conn, job, system_id, EffectResult.COMPLETED, complete, credential=credential
        )
    binding = await resolver.binding_for_system(
        conn, system_id, invocation=invocation_from_job(job)
    )
    require_proved(binding.kind, job.kind)
    domain_name = binding.runtime.system_handle(system.id, system.domain_name)
    endpoint = binding.runtime.connector.recorded_ssh_endpoint(
        domain_name, ssh_forward_port=payload.ssh_forward_port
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
    except CategorizedError as exc:
        await _attach_console_tail(exc, system_id, secret_registry)
        raise
    private_key = await load_system_bootstrap_private_key(
        conn, system_id, secret_registry=secret_registry
    )
    async with before_call(conn, job, system_id):
        # The guest may have been replaced since the first look, perhaps at the same address.
        await _system_for_authorization(conn, system_id, payload)
        unknown = await guest_unknown(conn, system_id)
        if unknown is not None:
            raise unknown.error()
        change = await begin(
            conn,
            job,
            system_id,
            domain_name,
            EffectOperation.AUTHORIZE_SSH_KEY,
            local_endpoint=None,
            credential=credential,
        )
    try:
        await asyncio.to_thread(_add_key, ssh_exec, host, port, private_key, payload.public_key)
    except Exception as exc:
        if isinstance(exc, CategorizedError):
            await _attach_console_tail(exc, system_id, secret_registry)
        failure = describe_failure(job, exc, secret_registry)
        return await save_end(
            conn,
            job,
            change,
            EffectResult.PARTIAL,
            functools.partial(fail_job, conn, job, failure, credential=credential),
            credential=credential,
            failure=exc,
        )
    return await save_end(
        conn, job, change, EffectResult.COMPLETED, complete, credential=credential
    )
