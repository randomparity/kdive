"""Provider-side pipe and deadline bounds for a single local debug SSH attempt (ADR-0870)."""

import io
import os
import select
import selectors
import subprocess  # noqa: S404 - fixed SSH argv, without a shell  # nosec B404
import time

from kdive.domain.errors import CategorizedError, ErrorCategory


def _capture(
    proc: subprocess.Popen[bytes],
    *,
    input_bytes: bytes | None,
    timeout: float,
    max_output_bytes: int,
) -> subprocess.CompletedProcess[bytes]:
    deadline = time.monotonic() + timeout
    remaining = max_output_bytes
    pending = memoryview(input_bytes or b"")
    stdout, stderr = io.BytesIO(), io.BytesIO()
    assert proc.stdout is not None and proc.stderr is not None
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ, stdout)
        selector.register(proc.stderr, selectors.EVENT_READ, stderr)
        if proc.stdin is not None:
            if pending:
                selector.register(proc.stdin, selectors.EVENT_WRITE)
            else:
                proc.stdin.close()
        while selector.get_map():
            wait = deadline - time.monotonic()
            if wait <= 0 or not (events := selector.select(wait)):
                raise subprocess.TimeoutExpired(proc.args, timeout)
            for key, event in events:
                if event == selectors.EVENT_WRITE:
                    assert proc.stdin is not None
                    try:
                        count = os.write(key.fd, pending[: select.PIPE_BUF])
                    except BrokenPipeError:
                        # SSH can reject the connection before consuming any script.
                        count = len(pending)
                    pending = pending[count:]
                    if not pending:
                        selector.unregister(key.fd)
                        proc.stdin.close()
                    continue
                chunk = os.read(key.fd, min(65536, remaining + 1))
                if len(chunk) > remaining:
                    raise CategorizedError(
                        "Local debug SSH output exceeded the capture limit. Check any guest "
                        "changes before retrying with smaller output.",
                        category=ErrorCategory.INFRASTRUCTURE_FAILURE,
                        details={
                            "reason": "helper_output_too_large",
                            "max_output_bytes": max_output_bytes,
                        },
                    )
                if chunk:
                    key.data.write(chunk)
                    remaining -= len(chunk)
                else:
                    selector.unregister(key.fd)
    code = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
    return subprocess.CompletedProcess(proc.args, code, stdout.getvalue(), stderr.getvalue())


def run_bounded_ssh(
    argv: list[str], *, timeout: float, max_output_bytes: int, input_bytes: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    """Collect stdout and stderr under one raw-byte budget for an SSH attempt."""
    with subprocess.Popen(  # noqa: S603 - argv is a fixed provider-owned invocation  # nosec B603
        argv,
        stdin=subprocess.PIPE if input_bytes is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    ) as proc:
        try:
            return _capture(
                proc, input_bytes=input_bytes, timeout=timeout, max_output_bytes=max_output_bytes
            )
        except BaseException:
            proc.kill()
            raise  # Popen.__exit__ closes the pipes and waits for the child.
