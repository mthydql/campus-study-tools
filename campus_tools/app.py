"""Campus Study Tools — standalone FastAPI server for empty classrooms, GPA, and evaluations."""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from campus_tools import rooms, transcript
from campus_tools.access import TICKET_LIFETIME, TicketRegistry, resolve_signing_key
from campus_tools.booking import routes as booking_routes
from campus_tools.feedback import routes as feedback_routes

STATIC_DIR = Path(__file__).resolve().parent / "static"
COOKIE_NAME = "campus_tools_session"
MAX_BODY_BYTES = 128 * 1024
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})


def _storage_root() -> Path:
    return Path(os.environ.get("CAMPUS_DATA_DIR", "./data")).resolve()


def _site_passphrase() -> str:
    return os.environ.get("CAMPUS_ACCESS_PASSWORD", "").strip()


def _open_ticket_store() -> TicketRegistry:
    data_dir = _storage_root()
    secret = resolve_signing_key(
        data_dir / "session_secret.key",
        env_value=os.environ.get("CAMPUS_SESSION_SECRET"),
    )
    return TicketRegistry(secret=secret, db_path=data_dir / "web_sessions.db")


_local_tickets = TicketRegistry()
_site_tickets: TicketRegistry | None = None


def _ticket_store() -> TicketRegistry:
    global _site_tickets
    if not _site_passphrase():
        return _local_tickets
    if _site_tickets is None:
        _site_tickets = _open_ticket_store()
    return _site_tickets


