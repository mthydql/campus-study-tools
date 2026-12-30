"""Authenticated FastAPI routes for seat booking, bundled OCR/click solvers, and scheduling."""

import importlib.util
import threading
import time
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

from .catalog import list_catalog
from .client import BookingError, SeatApiClient, seat_origin, writes_permitted
from .pipeline import (
    BookingRequest,
    _decode_data_uri,
    image_size_from_bytes,
    run_booking_pipeline,
    scale_click_points,
)
from .scheduler import BEIJING_TZ, DEFAULT_START_TIME, BookingScheduler

SESSION_TTL = 30 * 60
CAPACITY = 128
_MODEL_MODULES = ("numpy", "PIL", "cv2", "torch", "onnxruntime")


class BookingRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def serve(request: Request):
            try:
                response = await handler(request)
            except RequestValidationError:
                response = JSONResponse({"detail": "请检查输入格式。"}, 400)
            except HTTPException as exc:
                response = JSONResponse({"detail": exc.detail}, exc.status_code, headers=exc.headers)
            except BookingError as exc:
                response = JSONResponse({"detail": str(exc)}, exc.status)
            except Exception:  # noqa: BLE001
                response = JSONResponse({"detail": "预约接口暂不可用，请稍后再试。"}, 503)
            response.headers["Cache-Control"] = "private, no-store"
            return response

        return serve


class BookingLoginIn(BaseModel):
    account: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    captcha_id: str = Field(min_length=1, max_length=128)
    answer: str = Field(min_length=1, max_length=16)


class AutoLoginIn(BaseModel):
    account: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class ClickPoint(BaseModel):
    x: float
    y: float


class CaptchaCheckIn(BaseModel):
    captcha_token: str = Field(min_length=1, max_length=256)
    points: list[ClickPoint] = Field(min_length=1, max_length=10)


class AutoCaptchaIn(BaseModel):
    display_width: int | None = Field(default=None, ge=1, le=4096)
    display_height: int | None = Field(default=None, ge=1, le=4096)


class ReserveIn(BaseModel):
    seat_id: int = Field(ge=1)
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    start_id: str | int
    end_id: str | int
    captcha_token: str = Field(min_length=1, max_length=256)


class PipelineRunIn(BaseModel):
    account: str = Field(default="", max_length=64)
    password: str = Field(default="", max_length=256)
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    seat_id: int | None = Field(default=None, ge=1)
    campus: str = Field(default="", max_length=64)
    room_name: str = Field(default="", max_length=64)
    seat_no: str = Field(default="", max_length=32)
    start_value: str = Field(min_length=1, max_length=32)
    end_value: str = Field(min_length=1, max_length=32)
    display_width: int | None = Field(default=None, ge=1, le=4096)
    display_height: int | None = Field(default=None, ge=1, le=4096)


class ScheduleTaskIn(BaseModel):
    account: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    seat_id: int | None = Field(default=None, ge=1)
    campus: str = Field(default="", max_length=64)
    room_name: str = Field(default="", max_length=64)
    seat_no: str = Field(default="", max_length=32)
    start_value: str = Field(min_length=1, max_length=32)
    end_value: str = Field(min_length=1, max_length=32)
    start_time: str = Field(default=DEFAULT_START_TIME, min_length=8, max_length=8)
    display_width: int | None = Field(default=None, ge=1, le=4096)
    display_height: int | None = Field(default=None, ge=1, le=4096)


