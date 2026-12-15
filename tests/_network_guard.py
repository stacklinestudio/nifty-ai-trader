"""Phase 2 Piece 15: hard network guard for the knowledge-research tests.

Running a test file on its own imports main.py first in some modules,
which loads .env.local -- real Anthropic/Discord/Telegram credentials
can then land in Settings defaults (the failure mode fixed in 6ced86e).
Every test module that imports `block_real_network` gets this autouse
fixture: any attempt to open an HTTP request or a raw socket connection
fails the test immediately, so no test can reach api.anthropic.com,
Discord, or Telegram even by accident.
"""

from __future__ import annotations

import socket

import pytest
import requests


class RealNetworkCallAttempted(AssertionError):
    pass


@pytest.fixture(autouse=True)
def block_real_network(monkeypatch):
    attempts: list[str] = []

    def _blocked_request(self, method, url, *args, **kwargs):
        attempts.append(f"{method} {url}")
        raise RealNetworkCallAttempted(f"test attempted a real HTTP call: {method} {url}")

    real_connect = socket.socket.connect

    def _blocked_connect(self, address, *args, **kwargs):
        # The ONE exemption: monitoring/live_status_server.py's local-IP
        # lookup -- a UDP connect() to a non-routable address, which sends
        # no packets (it only asks the OS for a route). Every TCP connect
        # (all HTTP: Anthropic, Discord, Telegram, Kite) stays blocked.
        if self.type == socket.SOCK_DGRAM and address == ("10.255.255.255", 1):
            return real_connect(self, address, *args, **kwargs)
        attempts.append(f"socket {address}")
        raise RealNetworkCallAttempted(f"test attempted a real socket connection: {address}")

    monkeypatch.setattr(requests.sessions.Session, "request", _blocked_request)
    monkeypatch.setattr(socket.socket, "connect", _blocked_connect)
    yield attempts
    # Production code often swallows notifier/provider exceptions, so a
    # blocked attempt could otherwise pass silently -- fail at teardown.
    assert attempts == [], f"test attempted real network access: {attempts}"


_LOOPBACK = ("127.0.0.1", "::1", "localhost")


@pytest.fixture(autouse=True)
def block_external_network_allow_loopback(monkeypatch):
    """Phase 2 Piece 20: the same hard guard for test modules that run the
    REAL dashboard server (and a real browser) over loopback. Loopback TCP is
    allowed -- the test's own server and Playwright's own driver plumbing --
    and every non-loopback connection (Kite, Anthropic, Discord, Telegram)
    is blocked and fails the test at teardown, exactly like
    `block_real_network`. Import ONE of the two fixtures per test module."""
    attempts: list[str] = []

    def _blocked_request(self, method, url, *args, **kwargs):
        from urllib.parse import urlsplit

        host = urlsplit(url).hostname
        if host in _LOOPBACK:
            return _real_request(self, method, url, *args, **kwargs)
        attempts.append(f"{method} {url}")
        raise RealNetworkCallAttempted(f"test attempted a real HTTP call: {method} {url}")

    _real_request = requests.sessions.Session.request
    real_connect = socket.socket.connect

    def _guarded_connect(self, address, *args, **kwargs):
        if isinstance(address, tuple) and (address[0] in _LOOPBACK or address == ("10.255.255.255", 1)):
            return real_connect(self, address, *args, **kwargs)
        attempts.append(f"socket {address}")
        raise RealNetworkCallAttempted(f"test attempted a real socket connection: {address}")

    monkeypatch.setattr(requests.sessions.Session, "request", _blocked_request)
    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    yield attempts
    assert attempts == [], f"test attempted real network access: {attempts}"
