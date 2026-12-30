"""Basic linear seat-booking pipeline with a pluggable captcha solver interface.

Pipeline steps:
  1. Fetch login captcha -> invoke external solver -> authenticate for a token.
  2. Fetch user profile (user_id / username).
  3. Query available start and end time slots for the target seat and date.
  4. Fetch click captcha -> invoke external solver -> scale coordinates -> verify.
  5. Submit reservation once (gated by ``CAMPUS_SEAT_SUBMIT=1``).
  6. Return a structured ``BookingResult``.

Optional local recognition is available in ``captcha_models`` via an explicit
solver argument.
"""

from __future__ import annotations

import base64
import struct
from dataclasses import dataclass
from typing import Any, Protocol

from .catalog import resolve_seat_id
from .client import BookingError, SeatApiClient, SubmissionUncertainError, writes_permitted


class CaptchaSolver(Protocol):
    """Extension point for user-supplied captcha handling (manual input or external adapter)."""

    def solve_login_code(self, image_b64: str) -> str | None:
        """Return the login verification text, or None to abort."""

    def solve_click_points(
        self,
        word_bytes: bytes,
        bg_bytes: bytes,
        count: int,
    ) -> list[tuple[float, float]] | None:
        """Return ``count`` (x, y) pixel coordinates on ``bg_bytes``, or None to abort."""


class NoopCaptchaSolver:
    """Default placeholder solver that always declines to auto-solve captchas."""

    def solve_login_code(self, image_b64: str) -> str | None:  # noqa: ARG002
        return None

    def solve_click_points(
        self,
        word_bytes: bytes,  # noqa: ARG002
        bg_bytes: bytes,  # noqa: ARG002
        count: int,  # noqa: ARG002
    ) -> list[tuple[float, float]] | None:
        return None


@dataclass(frozen=True)
class BookingRequest:
    account: str
    password: str
    date: str
    seat_id: int
    start_value: str
    end_value: str
    display_size: tuple[int, int] | None = None
    campus: str = ""
    room_name: str = ""
    seat_no: str = ""


@dataclass(frozen=True)
class BookingResult:
    ok: bool
    step: str
    message: str
    uncertain: bool = False
    payload: dict[str, Any] | None = None


def _decode_data_uri(raw: str) -> bytes:
    body = raw.split(",", 1)[1] if raw.startswith("data:") and "," in raw else raw
    return base64.b64decode(body)


def image_size_from_bytes(data: bytes) -> tuple[int, int]:
    """Read (width, height) from basic PNG or JPEG headers without extra dependencies."""
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        width, height = struct.unpack(">II", data[16:24])
        if width > 0 and height > 0:
            return width, height
    if len(data) >= 4 and data[:2] == b"\xff\xd8":
        pos = 2
        while pos + 4 <= len(data):
            if data[pos] != 0xFF:
                break
            marker = data[pos + 1]
            pos += 2
            if marker in (0xD8, 0xD9):
                continue
            if pos + 2 > len(data):
                break
            seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
            if seg_len < 2 or pos + seg_len > len(data):
                break
            if marker in (0xC0, 0xC1, 0xC2) and seg_len >= 7:
                height, width = struct.unpack(">HH", data[pos + 3 : pos + 7])
                if width > 0 and height > 0:
                    return width, height
                break
            pos += seg_len
    raise ValueError("Unsupported or truncated image header")


def scale_click_points(
    points: list[tuple[float, float]],
    natural_size: tuple[int, int],
    display_size: tuple[int, int],
) -> list[tuple[float, float]]:
    """Scale coordinates from image pixel space to front-end display space."""
    nat_w, nat_h = natural_size
    disp_w, disp_h = display_size
    if nat_w <= 0 or nat_h <= 0 or disp_w <= 0 or disp_h <= 0:
        raise ValueError("Image and display dimensions must be positive")
    return [
        (round(float(x) * disp_w / nat_w, 1), round(float(y) * disp_h / nat_h, 1))
        for x, y in points
    ]


def select_time_slot(slots: list[dict[str, Any]], target_value: str) -> str | int | None:
    """Match an exact slot value (e.g. '09:00' or 'now') to its upstream id."""
    wanted = str(target_value or "").strip()
    for item in slots:
        if str(item.get("value") or "").strip() == wanted and item.get("id") is not None:
            return item["id"]
    return None


def run_booking_pipeline(
    client: SeatApiClient,
    request: BookingRequest,
    solver: CaptchaSolver | None = None,
) -> BookingResult:
    """Execute the single-pass basic booking sequence."""
    adapter: CaptchaSolver = NoopCaptchaSolver() if solver is None else solver

    try:
        # Step 1: Login captcha + auth
        if not client.token:
            login_cap = client.create_login_captcha()
            code = adapter.solve_login_code(login_cap["image"])
            if not code:
                return BookingResult(False, "login_captcha", "未提供登录验证码答案（需接入 solver 或手动输入）")
            client.login(request.account, request.password, code, login_cap["captcha_id"])

        # Step 2: Load user profile
        if not client.user_id:
            client.load_user()

        # Optional Step 2b: Resolve room + seat label when numeric seat_id is omitted
        seat_id = int(request.seat_id or 0)
        if seat_id <= 0:
            if not (request.room_name and request.seat_no):
                return BookingResult(False, "seat_lookup", "请填写座位 ID，或选择自习室与座位号")
            seat_id = resolve_seat_id(
                client,
                request.campus,
                request.room_name,
                request.seat_no,
                request.date,
            )

        # Step 3: Query start / end time slots
        starts = client.get_start_times(seat_id, request.date)
        start_id = select_time_slot(starts, request.start_value)
        if start_id is None:
            return BookingResult(False, "time_slots", f"未找到匹配的开始时段：{request.start_value}")

        ends = client.get_end_times(seat_id, request.date, start_id)
        end_id = select_time_slot(ends, request.end_value)
        if end_id is None:
            return BookingResult(False, "time_slots", f"未找到匹配的结束时段：{request.end_value}")

        # Step 4: Click captcha fetch + solve + verify
        click_cap = client.create_click_captcha()
        word_bytes = _decode_data_uri(click_cap["word_image"])
        bg_bytes = _decode_data_uri(click_cap["bg_image"])
        raw_points = adapter.solve_click_points(word_bytes, bg_bytes, click_cap["count"])
        if not raw_points or len(raw_points) != click_cap["count"]:
            return BookingResult(False, "click_captcha", "未提供有效的点选验证码坐标（需接入 solver 或手动输入）")

        coords = raw_points
        if request.display_size is not None:
            natural_size = image_size_from_bytes(bg_bytes)
            coords = scale_click_points(raw_points, natural_size, request.display_size)

        if not client.check_click_captcha(click_cap["token"], coords):
            return BookingResult(False, "click_captcha_check", "点选验证码校验未通过")

        # Step 5: Write gate + single reservation submission
        if not writes_permitted():
            return BookingResult(
                False,
                "submit_disabled",
                "已完成查询与验证链路，但写操作默认关闭（设置 CAMPUS_SEAT_SUBMIT=1 后允许提交）",
            )

        payload = client.submit_reservation(
            seat_id,
            request.date,
            start_id,
            end_id,
            click_cap["token"],
        )
        ok = str(payload.get("status") or "").lower() == "success"
        msg = str(payload.get("message") or ("预约成功" if ok else "预约未成功"))
        return BookingResult(ok, "submit", msg, payload=payload)

    except SubmissionUncertainError as exc:
        return BookingResult(False, "submit", str(exc), uncertain=True)
    except BookingError as exc:
        return BookingResult(False, "api_error", str(exc))