def _secure_transport(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https"


def _local_request(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    return host in _LOOPBACK_HOSTS


def _site_principal() -> dict:
    pwd = _site_passphrase()
    pwd_hash = hashlib.sha256(pwd.encode("utf-8")).hexdigest() if pwd else "local-only"
    return {"id": "local", "role": "user", "disabled": False, "password_hash": pwd_hash}


def _browser_ticket(request: Request) -> str:
    return request.cookies.get(COOKIE_NAME, "") or request.headers.get("X-Auth-Token", "")


def _request_scope(request: Request) -> tuple[str, str, Callable[[], bool]]:
    """Keep portal data in a distinct workspace for each browser, including local use."""
    local = not _site_passphrase()
    if local and not _local_request(request):
        raise HTTPException(status_code=403, detail="未设置访问口令时仅允许本机访问")
    user = _site_principal()
    registry = _ticket_store()
    raw = _browser_ticket(request)
    if not raw or not registry.accepts(raw, user):
        if not local:
            raise HTTPException(status_code=401, detail="请先登录")
        raw = registry.mint(user)
        if not raw:
            raise HTTPException(status_code=429, detail="活跃会话已达上限")
        request.state.local_ticket = raw
    key = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return user["id"], key, lambda: registry.accepts(raw, _site_principal())


class AccessForm(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class PortalForm(BaseModel):
    account: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    captcha: str = Field(min_length=1, max_length=16)


class AvailabilityForm(BaseModel):
    campus: str = Field(min_length=1, max_length=32)
    building: str = Field(default="", max_length=32)
    term: str = Field(min_length=1, max_length=64)
    week: int = Field(ge=1, le=30)
    weekday: int = Field(ge=1, le=7)
    start: int = Field(ge=1, le=20)
    end: int = Field(ge=1, le=20)
    page: int = Field(default=1, ge=1, le=200)


@asynccontextmanager
async def application_lifetime(_app: FastAPI):
    yield
    rooms.connections.close()
    booking_routes.scheduler.close()
    booking_routes.workspaces.close()
    feedback_routes.workspaces.close()


app = FastAPI(title="Campus Study Tools", docs_url=None, redoc_url=None, lifespan=application_lifetime)


@app.middleware("http")
async def apply_response_policy(request: Request, call_next):
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > MAX_BODY_BYTES:
        return JSONResponse({"detail": "请求体过大"}, status_code=413)
    resp = await call_next(request)
    if ticket := getattr(request.state, "local_ticket", None):
        resp.set_cookie(COOKIE_NAME, ticket, httponly=True, samesite="strict", secure=_secure_transport(request))
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "private, no-store"
    return resp


def _portal_failure(exc: rooms.PortalError) -> JSONResponse:
    body: dict = {"detail": str(exc)}
    if exc.extra:
        body.update(exc.extra)
    return JSONResponse(body, status_code=exc.status)


@app.get("/api/health")
def health_check():
    return {"ok": True, "ts": int(time.time())}


@app.get("/api/me")
def access_status(request: Request):
    pwd = _site_passphrase()
    if not pwd:
        if not _local_request(request):
            return {"authed": False, "password_required": True, "user_id": ""}
        _request_scope(request)
        return {"authed": True, "password_required": False, "user_id": "local"}
    raw = _browser_ticket(request)
    user = _site_principal()
    if raw and _ticket_store().accepts(raw, user):
        return {"authed": True, "password_required": True, "user_id": user["id"]}
    return {"authed": False, "password_required": True, "user_id": ""}


@app.post("/api/login")
def unlock_site(body: AccessForm, request: Request):
    pwd = _site_passphrase()
    if not pwd:
        if not _local_request(request):
            raise HTTPException(status_code=403, detail="未配置 CAMPUS_ACCESS_PASSWORD")
        _request_scope(request)
        return {"ok": True, "user_id": "local"}
    if not hmac.compare_digest(body.password.encode("utf-8"), pwd.encode("utf-8")):
        raise HTTPException(status_code=401, detail="访问口令错误")
    user = _site_principal()
    token = _ticket_store().mint(user)
    if not token:
        raise HTTPException(status_code=429, detail="活跃会话已达上限")
    resp = JSONResponse({"ok": True, "user_id": user["id"]})
    resp.set_cookie(
        COOKIE_NAME,
        token,
        httponly=True,
        samesite="lax",
        max_age=TICKET_LIFETIME,
        secure=_secure_transport(request),
    )
    return resp


@app.post("/api/logout")
def lock_site(request: Request):
    raw = _browser_ticket(request)
    if raw:
        _ticket_store().withdraw(raw)
        key = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        rooms.connections.disconnect(key)
        booking_routes.scheduler.disconnect(key)
        booking_routes.workspaces.disconnect(key)
        feedback_routes.workspaces.release(key)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE_NAME)
    return resp


# ── 空教室查询 & GPA 成绩抓取 ─────────────────────────────────────────────────


@app.get("/api/classrooms/session")
def read_portal_state(request: Request):
    _, key, _ = _request_scope(request)
    try:
        with rooms.connections.borrow(key) as sess:
            return sess.describe()
    except rooms.PortalError as exc:
        return _portal_failure(exc)


@app.post("/api/classrooms/captcha")
def request_challenge(request: Request):
    _, key, _ = _request_scope(request)
    try:
        with rooms.connections.borrow(key) as sess:
            return sess.load_challenge()
    except rooms.PortalError as exc:
        return _portal_failure(exc)


@app.post("/api/classrooms/login")
def open_portal(body: PortalForm, request: Request):
    uid, key, _ = _request_scope(request)
    try:
        with rooms.connections.borrow(key) as sess:
            return sess.authenticate(body.account.strip(), body.password, body.captcha.strip(), owner=uid)
    except rooms.PortalError as exc:
        return _portal_failure(exc)


@app.delete("/api/classrooms/session")
def disconnect_portal(request: Request):
    _, key, _ = _request_scope(request)
    rooms.connections.disconnect(key)
    return {"authenticated": False, "account": "", "metadata": None}


@app.post("/api/classrooms/query")
def find_vacancies(body: AvailabilityForm, request: Request):
    _, key, _ = _request_scope(request)
    try:
        with rooms.connections.borrow(key) as sess:
            return sess.available_rooms(body.model_dump())
    except rooms.PortalError as exc:
        return _portal_failure(exc)


@app.get("/api/classrooms/grades")
def read_transcript(request: Request):
    _, key, _ = _request_scope(request)
    try:
        with rooms.connections.borrow(key) as sess:
            return transcript.load_transcript(sess)
    except rooms.PortalError as exc:
        return _portal_failure(exc)


# ── 期末评教模块 ──────────────────────────────────────────────────────────────

feedback_routes.register_routes(app, _request_scope, _secure_transport)

# ── 座位预约 API 与「约座小帮手」（接入本地实验识别模型与定时触发） ─────────

booking_routes.register_routes(app, _request_scope, _secure_transport)


# ── 静态前端 ──────────────────────────────────────────────────────────────────


@app.get("/")
def home_page():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/booking")
def booking_page():
    return FileResponse(STATIC_DIR / "booking.html")


app.mount("/", StaticFiles(directory=str(STATIC_DIR)), name="static")
