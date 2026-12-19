"""Live proof of ``LocalLibvirtTrafficCapture`` against a real KVM domain (#1258, ADR-0385).

``live_vm``-gated (throwaway family, #1290): the operator points ``KDIVE_LIVE_VM_ROOTFS`` at a
bootable qcow2 (any kdive-ready rootfs works — the guest need not finish booting, only the QEMU
process must run so its SLIRP netdev exists). The shared ``boot_throwaway_domain`` harness
(``kdive.testing.live_vm``) owns the overlay, the connect + short-``XDG`` session handling, and the
guaranteed teardown; it renders the SSH-forward netdev when given ``ssh_hostfwd_port`` (the same
``kdivessh`` netdev real provisioning uses). Skips cleanly without the env or libvirt.

Exercises the real QEMU ``filter-dump`` QMP path the worker handler drives: attach a filter-dump on
the SSH-forward netdev, generate packets by connecting to the host-forwarded port (SLIRP injects the
forwarded connection onto that netdev), detach, and assert the on-disk pcap is a valid libpcap file
with at least one captured record. The MCP admission, egress, and store transitions are unit-tested
separately; this proves the provider mechanic against a real hypervisor.

Requires ``qemu:///session`` (``session_required=True``) so the QEMU process runs as the invoking
user and the pcap is readable without the ADR-0223 root-readback wall (that wall is unit-tested via
``read_pcap_bytes``); the gate fails loud if ``KDIVE_LIBVIRT_URI`` would move it to system mode.
"""

from __future__ import annotations

import contextlib
import json
import multiprocessing
import os
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Protocol

import pytest

from kdive.testing.live_vm import boot_throwaway_domain
from tests.live_vm import require_live_vm_throwaway, require_native_guest_arch


class _Event(Protocol):
    def set(self) -> None: ...
    def wait(self, timeout: float | None = None) -> bool: ...


class _Process(Protocol):
    def start(self) -> None: ...
    def terminate(self) -> None: ...
    def join(self, timeout: float | None = None) -> None: ...
    def is_alive(self) -> bool: ...


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _domain_private_dir(uri: str, name: str) -> Path:
    """The running domain's private libvirt directory.

    On an AppArmor host the per-domain profile lets QEMU write only a few named paths (ADR-0879);
    this directory is the one that holds test scratch files. Session libvirt keeps it under the
    daemon's config home: the dedicated daemon's ``~/.config`` or, for a daemon this process
    autostarted, the redirected ``XDG_CONFIG_HOME``.
    """
    import libvirt  # noqa: PLC0415  # operator-provided

    connection = libvirt.open(uri)
    try:
        domain_id = connection.lookupByName(name).ID()
    finally:
        connection.close()
    homes = {
        Path.home() / ".config",
        Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")),
    }
    matches = [
        match
        for home in sorted(homes)
        for match in (home / "libvirt/qemu/lib").glob(f"domain-{domain_id}-*")
    ]
    assert len(matches) == 1, f"no single private directory for domain {domain_id}: {matches}"
    return matches[0]


def _submit_blocked_nbd_add(
    uri: str,
    domain_name: str,
    qom_id: str,
    socket_path: str,
    submitted: _Event,
) -> None:
    """Submit a QMP block-node mutation that waits for an NBD handshake."""
    import libvirt  # noqa: PLC0415
    import libvirt_qemu  # noqa: PLC0415

    connection = libvirt.open(uri)
    try:
        domain = connection.lookupByName(domain_name)
        command = {
            "execute": "blockdev-add",
            "arguments": {
                "driver": "nbd",
                "node-name": qom_id,
                "server": {"type": "unix", "path": socket_path},
            },
        }
        submitted.set()
        libvirt_qemu.qemuMonitorCommand(domain, json.dumps(command), 0)
    finally:
        connection.close()


