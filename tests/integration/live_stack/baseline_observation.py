"""Read the installed live-script fixture's fixed baseline observation."""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from kdive.mcp.dev_harness import LiveStackClient
from tests.integration.live_stack.fixture.baseline_observer import _RELEASE
from tests.integration.live_stack.spine import ok, scalar
from tests.mcp.json_data import data_mapping

_SHA256 = re.compile("[a-f0-9]{64}")
_HOST_ALIAS = "kdive-proof-fixture"
_KEY_PATHS = ("KDIVE_PROOF_OBSERVER_IDENTITY", "KDIVE_PROOF_OBSERVER_HOST_PUBKEY")


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate fixture observation field")
    return values


def parse_observation(raw: bytes, *, arch: str, upload_release: str) -> dict[str, object]:
    facts = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(facts, dict) or set(facts) != {
        "release",
        "machine",
        "kernel_notes_sha256",
        "upload_release",
        "debug_file",
    }:
        raise ValueError("incomplete fixture observation")
    if not isinstance(facts["release"], str) or not _RELEASE.fullmatch(facts["release"]):
        raise ValueError("invalid running release")
    if facts["machine"] != arch or facts["upload_release"] != upload_release:
        raise ValueError("wrong fixture architecture or upload release")
    if not isinstance(facts["kernel_notes_sha256"], str) or not _SHA256.fullmatch(
        facts["kernel_notes_sha256"]
    ):
        raise ValueError("invalid kernel notes digest")
    file = facts["debug_file"]
    if file is not None and not (
        isinstance(file, dict)
        and set(file) == {"size", "sha256"}
        and type(file["size"]) is int
        and 0 <= file["size"] <= 4 * 1024**3
        and isinstance(file["sha256"], str)
        and _SHA256.fullmatch(file["sha256"])
    ):
        raise ValueError("invalid debug file observation")
    return facts


@dataclass(frozen=True)
class BaselineObserver:
    identity: Path
    host_key: str

    @staticmethod
    def requested() -> bool:
        return any(name in os.environ for name in _KEY_PATHS)

    @classmethod
    def configured(cls) -> BaselineObserver:
        for name in _KEY_PATHS:
            if not os.environ.get(name):
                raise ValueError(
                    f"set {name} to the fixture key path listed in the live-testing runbook"
                )
        identity = Path(os.environ["KDIVE_PROOF_OBSERVER_IDENTITY"]).resolve(strict=True)
        if not identity.is_file() or stat.S_IMODE(identity.stat().st_mode) & 0o077:
            raise ValueError("KDIVE_PROOF_OBSERVER_IDENTITY needs an owner-only regular key file")
        public = Path(os.environ["KDIVE_PROOF_OBSERVER_HOST_PUBKEY"])
        # Only the key, never a host pattern, SSH option, or comment, enters known_hosts.
        descriptor = os.open(public, os.O_RDONLY | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("KDIVE_PROOF_OBSERVER_HOST_PUBKEY needs a regular file")
            parts = os.read(descriptor, 4097).decode("ascii").strip().split()
        finally:
            os.close(descriptor)
        if (
            len(parts) < 2
            or parts[0] != "ssh-ed25519"
            or not re.fullmatch(r"[A-Za-z0-9+/]{68}", parts[1])
        ):
            raise ValueError("KDIVE_PROOF_OBSERVER_HOST_PUBKEY needs an Ed25519 host public key")
        return cls(identity, " ".join(parts[:2]))

    async def read(
        self, op: LiveStackClient, system_id: str, *, arch: str, upload_release: str
    ) -> dict[str, object]:
        response = ok(await scalar(op, "systems.ssh_info", system_id=system_id), "ssh_info")
        ssh = data_mapping(response, "ssh")
        host, port = ssh.get("host"), ssh.get("port")
        if (
            ssh.get("host_scope") != "worker_loopback"
            or ssh.get("jump_host") is not None
            or host != "127.0.0.1"
            or type(port) is not int
            or not 1 <= port <= 65535
        ):
            raise ValueError("fixture observer requires the owned System's worker loopback forward")
        with TemporaryDirectory() as directory:
            known = Path(directory) / "known_hosts"
            known.write_text(f"{_HOST_ALIAS} {self.host_key}\n", encoding="ascii")
            async with asyncio.timeout(300):
                while True:
                    process = await asyncio.create_subprocess_exec(
                        "ssh",
                        "-F",
                        "/dev/null",
                        "-T",
                        "-oBatchMode=yes",
                        "-oPreferredAuthentications=publickey",
                        "-oIdentitiesOnly=yes",
                        "-oIdentityAgent=none",
                        "-oClearAllForwardings=yes",
                        "-oConnectTimeout=5",
                        "-oGlobalKnownHostsFile=/dev/null",
                        "-oStrictHostKeyChecking=yes",
                        f"-oHostKeyAlias={_HOST_ALIAS}",
                        f'-oUserKnownHostsFile="{known}"',
                        "-i",
                        str(self.identity),
                        "-p",
                        str(port),
                        "kdive-observer@127.0.0.1",
                        "kdive-baseline-observe",
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL,
                        limit=1024,
                    )
                    try:
                        assert process.stdout is not None
                        line = await process.stdout.readline()
                        if await process.stdout.read(1):
                            raise ValueError("extra fixture observer output")
                        code = await process.wait()
                    finally:
                        if process.returncode is None:
                            process.kill()
                            await process.communicate()
                    if code == 255 and not line:
                        await asyncio.sleep(2)
                        continue
                    if code or not line.endswith(b"\n"):
                        raise ValueError(f"fixture observation failed (SSH exit {code})")
                    return parse_observation(line, arch=arch, upload_release=upload_release)
