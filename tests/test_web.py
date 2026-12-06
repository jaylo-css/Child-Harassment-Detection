"""Unit and edge-case tests for the web layer (app/web)."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.models import utcnow
from app.web import services
from app.web.schemas import MAX_UPLOAD_BYTES
from app.web.templating import format_ago


@pytest.fixture
def client():
    with TestClient(create_app()) as c:
        yield c


def _token(client) -> str:
    code = client.post("/api/devices/pair").json()["code"]
    return client.post("/api/devices/claim", json={"code": code}).json()["token"]


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        (timedelta(seconds=10), "just now"),
        (timedelta(minutes=5), "5 min ago"),
        (timedelta(hours=3), "3 h ago"),
        (timedelta(days=2), "2 d ago"),
    ],
)
def test_format_ago(delta, expected):
    assert format_ago(utcnow() - delta) == expected


def test_format_ago_never():
    assert format_ago(None) == "never"


class _Conn:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        ("https://guardian.example.org/", "wss://guardian.example.org/ws/ingest"),
        ("http://192.168.1.20:8000/", "ws://192.168.1.20:8000/ws/ingest"),
    ],
)
def test_ingest_ws_url_matches_scheme(monkeypatch, base, expected):
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    monkeypatch.setattr(services.get_settings(), "public_url", None)
    assert services.ingest_ws_url(_Conn(base)) == expected


def test_public_url_overrides_request_url(monkeypatch):
    monkeypatch.setattr(services.get_settings(), "public_url", "https://tunnel.example.org/")
    assert services.server_url(_Conn("http://127.0.0.1:8000/")) == "https://tunnel.example.org"


def test_healthz_is_public_and_reports_engine(client):
    body = client.get("/healthz").json()
    assert body["ok"] is True
    assert body["engine"] in {"baseline", "llm", "ensemble"}


def test_unknown_alert_is_404_in_api_and_dashboard(client):
    assert client.get("/api/alerts/does-not-exist").status_code == 404
    assert client.post("/api/alerts/does-not-exist/ack").status_code == 404
    assert client.get("/alerts/does-not-exist").status_code == 404


def test_alert_limit_is_clamped(client):
    assert client.get("/api/alerts?limit=0").status_code == 200
    assert client.get("/api/alerts?limit=100000").status_code == 200


def test_websocket_rejects_malformed_frames(client):
    token = _token(client)
    with client.websocket_connect("/ws/ingest", headers={"Authorization": f"Bearer {token}"}) as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_json({"type": "event", "event": ["not", "an", "object"]})
        assert ws.receive_json() == {"type": "nack", "event_id": None, "error": "invalid event"}
        ws.send_json({"type": "hello"})
        assert ws.receive_json() == {"type": "nack", "error": "unknown frame type"}
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}


def test_analyze_rejects_oversized_upload(client):
    big = b"a: hi\n" * (MAX_UPLOAD_BYTES // 6 + 10)
    r = client.post("/analyze", data={"text": ""}, files={"upload": ("chat.txt", big, "text/plain")})
    assert r.status_code == 422
    assert "larger than 2 MB" in r.text


def test_analyze_rejects_empty_input(client):
    r = client.post("/analyze", data={"text": "   "})
    assert r.status_code == 422
    assert "Paste a chat" in r.text


def test_settings_form_reports_invalid_thresholds(client):
    r = client.post(
        "/settings",
        data={
            "engine": "baseline",
            "medium": 80,
            "high": 70,
            "critical": 90,
            "retention_days": 30,
            "alert_cooldown_seconds": 60,
        },
    )
    assert r.status_code == 200
    assert 'role="alert"' in r.text
    assert services.get_settings().thresholds.medium != 80


def test_device_routes_require_device_token(client):
    assert client.post("/api/devices/heartbeat").status_code == 401
    r = client.post("/api/devices/heartbeat", headers={"Authorization": f"Bearer {_token(client)}"})
    assert r.status_code == 200
    assert r.json()["ok"] is True
