"""Minimal HTTP client for seat-booking REST APIs.

All upstream addresses, signing keys, and credential cipher parameters are read
from environment variables. Write operations (reserve / cancel) are disabled by
default unless ``CAMPUS_SEAT_SUBMIT=1`` is set explicitly.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import uuid
from typing import Any
from urllib.parse import urlencode, urlparse

import requests

from campus_tools.privacy import redact_url_auth

DEFAULT_TIMEOUT = 10.0
FORM_CONTENT_TYPE = "application/x-www-form-urlencoded;charset=UTF-8"

RESERVATION_STATUS: dict[str, str] = {
    "RESVE": "已预约",
    "RESERVE": "已预约",
    "CHECK_IN": "履约中",
    "COMPLETE": "已履约",
    "CANCEL": "已取消",
    "INCOMPLETE": "早退",
    "MISS": "失约",
    "AWAY": "暂时离开",
    "ORDER": "预约处理中",
}


class BookingError(Exception):
    """Base error for seat-booking API interactions."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(redact_url_auth(message))
        self.status = status


class SessionExpiredError(BookingError):
    """The upstream service rejected the current token."""

    def __init__(self, message: str = "预约登录状态已失效，请重新登录"):
        super().__init__(message, status=401)


class ProtocolError(BookingError):
    """The upstream response did not match the expected JSON contract."""

    def __init__(self, message: str = "预约接口响应格式异常"):
        super().__init__(message, status=502)


class SubmissionUncertainError(BookingError):
    """A write request was dispatched but its outcome could not be confirmed."""

    def __init__(self, message: str = "提交结果未确认，请先查询我的预约核对，勿重复提交"):
        super().__init__(message, status=502)


def seat_origin() -> str:
    """Read ``CAMPUS_SEAT_ORIGIN`` and fail closed when unset or malformed."""
    raw = os.environ.get("CAMPUS_SEAT_ORIGIN", "").strip().rstrip("/")
    if not raw:
        raise BookingError("未配置预约服务地址，请先设置环境变量 CAMPUS_SEAT_ORIGIN", 503)
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise BookingError("环境变量 CAMPUS_SEAT_ORIGIN 格式无效，请填写完整 http(s):// 地址", 503)
    return f"{parsed.scheme}://{parsed.netloc}"


def writes_permitted() -> bool:
    """Write endpoints (reserve / cancel) stay disabled unless explicitly enabled."""
    return os.environ.get("CAMPUS_SEAT_SUBMIT", "0").strip() == "1"


def hmac_secret() -> str:
    """Optional HMAC-SHA256 secret read from ``CAMPUS_SEAT_HMAC_SECRET``."""
    return os.environ.get("CAMPUS_SEAT_HMAC_SECRET", "").strip()


def credential_cipher_params() -> tuple[bytes, bytes]:
    """Read 16-byte AES-128-CBC key/iv from environment variables."""
    key = os.environ.get("CAMPUS_SEAT_AES_KEY", "").encode("utf-8")
    iv = os.environ.get("CAMPUS_SEAT_AES_IV", "").encode("utf-8")
    if len(key) != 16 or len(iv) != 16:
        raise BookingError(
            "未配置有效的凭据加密参数（CAMPUS_SEAT_AES_KEY / CAMPUS_SEAT_AES_IV 需各为 16 字节）",
            503,
        )
    return key, iv


def encrypt_credential(
    plaintext: str,
    *,
    key: bytes | None = None,
    iv: bytes | None = None,
) -> str:
    """AES-128-CBC + PKCS7 credential wrapper returning base64 with ``_encrypt`` suffix."""
    resolved_key, resolved_iv = credential_cipher_params() if (key is None or iv is None) else (key, iv)
    if len(resolved_key) != 16 or len(resolved_iv) != 16:
        raise BookingError("AES-128-CBC 需要 16 字节的 key 与 iv", 500)
    try:
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:
        raise BookingError("缺少 cryptography 依赖，无法加密登录凭据", 503) from exc
    padder = padding.PKCS7(128).padder()
    padded = padder.update(plaintext.encode("utf-8")) + padder.finalize()
    encryptor = Cipher(algorithms.AES(resolved_key), modes.CBC(resolved_iv)).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(ciphertext).decode("ascii") + "_encrypt"