@pytest.mark.live_vm
@pytest.mark.live_vm_throwaway
def test_live_vm_traffic_capture_filter_dump() -> None:  # pragma: no cover - live_vm
    contract = require_live_vm_throwaway("qemu:///session", session_required=True)
    arch = require_native_guest_arch()
    try:
        import libvirt  # noqa: PLC0415  # operator-provided
        import libvirt_qemu  # noqa: PLC0415  # operator-provided (QEMU-specific binding)
    except ImportError:
        pytest.skip("libvirt-python / libvirt_qemu unavailable")

    from kdive.artifacts.formats.pcap import count_pcap_packets  # noqa: PLC0415
    from kdive.providers.local_libvirt.lifecycle.traffic_capture import (  # noqa: PLC0415
        LocalLibvirtTrafficCapture,
    )
    from kdive.providers.local_libvirt.lifecycle.xml import (  # noqa: PLC0415
        SYSTEM_SSH_NETDEV_ID,
    )

    name = f"kdive-cap-live-{uuid.uuid4().hex[:12]}"
    port = _free_port()
    qom_id = f"kdive-dump-{name}"
    pcap_file: Path | None = None
    capturer = LocalLibvirtTrafficCapture(
        connect=lambda: libvirt.open(contract.libvirt_uri), monitor=libvirt_qemu.qemuMonitorCommand
    )
    try:
        with boot_throwaway_domain(
            contract.rootfs,
            arch=arch,
            name=name,
            mode=contract.libvirt_uri,
            ssh_hostfwd_port=port,
            ssh_netdev_id=SYSTEM_SSH_NETDEV_ID,  # match the netdev the filter-dump targets
            wait_for="active",
            settle_s=2.0,
        ):
            pcap_file = _domain_private_dir(contract.libvirt_uri, name) / f"{name}.pcap"
            capturer.attach(name, qom_id=qom_id, dest_path=str(pcap_file), snaplen=128)
            # Generate traffic on the SSH-forward netdev: each connect makes SLIRP inject packets
            # toward the guest, which the filter-dump captures regardless of a guest-side listener.
            for _ in range(8):
                with (
                    contextlib.suppress(OSError),
                    socket.create_connection(("127.0.0.1", port), timeout=1) as sock,
                ):
                    sock.sendall(b"kdive-capture-probe\n")
                time.sleep(0.2)
            capturer.detach(name, qom_id=qom_id)

            data = pcap_file.read_bytes()
            assert count_pcap_packets(data) > 0, "filter-dump captured no packets"
    finally:
        if pcap_file is not None:
            pcap_file.unlink(missing_ok=True)


@pytest.mark.live_vm
@pytest.mark.live_vm_throwaway
def test_local_capture_waits_for_accepted_monitor_mutation() -> None:  # pragma: no cover
    """A fresh absence query cannot pass an accepted NBD-handshake-blocked QMP mutation."""
    contract = require_live_vm_throwaway("qemu:///session", session_required=True)
    arch = require_native_guest_arch()
    try:
        import libvirt  # noqa: PLC0415  # operator-provided
        import libvirt_qemu  # noqa: PLC0415  # operator-provided
    except ImportError:
        pytest.skip("libvirt-python / libvirt_qemu unavailable")

    from kdive.providers.local_libvirt.lifecycle.capture_operation import (  # noqa: PLC0415
        LocalLibvirtCaptureQuiescence,
    )
    from kdive.providers.local_libvirt.lifecycle.xml import (  # noqa: PLC0415
        SYSTEM_SSH_NETDEV_ID,
    )

    name = f"kdive-order-live-{uuid.uuid4().hex[:12]}"
    qom_id = f"kdive-delay-{uuid.uuid4().hex[:12]}"
    resource_id = uuid.uuid4()
    socket_path: Path | None = None
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    process_context = multiprocessing.get_context("spawn")
    submitted = process_context.Event()
    client: _Process | None = None
    peer: socket.socket | None = None
    try:
        with boot_throwaway_domain(
            contract.rootfs,
            arch=arch,
            name=name,
            mode=contract.libvirt_uri,
            ssh_hostfwd_port=_free_port(),
            ssh_netdev_id=SYSTEM_SSH_NETDEV_ID,
            wait_for="active",
            settle_s=2.0,
        ):
            socket_path = _domain_private_dir(contract.libvirt_uri, name) / "nbd.sock"
            listener.bind(str(socket_path))
            listener.listen(1)
            listener.settimeout(5)
            client = process_context.Process(
                target=_submit_blocked_nbd_add,
                args=(
                    contract.libvirt_uri,
                    name,
                    qom_id,
                    str(socket_path),
                    submitted,
                ),
            )
            client.start()
            assert submitted.wait(timeout=5), "monitor mutation was not submitted"
            peer, _address = listener.accept()
            assert client.is_alive(), "accepted mutation returned before NBD handshake"

            probe = LocalLibvirtCaptureQuiescence(
                resource_id=resource_id,
                connect=lambda: libvirt.open(contract.libvirt_uri),
                monitor=libvirt_qemu.qemuMonitorCommand,
            )
            finished = threading.Event()
            failures: list[BaseException] = []

            def observe() -> None:
                try:
                    probe.prove_absent(resource_id, name, qom_id)
                except BaseException as error:
                    failures.append(error)
                finally:
                    finished.set()

            observer = threading.Thread(target=observe)
            observer.start()
            assert not finished.wait(timeout=0.2), "fresh monitor query acknowledged too early"
            client.terminate()
            client.join(timeout=5)
            assert not client.is_alive()
            peer.close()
            peer = None
            observer.join(timeout=5)
            assert finished.is_set(), "fresh query did not cross the released NBD mutation"
            assert failures == []
    finally:
        if client is not None and client.is_alive():
            client.terminate()
            client.join(timeout=5)
        if peer is not None:
            peer.close()
        listener.close()
        if socket_path is not None:
            socket_path.unlink(missing_ok=True)