class _ThreadSafeSolver:
    """Serialize access to the shared lazily-loaded local captcha solver."""

    def __init__(self, inner, lock: threading.Lock):
        self._inner = inner
        self._lock = lock

    def solve_login_code(self, image_b64: str) -> str | None:
        try:
            with self._lock:
                return self._inner.solve_login_code(image_b64)
        except (ImportError, OSError, RuntimeError) as exc:
            raise BookingError("自动识别依赖未安装或登录模型加载失败，请安装 requirements-models.txt", 503) from exc

    def solve_click_points(
        self,
        word_bytes: bytes,
        bg_bytes: bytes,
        count: int,
    ) -> list[tuple[float, float]] | None:
        try:
            with self._lock:
                return self._inner.solve_click_points(word_bytes, bg_bytes, count)
        except (ImportError, OSError, RuntimeError) as exc:
            raise BookingError("自动识别依赖未安装或点选模型加载失败，请安装 requirements-models.txt", 503) from exc
        except ValueError as exc:
            raise BookingError(f"点选图片解析失败：{exc}", 502) from exc


_solver_lock = threading.Lock()
_solver_instance: _ThreadSafeSolver | None = None


def auto_solver_available() -> bool:
    """Check whether optional inference libraries are present without importing them."""
    return all(importlib.util.find_spec(name) is not None for name in _MODEL_MODULES)


def _get_solver() -> _ThreadSafeSolver:
    global _solver_instance
    if _solver_instance is None:
        with _solver_lock:
            if _solver_instance is None:
                from .captcha_models import BundledCaptchaSolver

                _solver_instance = _ThreadSafeSolver(BundledCaptchaSolver(), _solver_lock)
    return _solver_instance


def _parse_display_size(width: int | None, height: int | None) -> tuple[int, int] | None:
    if width is None and height is None:
        return None
    if width is None or height is None:
        raise BookingError("坐标显示宽高需同时填写或同时留空", 400)
    return (int(width), int(height))


class BookingSessionEntry:
    def __init__(self, owner: str):
        self.owner = owner
        self.client = SeatApiClient()
        self.lock = threading.Lock()
        self.touched = time.monotonic()
        self.verified_tokens: set[str] = set()

    def describe(self) -> dict:
        return {
            "configured": _is_configured(),
            "can_submit": writes_permitted(),
            "authenticated": bool(self.client.token),
            "account": self.client.username,
        }

    def close(self) -> None:
        self.verified_tokens.clear()
        self.client.close()


