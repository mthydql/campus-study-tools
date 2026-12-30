"""Offline tests for the basic seat-booking REST API client, pipeline, and FastAPI routes."""

from __future__ import annotations

import base64
import json
import struct
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import pytest
from fastapi.testclient import TestClient

from campus_tools import app as app_mod
from campus_tools.access import TicketRegistry
from campus_tools.booking import client as booking_client
from campus_tools.booking import pipeline
from campus_tools.booking import routes as booking_routes
from campus_tools.booking import scheduler as booking_scheduler

# Tiny synthetic 100x50 PNG header (no image data needed for header parsing).
SYNTHETIC_PNG = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII5s", 13, b"IHDR", 100, 50, b"\x08\x02\x00\x00\x00")
DEMO_ORIGIN = "http://seat.example.edu.cn"
DEMO_KEY = "0123456789abcdef"
DEMO_IV = "fedcba9876543210"


class FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload


class FakeSession:
    """Mock HTTP transport recording every call along the basic booking flow."""

    def __init__(self, *, book_status: str = "success"):
        self.headers: dict[str, str] = {}
        self.trust_env = True
        self.calls: list[tuple[str, str, dict]] = []
        self.book_status = book_status

    def request(self, method: str, url: str, params=None, data=None, headers=None, timeout=None, allow_redirects=False):
        self.calls.append((method, url, {"params": params, "data": data, "headers": headers}))
        if url.endswith("/auth/createCaptcha"):
            return FakeResponse({"captchaId": "cid-1", "captchaImage": "data:image/png;base64,AAAA"})
        if url.endswith("/rest/auth"):
            assert headers and headers.get("username", "").endswith("_encrypt")
            assert headers and headers.get("password", "").endswith("_encrypt")
            assert headers.get("X-hmac-request-key")
            return FakeResponse({"status": "success", "data": {"token": "tok-demo"}})
        if url.endswith("/rest/v2/user"):
            return FakeResponse({"status": "success", "data": {"id": 42, "username": "demo_user"}})
        if url.endswith("/rest/v2/free/filters"):
            return FakeResponse(
                {
                    "status": "success",
                    "data": {
                        "buildings": [[1, "Main"], [2, "崇山校区图书馆"]],
                        "rooms": [[7, "Room A", 1], [24, "四楼南自习室", 2]],
                        "dates": [],
                    },
                }
            )
        if url.endswith("/rest/v2/room/stats2/1/2026-05-01"):
            return FakeResponse({"status": "success", "data": [{"roomId": 7, "name": "Room A", "free": 12}]})
        if url.endswith("/rest/v2/room/layoutByDate/7/2026-05-01"):
            return FakeResponse({"status": "success", "data": {"id": 7, "layout": {}}})
        if url.endswith("/rest/v2/room/layoutByDate/24/2026-05-01"):
            return FakeResponse(
                {
                    "status": "success",
                    "data": {
                        "id": 24,
                        "layout": {
                            "1001": {"type": "seat", "id": 99, "name": "12", "status": "FREE"},
                        },
                    },
                }
            )
        if url.endswith("/rest/v2/startTimesForSeat/99/2026-05-01"):
            return FakeResponse({"status": "success", "data": {"startTimes": [{"id": 540, "value": "09:00"}]}})
        if url.endswith("/rest/v2/endTimesForSeat/99/2026-05-01/540"):
            return FakeResponse({"status": "success", "data": {"endTimes": [{"id": 720, "value": "12:00"}]}})
        if url.endswith("/cap/captcha/tok-demo"):
            b64_png = base64.b64encode(SYNTHETIC_PNG).decode("ascii")
            return FakeResponse(
                {
                    "status": "OK",
                    "token": "cap-tok-9",
                    "wordCheckCount": 2,
                    "wordImage": f"data:image/png;base64,{b64_png}",
                    "image": f"data:image/png;base64,{b64_png}",
                }
            )
        if url.endswith("/cap/checkCaptcha"):
            decoded = json.loads(base64.b64decode(params["a"]).decode("utf-8"))
            assert decoded == [{"x": 50.0, "y": 25.0}, {"x": 100.0, "y": 50.0}]
            return FakeResponse({"status": "OK"})
        if url.endswith("/rest/v2/freeBook"):
            form = parse_qs(data or "")
            assert form["authid"] == ["cap-tok-9"]
            assert form["startTime"] == ["540"] and form["endTime"] == ["720"]
            assert form["seat"] == ["99"] and form["userId"] == ["42"]
            return FakeResponse({"status": self.book_status, "message": "ok"})
        if url.endswith("/rest/v2/history/1/10"):
            return FakeResponse({"status": "success", "data": {"reservations": [{"id": 55, "stat": "RESERVE"}]}})
        if url.endswith("/rest/v2/cancel/55"):
            return FakeResponse({"status": "success", "message": "cancelled"})
        raise AssertionError(f"Unexpected call: {method} {url}")

    def close(self) -> None:
        pass


