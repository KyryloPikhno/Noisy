"""Shared pytest fixtures and a network guard for the test suite.

The autouse ``block_external_network`` fixture makes sure no test can ever
open a connection to a host other than loopback: unit tests must mock HTTP,
and integration tests may only talk to the local test server.
"""

from __future__ import annotations

import socket

import pytest

_real_connect = socket.socket.connect

_LOOPBACK_NAMES = {"localhost", "ip6-localhost"}


def _is_loopback(host: object) -> bool:
    if not isinstance(host, (str, bytes)):
        return False
    if isinstance(host, bytes):
        host = host.decode("ascii", errors="replace")
    return host in _LOOPBACK_NAMES or host.startswith("127.") or host == "::1"


def _guarded_connect(self: socket.socket, address: object) -> None:
    # AF_UNIX addresses are plain strings/bytes (local by definition);
    # AF_INET/AF_INET6 addresses are tuples whose first item is the host.
    if isinstance(address, tuple):
        host = address[0]
        if not _is_loopback(host):
            raise RuntimeError(f"Test attempted an external network connection to {address!r}")
    return _real_connect(self, address)


@pytest.fixture(autouse=True)
def block_external_network(monkeypatch: pytest.MonkeyPatch):
    """Fails any test that tries to reach a non-loopback address."""
    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
