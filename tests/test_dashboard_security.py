"""Phase 2 Piece 20: dashboard network exposure and access control.

Loopback is the default bind. LAN binding requires a strong token; without
one the server stays on loopback. When the token gate is active, EVERY
route (pages, all /api/*, static files, unknown paths, path tricks) is
rejected unless the request authenticates. The token never appears in a
response, a redirect URL, a notification URL, or a log line.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import urllib.error
import urllib.request
from contextlib import contextmanager

import pytest

import monitoring.live_status_server as lss
from config import Settings
from monitoring.dashboard_analytics import configured_secrets
from storage.database import Database
from tests._dashboard_fixtures import fixture_gate
from tests._knowledge_fixtures import isolated_settings
from tests._network_guard import block_external_network_allow_loopback  # noqa: F401 - autouse guard

TOKEN = "fixture-dashboard-token-0123456789abcdef"
ROUTES = (
    "/", "/dashboard", "/live", "/api/live-state", "/api/candles", "/api/analytics/command",
    "/api/analytics/trading?limit=5", "/api/analytics/health", "/static/fonts/inter-400.woff2", "/nope",
    "//api/analytics/command", "/api/analytics/../live-state", "/API/LIVE-STATE", "/dashboard?token=wrong-token",
    "/live?token=", "/live/../dashboard",
)


def _settings(tmp_path, **kw) -> Settings:
    settings = isolated_settings(tmp_path, **kw)
    Database(settings.database_path).initialize()
    return settings


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _get(port, path, headers=None):
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers or {})
    try:
        with opener.open(req, timeout=20) as resp:
            return resp.status, resp.read().decode("utf-8", "replace"), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace"), dict(exc.headers or {})


@contextmanager
def _server(settings, monkeypatch, require_auth=True):
    import threading

    import monitoring.system_health_gate as shg

    monkeypatch.setattr(shg, "run_system_health_gate", lambda *a, **k: fixture_gate())
    monkeypatch.setattr(lss, "check_nifty_ltp", lambda *a, **k: {"ltp": None, "detail": "fixture"})
    monkeypatch.setattr(lss, "check_live_intraday_candles", lambda *a, **k: None)
    monkeypatch.setattr(lss, "find_latest_candle_csv", lambda *a, **k: None)
    server = lss.build_live_status_server(Database(settings.database_path), settings, port=0,
                                          require_auth_for_loopback=require_auth)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# --- binding ----------------------------------------------------------------------------


def test_default_settings_bind_loopback_only(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    assert Settings().dashboard_bind_host == "127.0.0.1" and Settings().dashboard_access_token == ""
    with _server(settings, monkeypatch, require_auth=False) as server:
        assert server.server_address[0] == "127.0.0.1"


@pytest.mark.parametrize("token", ["", "q7Zk2", "x" * 23])
def test_lan_binding_without_a_strong_token_falls_back_to_loopback(tmp_path, token, caplog):
    settings = _settings(tmp_path, dashboard_bind_host="0.0.0.0", dashboard_access_token=token)
    with caplog.at_level(logging.WARNING):
        assert lss.effective_bind_host(settings) == "127.0.0.1"
    assert "dashboard_lan_binding_refused" in caplog.text
    if token:
        assert token not in caplog.text


def test_lan_binding_is_honoured_only_with_a_strong_token(tmp_path):
    settings = _settings(tmp_path, dashboard_bind_host="0.0.0.0", dashboard_access_token=TOKEN)
    assert lss.effective_bind_host(settings) == "0.0.0.0"
    assert lss.effective_bind_host(_settings(tmp_path, dashboard_bind_host="localhost")) == "127.0.0.1"


def test_notification_urls_follow_the_binding_and_never_carry_the_token(tmp_path, monkeypatch):
    loopback = _settings(tmp_path)
    assert lss.dashboard_url(loopback).startswith("http://127.0.0.1:")
    assert lss.live_status_url(loopback).startswith("http://127.0.0.1:")
    monkeypatch.setattr(lss, "real_local_ip", lambda: "192.168.1.50")
    lan = _settings(tmp_path, dashboard_bind_host="0.0.0.0", dashboard_access_token=TOKEN)
    assert lss.dashboard_url(lan) == f"http://192.168.1.50:{lan.live_status_port}/dashboard"
    assert TOKEN not in lss.dashboard_url(lan) + lss.live_status_url(lan)


# --- the token gate -------------------------------------------------------------------------


def test_every_route_rejects_unauthenticated_requests(tmp_path, monkeypatch):
    settings = _settings(tmp_path, dashboard_access_token=TOKEN)
    with _server(settings, monkeypatch) as server:
        port = server.server_address[1]
        for path in ROUTES:
            status, body, headers = _get(port, path)
            assert status == 401, path
            assert json.loads(body) == {"error": "authentication required"}
            assert TOKEN not in body and TOKEN not in json.dumps(headers)
        for header in ({"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {TOKEN}"},
                       {"Cookie": "nifty_dashboard_session=forged"}, {"Cookie": f"nifty_dashboard_session={TOKEN}"}):
            assert _get(port, "/api/analytics/command", header)[0] == 401, header


def test_valid_credentials_open_every_route_and_the_query_token_is_exchanged_for_a_cookie(tmp_path, monkeypatch):
    settings = _settings(tmp_path, dashboard_access_token=TOKEN)
    with _server(settings, monkeypatch) as server:
        port = server.server_address[1]
        status, body, _ = _get(port, "/api/analytics/command", {"Authorization": f"Bearer {TOKEN}"})
        assert status == 200 and TOKEN not in body
        status, _, headers = _get(port, f"/api/analytics/trading?limit=5&token={TOKEN}")
        assert status == 303
        assert headers["Location"] == "/api/analytics/trading?limit=5"  # token stripped from the URL
        cookie = headers["Set-Cookie"]
        assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and TOKEN not in cookie
        session = cookie.split(";")[0]
        for path in ("/dashboard", "/live", "/api/live-state", "/api/analytics/trading?limit=5"):
            status, body, _ = _get(port, path, {"Cookie": session})
            assert status == 200, path
            assert TOKEN not in body


def test_no_valid_token_configured_means_remote_clients_are_refused_outright(tmp_path, monkeypatch):
    settings = _settings(tmp_path, dashboard_access_token="short")
    with _server(settings, monkeypatch) as server:
        status, body, _ = _get(server.server_address[1], "/dashboard?token=short")
        assert status == 403 and "restricted to this machine" in body


def test_loopback_clients_need_no_token_by_default(tmp_path, monkeypatch):
    settings = _settings(tmp_path, dashboard_access_token=TOKEN)
    with _server(settings, monkeypatch, require_auth=False) as server:
        assert _get(server.server_address[1], "/api/analytics/command")[0] == 200


def test_write_methods_do_not_exist_on_any_route(tmp_path, monkeypatch):
    settings = _settings(tmp_path, dashboard_access_token=TOKEN)
    with _server(settings, monkeypatch) as server:
        port = server.server_address[1]
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/analytics/command", method=method,
                                         headers={"Authorization": f"Bearer {TOKEN}"})
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(req, timeout=10)
            assert exc.value.code == 501


def test_the_dashboard_token_is_treated_as_a_secret_by_the_analytics_redaction(tmp_path):
    settings = dataclasses.replace(_settings(tmp_path), dashboard_access_token=TOKEN)
    assert TOKEN in configured_secrets(settings)


@pytest.mark.parametrize("address,expected", [
    ("127.0.0.1", True), ("127.5.6.7", True), ("::1", True), ("::ffff:127.0.0.1", True), ("localhost", True),
    ("192.168.1.10", False), ("10.0.0.5", False), ("0.0.0.0", False), ("", False), (None, False),
    ("128.0.0.1", False), ("::ffff:192.168.1.2", False),
])
def test_loopback_detection(address, expected):
    assert lss.is_loopback_address(address) is expected


# --- Phase 2 Piece 21: adversarial variants ----------------------------------------------

ENCODED_ROUTES = (
    "/%61pi/live-state", "/api/analytics/%2e%2e/live-state", "/api%2Flive-state", "/%2Fapi/analytics/command",
    "/dashboard%00", "/./dashboard", "/static/fonts/..%2F..%2Fconfig.py", "/static/fonts/../../config.py",
    "/api/analytics/command?" + "x=" + "A" * 4000, "/api/analytics/trading?token=%00" + TOKEN,
)


def test_encoded_and_traversal_variants_never_bypass_the_gate(tmp_path, monkeypatch):
    settings = _settings(tmp_path, dashboard_access_token=TOKEN)
    with _server(settings, monkeypatch) as server:
        port = server.server_address[1]
        for path in ENCODED_ROUTES:
            status, body, _ = _get(port, path)
            assert status in (401, 400, 414), (path, status)
            assert TOKEN not in body and "dashboard_access_token" not in body


def test_a_tampered_or_stale_session_cookie_is_rejected_and_rotation_revokes_sessions(tmp_path, monkeypatch):
    settings = _settings(tmp_path, dashboard_access_token=TOKEN)
    with _server(settings, monkeypatch) as server:
        port = server.server_address[1]
        _, _, headers = _get(port, f"/dashboard?token={TOKEN}")
        session = headers["Set-Cookie"].split(";")[0]
        name, value = session.split("=", 1)
        tampered = f"{name}={value[:-1]}{'0' if value[-1] != '0' else '1'}"
        assert _get(port, "/dashboard", {"Cookie": tampered})[0] == 401
        assert _get(port, "/dashboard", {"Cookie": session})[0] == 200
    (tmp_path / "r").mkdir()
    rotated = _settings(tmp_path / "r", dashboard_access_token=TOKEN + "-rotated")
    with _server(rotated, monkeypatch) as server:
        assert _get(server.server_address[1], "/dashboard", {"Cookie": session})[0] == 401  # old session revoked