def build_signed_headers(token: str, method: str, *, secret: str | None = None) -> dict[str, str]:
    """Attach authorization header and optional HMAC-SHA256 request signature."""
    headers: dict[str, str] = {
        "Authorization": token or "",
        "loginType": "PC",
    }
    signing_secret = hmac_secret() if secret is None else secret
    if signing_secret:
        request_id = str(uuid.uuid4())
        request_date = str(int(time.time() * 1000))
        payload = f"seat::{request_id}::{request_date}::{method.upper()}"
        digest = hmac.new(signing_secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        headers["X-request-id"] = request_id
        headers["X-request-date"] = request_date
        headers["X-hmac-request-key"] = digest
    return headers


def decode_layout_pos(pos: str | int) -> tuple[int, int]:
    """Decode grid key encoded as ``row * 1000 + col`` into ``(row, col)``."""
    value = int(pos)
    return value // 1000, value % 1000


class SeatApiClient:
    """Stateless-config, session-scoped REST client for the basic booking flow."""

    def __init__(
        self,
        *,
        origin: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        session: requests.Session | None = None,
    ):
        self._explicit_origin = origin.rstrip("/") if origin else None
        self.timeout = float(timeout)
        self._owns_session = session is None
        self._session = session if session is not None else requests.Session()
        self._session.trust_env = False
        self._session.headers.update(
            {
                "User-Agent": "CampusStudyTools/1.0",
                "Accept": "application/json, text/plain, */*",
            }
        )
        self.token = ""
        self.user_id = ""
        self.username = ""

    @property
    def origin(self) -> str:
        return self._explicit_origin if self._explicit_origin is not None else seat_origin()

    def close(self) -> None:
        self.token = ""
        self.user_id = ""
        self.username = ""
        if self._owns_session:
            self._session.close()

    def __enter__(self) -> SeatApiClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        data: str | None = None,
        extra_headers: dict[str, str] | None = None,
        is_write: bool = False,
        signed: bool = True,
    ) -> dict[str, Any]:
        origin = self.origin
        headers = build_signed_headers(self.token, method) if signed else {"loginType": "PC"}
        headers["Referer"] = origin + "/"
        if extra_headers:
            headers.update(extra_headers)
        try:
            resp = self._session.request(
                method,
                origin + path,
                params=params,
                data=data,
                headers=headers,
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.Timeout:
            if is_write:
                raise SubmissionUncertainError("请求超时，提交结果未确认，请查询我的预约核对") from None
            raise BookingError("预约服务响应超时，请稍后重试", 504) from None
        except requests.RequestException:
            if is_write:
                raise SubmissionUncertainError("网络异常，提交结果未确认，请查询我的预约核对") from None
            raise BookingError("暂时无法连接预约服务，请稍后重试", 502) from None

        status_code = int(getattr(resp, "status_code", 0) or 0)
        if status_code in (401, 403) and not is_write:
            raise SessionExpiredError(f"会话被拒绝 (HTTP {status_code})")
        if status_code >= 400:
            if is_write:
                raise SubmissionUncertainError(f"提交返回 HTTP {status_code}，请查询我的预约核对")
            raise BookingError(f"预约服务返回 HTTP {status_code}", 502)

        try:
            payload = resp.json()
        except ValueError:
            if is_write:
                raise SubmissionUncertainError("提交响应不是有效 JSON，请查询我的预约核对") from None
            raise ProtocolError("预约接口未返回 JSON 对象") from None
        if not isinstance(payload, dict):
            if is_write:
                raise SubmissionUncertainError("提交响应结构异常，请查询我的预约核对")
            raise ProtocolError("预约接口返回的不是对象")
        if str(payload.get("code")) == "12":
            raise SessionExpiredError()
        return payload

    def _require_token(self) -> str:
        if not self.token:
            raise SessionExpiredError("请先登录预约账号")
        return self.token

    # ── 1. 登录与用户信息 ──

    def create_login_captcha(self) -> dict[str, str]:
        """GET /auth/createCaptcha -> {captcha_id, image}."""
        payload = self._request_json("GET", "/auth/createCaptcha", signed=True)
        captcha_id = str(payload.get("captchaId") or "")
        image = str(payload.get("captchaImage") or "")
        if not captcha_id or not image:
            raise ProtocolError("登录验证码接口缺少 captchaId 或 captchaImage")
        return {"captcha_id": captcha_id, "image": image}

    def login(self, account: str, password: str, answer: str, captcha_id: str) -> str:
        """GET /rest/auth with encrypted username/password headers -> session token."""
        if not (account and password and answer and captcha_id):
            raise BookingError("请提供完整的学号、密码、验证码与 captcha_id", 400)
        payload = self._request_json(
            "GET",
            "/rest/auth",
            params={"answer": answer, "captchaId": captcha_id},
            extra_headers={
                "username": encrypt_credential(account),
                "password": encrypt_credential(password),
            },
            signed=True,
        )
        if str(payload.get("status", "")).lower() != "success":
            raise BookingError(str(payload.get("message") or "登录被拒绝"), 401)
        data = payload.get("data")
        token = str(data.get("token") or "") if isinstance(data, dict) else ""
        if not token:
            raise ProtocolError("登录成功响应缺少 token")
        self.token = token
        self.username = account
        return token

    def load_user(self) -> dict[str, Any]:
        """GET /rest/v2/user?token=... -> user dict containing id and username."""
        token = self._require_token()
        payload = self._request_json("GET", "/rest/v2/user", params={"token": token})
        if str(payload.get("status", "")).lower() != "success":
            raise BookingError(str(payload.get("message") or "获取用户信息失败"), 502)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ProtocolError("用户信息响应格式异常")
        user_id = str(data.get("id") or data.get("userId") or "")
        if not user_id:
            raise ProtocolError("用户信息缺少 id 字段")
        self.user_id = user_id
        self.username = str(data.get("username") or data.get("userAccount") or self.username)
        return data

    # ── 2. 楼栋、房间、布局与时段查询 ──

    def list_filters(self) -> dict[str, Any]:
        """GET /rest/v2/free/filters -> {buildings, rooms, dates}."""
        token = self._require_token()
        payload = self._request_json("GET", "/rest/v2/free/filters", params={"token": token})
        if str(payload.get("status", "")).lower() != "success" or not isinstance(payload.get("data"), dict):
            raise BookingError(str(payload.get("message") or "读取楼栋与日期失败"), 502)
        return payload["data"]

    def list_rooms(self, building_id: int, date: str) -> list[dict[str, Any]]:
        """GET /rest/v2/room/stats2/{buildingId}/{date} -> room statistics list."""
        token = self._require_token()
        payload = self._request_json(
            "GET",
            f"/rest/v2/room/stats2/{int(building_id)}/{date}",
            params={"token": token},
        )
        if str(payload.get("status", "")).lower() != "success":
            raise BookingError(str(payload.get("message") or "读取房间列表失败"), 502)
        rows = payload.get("data") or []
        return [row for row in rows if isinstance(row, dict)]

    def get_room_layout(self, room_id: int, date: str) -> dict[str, Any]:
        """GET /rest/v2/room/layoutByDate/{roomId}/{date} -> raw room layout dict."""
        token = self._require_token()
        payload = self._request_json(
            "GET",
            f"/rest/v2/room/layoutByDate/{int(room_id)}/{date}",
            params={"id": int(room_id), "date": date, "token": token},
        )
        if str(payload.get("status", "")).lower() != "success":
            raise BookingError(str(payload.get("message") or "读取房间布局失败"), 502)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ProtocolError("房间布局响应不是对象")
        return data

    def get_start_times(self, seat_id: int, date: str) -> list[dict[str, Any]]:
        """GET /rest/v2/startTimesForSeat/{seatId}/{date} -> [{id, value}, ...]."""
        token = self._require_token()
        payload = self._request_json(
            "GET",
            f"/rest/v2/startTimesForSeat/{int(seat_id)}/{date}",
            params={"seatId": int(seat_id), "date": date, "token": token},
        )
        if str(payload.get("status", "")).lower() != "success":
            raise BookingError(str(payload.get("message") or "读取可选开始时段失败"), 502)
        data = payload.get("data") or {}
        starts = data.get("startTimes") if isinstance(data, dict) else None
        if not isinstance(starts, list):
            raise ProtocolError("开始时段响应缺少 startTimes 列表")
        return [item for item in starts if isinstance(item, dict)]

    def get_end_times(self, seat_id: int, date: str, start_id: str | int) -> list[dict[str, Any]]:
        """GET /rest/v2/endTimesForSeat/{seatId}/{date}/{startId} -> [{id, value}, ...]."""
        token = self._require_token()
        payload = self._request_json(
            "GET",
            f"/rest/v2/endTimesForSeat/{int(seat_id)}/{date}/{start_id}",
            params={"id": int(seat_id), "date": date, "start": start_id, "token": token},
        )
        if str(payload.get("status", "")).lower() != "success":
            raise BookingError(str(payload.get("message") or "读取可选结束时段失败"), 502)
        data = payload.get("data") or {}
        ends = data.get("endTimes") if isinstance(data, dict) else None
        if not isinstance(ends, list):
            raise ProtocolError("结束时段响应缺少 endTimes 列表")
        return [item for item in ends if isinstance(item, dict)]

    # ── 3. 点选验证接口（不包含自动识别）──

    def create_click_captcha(self) -> dict[str, Any]:
        """POST /cap/captcha/{token}?username=... -> {token, count, word_image, bg_image}."""
        token = self._require_token()
        payload = self._request_json(
            "POST",
            f"/cap/captcha/{token}",
            params={"username": self.username},
        )
        if str(payload.get("status") or "") != "OK":
            raise BookingError(str(payload.get("message") or "获取点选验证码失败"), 502)
        captcha_token = str(payload.get("token") or "")
        word_image = str(payload.get("wordImage") or "")
        bg_image = str(payload.get("image") or "")
        if not (captcha_token and word_image and bg_image):
            raise ProtocolError("点选验证码响应缺少必要字段")
        try:
            count = int(payload.get("wordCheckCount") or 1)
        except (TypeError, ValueError) as exc:
            raise ProtocolError("点选验证码 wordCheckCount 字段无效") from exc
        return {
            "token": captcha_token,
            "count": count,
            "word_image": word_image,
            "bg_image": bg_image,
        }

    def check_click_captcha(
        self,
        captcha_token: str,
        points: list[tuple[float, float]] | list[dict[str, float]],
    ) -> bool:
        """GET /cap/checkCaptcha?a=...&token=...&userId=...&username=..."""
        self._require_token()
        coords = [
            {"x": float(p["x"]), "y": float(p["y"])}
            if isinstance(p, dict)
            else {"x": float(p[0]), "y": float(p[1])}
            for p in points
        ]
        encoded = base64.b64encode(json.dumps(coords).encode("utf-8")).decode("ascii")
        payload = self._request_json(
            "GET",
            "/cap/checkCaptcha",
            params={
                "a": encoded,
                "token": captcha_token,
                "userId": self.user_id,
                "username": self.username,
            },
        )
        return str(payload.get("status") or "") == "OK"

    # ── 4. 预约提交、查询与取消（写操作默认关闭）──

    def submit_reservation(
        self,
        seat_id: int,
        date: str,
        start_id: str | int,
        end_id: str | int,
        captcha_token: str,
    ) -> dict[str, Any]:
        """POST /rest/v2/freeBook?token=... (gated by ``CAMPUS_SEAT_SUBMIT=1``)."""
        if not writes_permitted():
            raise BookingError("当前仅开放查询框架，实际预约提交已关闭（设置 CAMPUS_SEAT_SUBMIT=1 后启用）", 403)
        token = self._require_token()
        if not self.user_id:
            raise BookingError("缺少 user_id，请先调用 load_user()", 400)
        if not captcha_token:
            raise BookingError("缺少已校验的验证码令牌", 400)
        body = urlencode(
            {
                "startTime": start_id,
                "endTime": end_id,
                "seat": int(seat_id),
                "date": date,
                "userId": self.user_id,
                "username": self.username,
                "authid": captcha_token,
            }
        )
        return self._request_json(
            "POST",
            "/rest/v2/freeBook",
            params={"token": token},
            data=body,
            extra_headers={"Content-Type": FORM_CONTENT_TYPE},
            is_write=True,
        )

    def list_reservations(self, page: int = 1, page_size: int = 10) -> list[dict[str, Any]]:
        """GET /rest/v2/history/{page}/{pageSize}?token=... -> reservation rows."""
        self._require_token()
        payload = self._request_json(
            "GET",
            f"/rest/v2/history/{int(page)}/{int(page_size)}",
            params={"token": self.token},
        )
        if str(payload.get("status", "")).lower() != "success":
            raise BookingError(str(payload.get("message") or "读取预约记录失败"), 502)
        data = payload.get("data") or {}
        rows = data.get("reservations") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise ProtocolError("预约记录响应缺少 reservations 列表")
        return [row for row in rows if isinstance(row, dict)]

    def cancel_reservation(self, reservation_id: int) -> dict[str, Any]:
        """GET /rest/v2/cancel/{id}?token=... (gated by ``CAMPUS_SEAT_SUBMIT=1``)."""
        if not writes_permitted():
            raise BookingError("当前仅开放查询框架，实际取消操作已关闭（设置 CAMPUS_SEAT_SUBMIT=1 后启用）", 403)
        token = self._require_token()
        return self._request_json(
            "GET",
            f"/rest/v2/cancel/{int(reservation_id)}",
            params={"token": token},
            is_write=True,
        )
