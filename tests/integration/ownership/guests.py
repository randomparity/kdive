"""Guests that a real worker reaches through a fake ``ssh`` program (#3941).

The program takes the worker's real arguments and input. Like a TCP connection, a call belongs to
the guest that has the address when it connects, and what it started there goes on when the caller
dies. The remote script runs unchanged, on the directory that stands for that guest's ``/root``.
"""

from __future__ import annotations

import asyncio
import socket
import threading
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

OTHER_KEYS = ["ssh-ed25519 AAAAbootstrap kdive", "ssh-rsa AAAAadmin admin@host"]

# The caller waits for the guest's side, which has a session of its own and so outlives it.
_SSH = """#!/bin/bash
base=${0%/bin/ssh}
echo called >>"$base/calls"
while [ -e "$base/block-connect" ]; do sleep 0.02; done
guest=$(readlink -e "$base/address") || { echo "Connection refused" >&2; exit 255; }
script=${!#}
IFS= read -r key || key=
export guest key script=${script//\\/root/$guest}
setsid bash -c '
    base=${guest%/guests/*}
    echo connected >>"$base/connected"
    while [ -e "$base/block-script" ]; do sleep 0.02; done
    printf "%s\\n" "$key" | sh -c "$script"
    status=$?
    echo ended >>"$base/ended"
    while [ -e "$base/block-reply" ]; do sleep 0.02; done
    exit $status
' &
wait $!
"""


@dataclass(frozen=True)
class Guests:
    base: Path
    port: int

    def start(self, name: str) -> None:
        """Start a guest that takes the address from the one before it."""
        keys = self.keys_file(name)
        keys.parent.mkdir(parents=True)
        keys.write_text("\n".join([*OTHER_KEYS, ""]))
        link = self.base / "new-address"
        link.symlink_to(self.base / "guests" / name)
        link.replace(self.base / "address")

    def keys_file(self, name: str) -> Path:
        return self.base / "guests" / name / ".ssh" / "authorized_keys"

    def added(self, name: str) -> list[str]:
        """Return the keys that were added to the guest, whose first keys must still be there."""
        lines = self.keys_file(name).read_text().splitlines()
        assert lines[: len(OTHER_KEYS)] == OTHER_KEYS
        return lines[len(OTHER_KEYS) :]

    def block(self, step: str) -> None:
        """Stop calls before they ``connect``, start the ``script`` or give the ``reply``."""
        (self.base / f"block-{step}").touch()

    def unblock(self, step: str) -> None:
        (self.base / f"block-{step}").unlink()

    def count(self, event: str) -> int:
        """Count the ``calls`` of the program, those ``connected``, and the scripts ``ended``."""
        path = self.base / event
        return len(path.read_text().splitlines()) if path.exists() else 0

    async def wait(self, event: str, count: int = 1) -> None:
        async with asyncio.timeout(30):
            while self.count(event) < count:
                await asyncio.sleep(0.01)


@contextmanager
def _listening() -> Generator[int]:
    """Answer the worker's probe with the banner of an SSH server."""
    with socket.create_server(("127.0.0.1", 0)) as server:

        def answer() -> None:
            while True:
                try:
                    caller, _address = server.accept()
                except OSError:
                    return
                with caller:
                    caller.sendall(b"SSH-2.0-test\r\n")

        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        yield server.getsockname()[1]
        server.shutdown(socket.SHUT_RDWR)
        thread.join(10)


@contextmanager
def reachable_guests(base: Path) -> Generator[Guests]:
    """Offer guests under ``base`` to workers that find its ``bin/ssh`` first on their path."""
    program = base / "bin" / "ssh"
    program.parent.mkdir()
    program.write_text(_SSH)
    program.chmod(0o755)
    with _listening() as port:
        world = Guests(base, port)
        world.start("first")
        yield world
        for step in ("connect", "script", "reply"):
            (base / f"block-{step}").unlink(missing_ok=True)
