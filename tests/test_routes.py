"""End-to-end FastAPI tests and repository privacy/security hygiene gate."""

from __future__ import annotations

import secrets

from fastapi.testclient import TestClient

from campus_tools import app as app_mod
from campus_tools.access import TicketRegistry
from tools.audit_public_export import inspect_sources


def test_health_response_policy(monkeypatch):
    monkeypatch.delenv("CAMPUS_ACCESS_PASSWORD", raising=False)
    monkeypatch.setattr(app_mod, "_site_tickets", TicketRegistry())
    with TestClient(app_mod.app) as client:
        r = client.get("/api/health")
        assert r.status_code == 200 and r.json()["ok"] is True
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "DENY"
        assert r.headers["cache-control"] == "private, no-store"


def test_access_passphrase_round_trip(monkeypatch):
    password = secrets.token_hex(16)
    monkeypatch.setenv("CAMPUS_ACCESS_PASSWORD", password)
    monkeypatch.setattr(app_mod, "_site_tickets", TicketRegistry())
    with TestClient(app_mod.app) as client:
        assert client.get("/api/me").json()["authed"] is False
        assert client.get("/api/classrooms/session").status_code == 401
        assert client.post("/api/login", json={"password": "wrong"}).status_code == 401
        assert client.post("/api/login", json={"password": password}).status_code == 200
        assert client.get("/api/me").json()["authed"] is True
        assert client.get("/api/classrooms/session").status_code == 200
        assert client.post("/api/logout").status_code == 200
        assert client.get("/api/me").json()["authed"] is False


def test_missing_portal_settings(monkeypatch):
    monkeypatch.delenv("CAMPUS_ACCESS_PASSWORD", raising=False)
    monkeypatch.delenv("CAMPUS_JW_ORIGIN", raising=False)
    monkeypatch.delenv("CAMPUS_EVAL_ORIGIN", raising=False)
    monkeypatch.setattr(app_mod, "_site_tickets", TicketRegistry())
    with TestClient(app_mod.app, base_url="http://localhost") as client:
        r = client.post("/api/classrooms/captcha")
        assert r.status_code == 503
        ev = client.get("/api/evaluations/session")
        assert ev.status_code == 200 and ev.json()["authenticated"] is False


def test_source_tree_is_publishable():
    assert inspect_sources() == []


def test_browsers_keep_separate_local_workspaces(monkeypatch, tmp_path):
    monkeypatch.delenv("CAMPUS_ACCESS_PASSWORD", raising=False)
    monkeypatch.setenv("CAMPUS_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(app_mod, "_local_tickets", TicketRegistry())
    with TestClient(app_mod.app) as first, TestClient(app_mod.app) as second:
        for window in (first, second):
            assert window.get("/api/me").json()["authed"]
        name = app_mod.COOKIE_NAME
        assert first.cookies.get(name) != second.cookies.get(name)
        assert first.get("/api/classrooms/session").status_code == 200
        assert second.get("/api/classrooms/session").status_code == 200
        assert len(app_mod.rooms.connections._sessions) == 2
        assert first.post("/api/logout").status_code == 200
        assert name not in first.cookies
        assert len(app_mod.rooms.connections._sessions) == 1
    assert not list(tmp_path.iterdir())


def test_public_assets_load_offline():
    import re

    with TestClient(app_mod.app) as client:
        page = client.get("/")
        assert page.status_code == 200
        assets = re.findall(r'(?:href|src)="(/[^"]+)"', page.text)
        assert len(assets) >= 4
        for asset in assets:
            response = client.get(asset)
            assert response.status_code == 200
            assert response.content