class BookingWorkspaces:
    """In-memory per-browser workspace pool (no credentials or tokens persisted)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, BookingSessionEntry] = {}

    @contextmanager
    def borrow(self, owner: str, key: str):
        with self._lock:
            now = time.monotonic()
            for old_key, old in list(self._entries.items()):
                if now - old.touched > SESSION_TTL and old.lock.acquire(blocking=False):
                    try:
                        old.close()
                        del self._entries[old_key]
                    finally:
                        old.lock.release()
            entry = self._entries.get(key)
            if entry is not None and entry.owner != owner:
                raise BookingError("会话归属不匹配", 403)
            if entry is None:
                if len(self._entries) >= CAPACITY:
                    raise BookingError("预约会话繁忙，请稍后重试", 429)
                entry = self._entries[key] = BookingSessionEntry(owner)
            if not entry.lock.acquire(blocking=False):
                raise BookingError("上一条预约请求仍在处理，请稍候", 429)
            entry.touched = now
        try:
            yield entry
        finally:
            entry.touched = time.monotonic()
            entry.lock.release()

    def disconnect(self, key: str) -> None:
        with self._lock:
            entry = self._entries.pop(key, None)
        if entry:
            with entry.lock:
                entry.close()

    def close(self) -> None:
        with self._lock:
            keys = list(self._entries)
        for key in keys:
            self.disconnect(key)


workspaces = BookingWorkspaces()
scheduler = BookingScheduler(client_factory=SeatApiClient, solver_factory=_get_solver)


def _is_configured() -> bool:
    try:
        seat_origin()
        return True
    except BookingError:
        return False


def register_routes(app, identity, is_https) -> None:
    router = APIRouter(prefix="/api/booking", route_class=BookingRoute)

    def require_viewer(request: Request):
        actor = identity(request)
        secure = is_https(request)
        origin = request.headers.get("origin")
        expected = ("https://" if secure else "http://") + request.headers.get("host", "")
        if origin and origin.lower() != expected.lower():
            raise BookingError("请从本站页面访问预约接口。", 403)
        return actor

    @router.get("/status")
    def status(actor: Annotated[tuple, Depends(require_viewer)]):
        uid, key, _ = actor
        with workspaces.borrow(uid, key) as entry:
            return entry.describe()

    @router.get("/capabilities")
    def capabilities(actor: Annotated[tuple, Depends(require_viewer)]):
        _ = actor
        return {
            "configured": _is_configured(),
            "can_submit": writes_permitted(),
            "auto_solver_available": auto_solver_available(),
            "default_start_time": DEFAULT_START_TIME,
            "timezone": f"UTC+{int(BEIJING_TZ.utcoffset(None).total_seconds() // 3600)}",
        }

    @router.get("/catalog")
    def catalog(actor: Annotated[tuple, Depends(require_viewer)]):
        _ = actor
        return {"campuses": list_catalog()}

    @router.post("/login/captcha")
    def login_captcha(actor: Annotated[tuple, Depends(require_viewer)]):
        uid, key, _ = actor
        with workspaces.borrow(uid, key) as entry:
            return entry.client.create_login_captcha()

    @router.post("/login")
    def login(body: BookingLoginIn, actor: Annotated[tuple, Depends(require_viewer)]):
        uid, key, _ = actor
        with workspaces.borrow(uid, key) as entry:
            entry.client.login(body.account.strip(), body.password, body.answer.strip(), body.captcha_id.strip())
            entry.client.load_user()
            return entry.describe()

    @router.post("/login/auto")
    def login_auto(body: AutoLoginIn, actor: Annotated[tuple, Depends(require_viewer)]):
        uid, key, _ = actor
        with workspaces.borrow(uid, key) as entry:
            login_cap = entry.client.create_login_captcha()
            code = _get_solver().solve_login_code(login_cap["image"])
            if not code:
                raise BookingError("自动识别登录验证码失败，请重试或改为手动输入", 502)
            entry.client.login(body.account.strip(), body.password, code, login_cap["captcha_id"])
            entry.client.load_user()
            return {**entry.describe(), "recognized_code": code}

    @router.delete("/session")
    def disconnect(actor: Annotated[tuple, Depends(require_viewer)]):
        key = actor[1]
        workspaces.disconnect(key)
        return {
            "configured": _is_configured(),
            "can_submit": writes_permitted(),
            "authenticated": False,
            "account": "",
        }

    @router.get("/filters")
    def filters(actor: Annotated[tuple, Depends(require_viewer)]):
        uid, key, _ = actor
        with workspaces.borrow(uid, key) as entry:
            return {"data": entry.client.list_filters()}

    @router.get("/buildings/{building_id}/rooms")
    def building_rooms(
        building_id: int,
        date: Annotated[str, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")],
        actor: Annotated[tuple, Depends(require_viewer)],
    ):
        uid, key, _ = actor
        with workspaces.borrow(uid, key) as entry:
            return {"rooms": entry.client.list_rooms(building_id, date)}

    @router.get("/rooms/{room_id}/layout")
    def room_layout(
        room_id: int,
        date: Annotated[str, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")],
        actor: Annotated[tuple, Depends(require_viewer)],
    ):
        uid, key, _ = actor
        with workspaces.borrow(uid, key) as entry:
            return {"data": entry.client.get_room_layout(room_id, date)}

    @router.get("/seats/{seat_id}/times")
    def seat_times(
        seat_id: int,
        date: Annotated[str, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")],
        actor: Annotated[tuple, Depends(require_viewer)],
        start_id: str | None = None,
    ):
        uid, key, _ = actor
        with workspaces.borrow(uid, key) as entry:
            starts = entry.client.get_start_times(seat_id, date)
            ends = entry.client.get_end_times(seat_id, date, start_id) if start_id is not None else []
            return {"starts": starts, "ends": ends}

    @router.post("/captcha")
    def click_captcha(actor: Annotated[tuple, Depends(require_viewer)]):
        uid, key, _ = actor
        with workspaces.borrow(uid, key) as entry:
            return entry.client.create_click_captcha()

    @router.post("/captcha/auto")
    def click_captcha_auto(
        actor: Annotated[tuple, Depends(require_viewer)],
        body: AutoCaptchaIn | None = None,
    ):
        display_size = _parse_display_size(body.display_width, body.display_height) if body else None
        uid, key, _ = actor
        with workspaces.borrow(uid, key) as entry:
            cap = entry.client.create_click_captcha()
            word_bytes = _decode_data_uri(cap["word_image"])
            bg_bytes = _decode_data_uri(cap["bg_image"])
            raw_points = _get_solver().solve_click_points(word_bytes, bg_bytes, cap["count"])
            natural_size = None
            try:
                natural_size = list(image_size_from_bytes(bg_bytes))
            except ValueError:
                natural_size = None
            if not raw_points or len(raw_points) != cap["count"]:
                return {
                    "verified": False,
                    "reason": f"内置点选模型暂不支持 {cap['count']} 字或未能输出有效坐标，请手动点选",
                    "token": cap["token"],
                    "count": cap["count"],
                    "points": [],
                    "display_points": [],
                    "natural_size": natural_size,
                    "word_image": cap["word_image"],
                    "bg_image": cap["bg_image"],
                }
            coords = raw_points
            if display_size is not None and natural_size is not None:
                coords = scale_click_points(raw_points, (natural_size[0], natural_size[1]), display_size)
            ok = entry.client.check_click_captcha(cap["token"], coords)
            if ok:
                entry.verified_tokens.add(cap["token"])
            return {
                "verified": ok,
                "reason": "" if ok else "点选验证码未通过校验，请重试或手动点选",
                "token": cap["token"],
                "count": cap["count"],
                "points": [{"x": float(x), "y": float(y)} for x, y in raw_points],
                "display_points": [{"x": float(x), "y": float(y)} for x, y in coords],
                "natural_size": natural_size,
                "word_image": cap["word_image"],
                "bg_image": cap["bg_image"],
            }

    @router.post("/captcha/check")
    def check_captcha(body: CaptchaCheckIn, actor: Annotated[tuple, Depends(require_viewer)]):
        uid, key, _ = actor
        with workspaces.borrow(uid, key) as entry:
            pts = [{"x": p.x, "y": p.y} for p in body.points]
            ok = entry.client.check_click_captcha(body.captcha_token, pts)
            if ok:
                entry.verified_tokens.add(body.captcha_token)
            return {"verified": ok}

    @router.post("/reserve")
    def reserve(body: ReserveIn, actor: Annotated[tuple, Depends(require_viewer)]):
        if not writes_permitted():
            raise BookingError("真实预约提交未开启（请设置 CAMPUS_SEAT_SUBMIT=1）", 403)
        uid, key, _ = actor
        with workspaces.borrow(uid, key) as entry:
            if body.captcha_token not in entry.verified_tokens:
                raise BookingError("请先通过点选验证码校验", 400)
            entry.verified_tokens.discard(body.captcha_token)
            result = entry.client.submit_reservation(
                body.seat_id,
                body.date,
                body.start_id,
                body.end_id,
                body.captcha_token,
            )
            return {"ok": str(result.get("status") or "").lower() == "success", "data": result}

    @router.post("/pipeline/run")
    def pipeline_run(body: PipelineRunIn, actor: Annotated[tuple, Depends(require_viewer)]):
        display_size = _parse_display_size(body.display_width, body.display_height)
        seat_id = int(body.seat_id or 0)
        campus = body.campus.strip()
        room_name = body.room_name.strip()
        seat_no = body.seat_no.strip()
        if seat_id <= 0 and not (room_name and seat_no):
            raise BookingError("请选择自习室并填写座位号，或填写座位 ID", 400)
        uid, key, _ = actor
        account = body.account.strip()
        with workspaces.borrow(uid, key) as entry:
            switching = bool(account and entry.client.username and account != entry.client.username)
            need_login = (not entry.client.token) or switching
            if need_login and not (account and body.password):
                raise BookingError("请填写学号与密码，或先在选座浏览中登录", 400)
            if switching:
                entry.verified_tokens.clear()
                entry.client.close()
                entry.client = SeatApiClient()
            req = BookingRequest(
                account=account or entry.client.username,
                password=body.password,
                date=body.date,
                seat_id=seat_id,
                start_value=body.start_value.strip(),
                end_value=body.end_value.strip(),
                display_size=display_size,
                campus=campus,
                room_name=room_name,
                seat_no=seat_no,
            )
            res = run_booking_pipeline(entry.client, req, solver=_get_solver())
            return {
                "ok": res.ok,
                "step": res.step,
                "message": res.message,
                "uncertain": res.uncertain,
                "authenticated": bool(entry.client.token),
                "account": entry.client.username,
            }

    @router.get("/tasks")
    def list_tasks(actor: Annotated[tuple, Depends(require_viewer)]):
        uid, key, _ = actor
        return {"tasks": scheduler.list_for(uid, key)}

    @router.post("/tasks")
    def create_task(body: ScheduleTaskIn, actor: Annotated[tuple, Depends(require_viewer)]):
        if not _is_configured():
            raise BookingError("未配置预约服务地址，请先设置 CAMPUS_SEAT_ORIGIN", 503)
        if not writes_permitted():
            raise BookingError("真实预约提交未开启（请设置 CAMPUS_SEAT_SUBMIT=1）", 403)
        if not auto_solver_available():
            raise BookingError("缺少自动识别依赖，请先安装 requirements-models.txt", 503)
        seat_id = int(body.seat_id or 0)
        campus = body.campus.strip()
        room_name = body.room_name.strip()
        seat_no = body.seat_no.strip()
        if seat_id <= 0 and not (room_name and seat_no):
            raise BookingError("请选择自习室并填写座位号，或填写座位 ID", 400)
        display_size = _parse_display_size(body.display_width, body.display_height)
        uid, key, _ = actor
        req = BookingRequest(
            account=body.account.strip(),
            password=body.password,
            date=body.date,
            seat_id=seat_id,
            start_value=body.start_value.strip(),
            end_value=body.end_value.strip(),
            display_size=display_size,
            campus=campus,
            room_name=room_name,
            seat_no=seat_no,
        )
        if str(body.start_time or DEFAULT_START_TIME).strip() != DEFAULT_START_TIME:
            raise BookingError("定时触发时间由服务端统一设定，不可修改", 400)
        return scheduler.schedule(uid, key, req, start_time=DEFAULT_START_TIME)

    @router.delete("/tasks/{task_id}")
    def cancel_task(task_id: str, actor: Annotated[tuple, Depends(require_viewer)]):
        uid, key, _ = actor
        return scheduler.cancel(uid, key, task_id)

    @router.get("/reservations")
    def reservations(
        actor: Annotated[tuple, Depends(require_viewer)],
        page: Annotated[int, Query(ge=1, le=50)] = 1,
        page_size: Annotated[int, Query(ge=1, le=50)] = 10,
    ):
        uid, key, _ = actor
        with workspaces.borrow(uid, key) as entry:
            return {"reservations": entry.client.list_reservations(page=page, page_size=page_size)}

    @router.delete("/reservations/{reservation_id}")
    def cancel(reservation_id: int, actor: Annotated[tuple, Depends(require_viewer)]):
        if not writes_permitted():
            raise BookingError("真实预约提交未开启（请设置 CAMPUS_SEAT_SUBMIT=1）", 403)
        uid, key, _ = actor
        with workspaces.borrow(uid, key) as entry:
            result = entry.client.cancel_reservation(reservation_id)
            return {"ok": str(result.get("status") or "").lower() == "success", "data": result}

    app.include_router(router)