class DemoSolver:
    def solve_login_code(self, image_b64: str) -> str | None:
        assert image_b64
        return "ABCD"

    def solve_click_points(self, word_bytes: bytes, bg_bytes: bytes, count: int):
        assert word_bytes and bg_bytes and count == 2
        return [(25.0, 12.5), (50.0, 25.0)]


def _configure_env(monkeypatch, *, submit: str = "0"):
    monkeypatch.setenv("CAMPUS_SEAT_ORIGIN", DEMO_ORIGIN)
    monkeypatch.setenv("CAMPUS_SEAT_HMAC_SECRET", "demo-signing-secret")
    monkeypatch.setenv("CAMPUS_SEAT_AES_KEY", DEMO_KEY)
    monkeypatch.setenv("CAMPUS_SEAT_AES_IV", DEMO_IV)
    monkeypatch.setenv("CAMPUS_SEAT_SUBMIT", submit)


def test_config_fails_closed_when_unset(monkeypatch):
    for name in ("CAMPUS_SEAT_ORIGIN", "CAMPUS_SEAT_AES_KEY", "CAMPUS_SEAT_AES_IV", "CAMPUS_SEAT_SUBMIT"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(booking_client.BookingError) as exc:
        booking_client.seat_origin()
    assert exc.value.status == 503
    with pytest.raises(booking_client.BookingError) as exc2:
        booking_client.credential_cipher_params()
    assert exc2.value.status == 503
    assert booking_client.writes_permitted() is False


def test_pipeline_stops_at_write_gate_by_default(monkeypatch):
    _configure_env(monkeypatch, submit="0")
    sess = FakeSession()
    client = booking_client.SeatApiClient(session=sess)
    req = pipeline.BookingRequest(
        account="demo_user",
        password="demo_password",
        date="2026-05-01",
        seat_id=99,
        start_value="09:00",
        end_value="12:00",
        display_size=(200, 100),
    )
    res = pipeline.run_booking_pipeline(client, req, DemoSolver())
    assert res.ok is False and res.step == "submit_disabled"
    assert not any(url.endswith("/rest/v2/freeBook") for _, url, _ in sess.calls)


def test_pipeline_runs_full_basic_flow_when_submit_enabled(monkeypatch):
    _configure_env(monkeypatch, submit="1")
    sess = FakeSession()
    client = booking_client.SeatApiClient(session=sess)
    req = pipeline.BookingRequest(
        account="demo_user",
        password="demo_password",
        date="2026-05-01",
        seat_id=99,
        start_value="09:00",
        end_value="12:00",
        display_size=(200, 100),
    )
    res = pipeline.run_booking_pipeline(client, req, DemoSolver())
    assert res.ok is True and res.step == "submit" and res.uncertain is False
    assert client.list_filters()["buildings"][0] == [1, "Main"]
    assert client.list_rooms(1, "2026-05-01")[0]["roomId"] == 7
    assert client.get_room_layout(7, "2026-05-01")["id"] == 7
    assert client.list_reservations()[0]["id"] == 55
    assert client.cancel_reservation(55)["status"] == "success"
    assert booking_client.decode_layout_pos(2005) == (2, 5)


def test_noop_solver_aborts_before_login(monkeypatch):
    _configure_env(monkeypatch, submit="0")
    sess = FakeSession()
    client = booking_client.SeatApiClient(session=sess)
    req = pipeline.BookingRequest(
        account="demo_user",
        password="demo_password",
        date="2026-05-01",
        seat_id=99,
        start_value="09:00",
        end_value="12:00",
    )
    res = pipeline.run_booking_pipeline(client, req)
    assert res.ok is False and res.step == "login_captcha"
    assert len(sess.calls) == 1


def test_booking_routes_respect_write_gate_and_verify_token(monkeypatch):
    _configure_env(monkeypatch, submit="0")
    monkeypatch.delenv("CAMPUS_ACCESS_PASSWORD", raising=False)
    monkeypatch.setattr(app_mod, "_local_tickets", TicketRegistry())
    fake_sess = FakeSession()
    monkeypatch.setattr(
        booking_routes,
        "SeatApiClient",
        lambda: booking_client.SeatApiClient(session=fake_sess),
    )
    booking_routes.workspaces.close()
    with TestClient(app_mod.app) as client:
        st = client.get("/api/booking/status")
        assert st.status_code == 200
        assert st.json() == {"configured": True, "can_submit": False, "authenticated": False, "account": ""}

        cap = client.post("/api/booking/login/captcha")
        assert cap.status_code == 200 and cap.json()["captcha_id"] == "cid-1"

        login_resp = client.post(
            "/api/booking/login",
            json={"account": "demo_user", "password": "demo_password", "captcha_id": "cid-1", "answer": "ABCD"},
        )
        assert login_resp.status_code == 200 and login_resp.json()["authenticated"] is True

        times = client.get("/api/booking/seats/99/times?date=2026-05-01&start_id=540")
        assert times.status_code == 200 and times.json()["ends"] == [{"id": 720, "value": "12:00"}]

        cc = client.post("/api/booking/captcha")
        assert cc.status_code == 200 and cc.json()["token"] == "cap-tok-9"

        # Gated by CAMPUS_SEAT_SUBMIT=0
        blocked = client.post(
            "/api/booking/reserve",
            json={"seat_id": 99, "date": "2026-05-01", "start_id": 540, "end_id": 720, "captcha_token": "cap-tok-9"},
        )
        assert blocked.status_code == 403
        blocked_cancel = client.delete("/api/booking/reservations/55")
        assert blocked_cancel.status_code == 403

        # Enable submit; unverified token must be rejected, verified token succeeds once.
        monkeypatch.setenv("CAMPUS_SEAT_SUBMIT", "1")
        unverified = client.post(
            "/api/booking/reserve",
            json={"seat_id": 99, "date": "2026-05-01", "start_id": 540, "end_id": 720, "captcha_token": "cap-tok-9"},
        )
        assert unverified.status_code == 400

        chk = client.post(
            "/api/booking/captcha/check",
            json={"captcha_token": "cap-tok-9", "points": [{"x": 50, "y": 25}, {"x": 100, "y": 50}]},
        )
        assert chk.status_code == 200 and chk.json()["verified"] is True

        ok = client.post(
            "/api/booking/reserve",
            json={"seat_id": 99, "date": "2026-05-01", "start_id": 540, "end_id": 720, "captcha_token": "cap-tok-9"},
        )
        assert ok.status_code == 200 and ok.json()["ok"] is True

        # Reusing the same consumed captcha token must fail.
        reused = client.post(
            "/api/booking/reserve",
            json={"seat_id": 99, "date": "2026-05-01", "start_id": 540, "end_id": 720, "captcha_token": "cap-tok-9"},
        )
        assert reused.status_code == 400

        assert client.delete("/api/booking/session").status_code == 200
        assert client.get("/api/booking/status").json()["authenticated"] is False


def test_uncertain_write_error_surfaces_clearly(monkeypatch):
    _configure_env(monkeypatch, submit="1")

    class TimeoutSession(FakeSession):
        def request(self, method: str, url: str, **kwargs):
            if url.endswith("/rest/v2/freeBook"):
                import requests

                raise requests.Timeout("boom")
            return super().request(method, url, **kwargs)

    client = booking_client.SeatApiClient(session=TimeoutSession())
    req = pipeline.BookingRequest(
        account="demo_user",
        password="demo_password",
        date="2026-05-01",
        seat_id=99,
        start_value="09:00",
        end_value="12:00",
        display_size=(200, 100),
    )
    res = pipeline.run_booking_pipeline(client, req, DemoSolver())
    assert res.ok is False and res.step == "submit" and res.uncertain is True


def test_scheduler_defaults_to_063008_beijing_time():
    bj = timezone(timedelta(hours=8))
    before = datetime(2026, 5, 1, 6, 30, 7, tzinfo=bj)
    same_day = booking_scheduler.next_trigger_at(now=before)
    assert same_day == datetime(2026, 5, 1, 6, 30, 8, tzinfo=bj)

    at_or_after = datetime(2026, 5, 1, 6, 30, 8, tzinfo=bj)
    next_day = booking_scheduler.next_trigger_at(now=at_or_after)
    assert next_day == datetime(2026, 5, 2, 6, 30, 8, tzinfo=bj)

    with pytest.raises(booking_client.BookingError):
        booking_scheduler.parse_start_time("25:00:00")


def test_scheduler_runs_single_pass_and_clears_secret(monkeypatch):
    _configure_env(monkeypatch, submit="1")
    fake_sess = FakeSession()
    sched = booking_scheduler.BookingScheduler(
        client_factory=lambda: booking_client.SeatApiClient(session=fake_sess),
        solver_factory=DemoSolver,
    )
    req = pipeline.BookingRequest(
        account="demo_user",
        password="secret-password",
        date="2026-05-01",
        seat_id=99,
        start_value="09:00",
        end_value="12:00",
        display_size=(200, 100),
    )
    past_target = datetime.now(booking_scheduler.BEIJING_TZ) - timedelta(seconds=1)
    monkeypatch.setattr(booking_scheduler, "next_trigger_at", lambda *_a, **_kw: past_target)
    created = sched.schedule("local", "ws-1", req, start_time="06:30:08")
    assert "password" not in created

    deadline = datetime.now(timezone.utc) + timedelta(seconds=5)
    state = created
    while datetime.now(timezone.utc) < deadline:
        tasks = sched.list_for("local", "ws-1")
        state = tasks[0]
        if state["status"] not in ("scheduled", "running"):
            break
    assert state["status"] == "succeeded" and state["step"] == "submit"
    assert sched._tasks[created["task_id"]]._password == ""
    assert any(url.endswith("/rest/v2/freeBook") for _, url, _ in fake_sess.calls)
    sched.close()


def test_auto_routes_and_helper_page_work_offline(monkeypatch):
    _configure_env(monkeypatch, submit="1")
    monkeypatch.delenv("CAMPUS_ACCESS_PASSWORD", raising=False)
    monkeypatch.setattr(app_mod, "_local_tickets", TicketRegistry())
    fake_sess = FakeSession()
    monkeypatch.setattr(
        booking_routes,
        "SeatApiClient",
        lambda: booking_client.SeatApiClient(session=fake_sess),
    )
    monkeypatch.setattr(booking_routes, "_get_solver", lambda: DemoSolver())
    monkeypatch.setattr(booking_routes, "auto_solver_available", lambda: True)
    test_sched = booking_scheduler.BookingScheduler(
        client_factory=lambda: booking_client.SeatApiClient(session=FakeSession()),
        solver_factory=DemoSolver,
    )
    monkeypatch.setattr(booking_routes, "scheduler", test_sched)
    booking_routes.workspaces.close()

    with TestClient(app_mod.app) as client:
        page = client.get("/booking")
        assert page.status_code == 200
        assert "约座小帮手" in page.text
        assert "seatsniper" not in page.text.lower()

        caps = client.get("/api/booking/capabilities")
        assert caps.status_code == 200
        assert caps.json() == {
            "configured": True,
            "can_submit": True,
            "auto_solver_available": True,
            "default_start_time": "06:30:08",
            "timezone": "UTC+8",
        }

        login_resp = client.post(
            "/api/booking/login/auto",
            json={"account": "demo_user", "password": "demo_password"},
        )
        assert login_resp.status_code == 200
        assert login_resp.json()["authenticated"] is True
        assert login_resp.json()["recognized_code"] == "ABCD"

        rooms_resp = client.get("/api/booking/buildings/1/rooms?date=2026-05-01")
        assert rooms_resp.status_code == 200
        assert rooms_resp.json()["rooms"][0]["roomId"] == 7

        cap_auto = client.post(
            "/api/booking/captcha/auto",
            json={"display_width": 200, "display_height": 100},
        )
        assert cap_auto.status_code == 200
        assert cap_auto.json()["verified"] is True
        assert cap_auto.json()["display_points"] == [{"x": 50.0, "y": 25.0}, {"x": 100.0, "y": 50.0}]

        run_resp = client.post(
            "/api/booking/pipeline/run",
            json={
                "date": "2026-05-01",
                "seat_id": 99,
                "start_value": "09:00",
                "end_value": "12:00",
                "display_width": 200,
                "display_height": 100,
            },
        )
        assert run_resp.status_code == 200
        assert run_resp.json()["ok"] is True and run_resp.json()["step"] == "submit"

        task_resp = client.post(
            "/api/booking/tasks",
            json={
                "account": "demo_user",
                "password": "demo_password",
                "date": "2026-05-01",
                "seat_id": 99,
                "start_value": "09:00",
                "end_value": "12:00",
            },
        )
        assert task_resp.status_code == 200
        task_id = task_resp.json()["task_id"]
        assert task_resp.json()["start_time"] == "06:30:08"
        assert task_resp.json()["trigger_at"].endswith("06:30:08+08:00")
        assert len(client.get("/api/booking/tasks").json()["tasks"]) == 1

        cancel_resp = client.delete(f"/api/booking/tasks/{task_id}")
        assert cancel_resp.status_code == 200 and cancel_resp.json()["status"] == "cancelled"

        custom_time_resp = client.post(
            "/api/booking/tasks",
            json={
                "account": "demo_user",
                "password": "demo_password",
                "date": "2026-05-01",
                "seat_id": 99,
                "start_value": "09:00",
                "end_value": "12:00",
                "start_time": "07:00:00",
            },
        )
        assert custom_time_resp.status_code == 400
        assert "不可修改" in custom_time_resp.json()["detail"]

        catalog = client.get("/api/booking/catalog")
        assert catalog.status_code == 200
        campuses = {item["name"]: item["rooms"] for item in catalog.json()["campuses"]}
        assert len(campuses["崇山校区图书馆"]) == 8
        assert len(campuses["蒲河校区图书馆"]) == 13

        by_name = client.post(
            "/api/booking/pipeline/run",
            json={
                "date": "2026-05-01",
                "campus": "崇山校区图书馆",
                "room_name": "四楼南自习室",
                "seat_no": "012",
                "start_value": "09:00",
                "end_value": "12:00",
                "display_width": 200,
                "display_height": 100,
            },
        )
        assert by_name.status_code == 200
        assert by_name.json()["ok"] is True and by_name.json()["step"] == "submit"
        test_sched.close()
