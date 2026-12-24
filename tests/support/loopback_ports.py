"""Loopback ports for the live tests that boot a guest."""

from __future__ import annotations

import socket


def ephemeral_port_pair() -> tuple[int, int]:
    """Return two distinct loopback ports the OS reported free, for the gdbstub and SSH forward."""
    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as gdb_socket,
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as ssh_socket,
    ):
        gdb_socket.bind(("127.0.0.1", 0))
        ssh_socket.bind(("127.0.0.1", 0))
        gdb_port = int(gdb_socket.getsockname()[1])
        ssh_port = int(ssh_socket.getsockname()[1])
    assert gdb_port != ssh_port
    return gdb_port, ssh_port
