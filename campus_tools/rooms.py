"""URP 教务空教室查询：独立内存教务会话、防锁号冷却与手填验证码登录。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlparse

import requests

ROOM_INDEX = "/student/teachingResources/freeClassroom"
ROOM_SEARCH = "/student/teachingResources/freeClassroomQuery"
SESSION_TTL = 30 * 60
CAPACITY = 128
LOGIN_FAIL_LIMIT = 3
LOGIN_COOLDOWN_SECONDS = 10 * 60
LOGIN_FAIL_WINDOW = 30 * 60


class PortalError(Exception):
    def __init__(self, message: str, status: int = 502, extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.extra = dict(extra) if extra else {}


def portal_origin() -> str:
    """读取环境变量 CAMPUS_JW_ORIGIN，未配置时 fail-closed 报错。"""
    raw = os.environ.get("CAMPUS_JW_ORIGIN", "").strip().rstrip("/")
    if not raw:
        raise PortalError("未配置教务系统地址，请先设置环境变量 CAMPUS_JW_ORIGIN", 503)
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise PortalError("环境变量 CAMPUS_JW_ORIGIN 格式无效，请填写完整 http(s):// 地址", 503)
    return f"{parsed.scheme}://{parsed.netloc}"


def building_allowlist() -> dict[str, frozenset[str]]:
    """可选：读取 CAMPUS_STUDY_BUILDINGS（JSON 对象，按校区编码白名单过滤教学楼）。"""
    raw = os.environ.get("CAMPUS_STUDY_BUILDINGS", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, frozenset[str]] = {}
    for k, v in parsed.items():
        if isinstance(v, list):
            out[str(k)] = frozenset(str(x) for x in v)
    return out


def _wait_label(seconds: int) -> str:
    secs = max(1, int(seconds))
    mins, rem = divmod(secs, 60)
    if mins and rem:
        return f"{mins} 分 {rem} 秒"
    if mins:
        return f"{mins} 分钟"
    return f"{rem} 秒"


def _remaining_tries(html: str) -> int | None:
    match = re.search(r"剩余\s*(\d+)\s*次(?:机会)?", html or "")
    if not match:
        return None
    try:
        value = int(match[1])
    except ValueError:
        return None
    return value if 0 <= value <= 20 else None


class SignInCooldown:
    """教务密码防锁号保护：连续失败达到上限或提示剩余 <= 2 次时强制冷却。"""

    def __init__(
        self,
        *,
        limit: int = LOGIN_FAIL_LIMIT,
        cooldown_seconds: int = LOGIN_COOLDOWN_SECONDS,
        window_seconds: int = LOGIN_FAIL_WINDOW,
    ):
        self.limit = limit
        self.cooldown_seconds = cooldown_seconds
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._records: dict[tuple[str, str], dict] = {}

    def _identity_pair(self, owner: str, account: str) -> tuple[str, str]:
        return (str(owner or "").strip(), str(account or "").strip())

    def _drop_stale_entries(self, now: float) -> None:
        for key, rec in list(self._records.items()):
            until = rec.get("cooldown_until", 0.0)
            if until and now >= until or not until and now - rec.get("updated", 0.0) > self.window_seconds:
                del self._records[key]

    def cooldown_state(self, owner: str, account: str) -> dict:
        key = self._identity_pair(owner, account)
        if not key[1]:
            return {
                "cooling_down": False,
                "cooldown_seconds": 0,
                "failures": 0,
                "limit": self.limit,
                "remaining_attempts": self.limit,
            }
        now = time.monotonic()
        with self._lock:
            self._drop_stale_entries(now)
            rec = self._records.get(key)
            if not rec:
                return {
                    "cooling_down": False,
                    "cooldown_seconds": 0,
                    "failures": 0,
                    "limit": self.limit,
                    "remaining_attempts": self.limit,
                }
            until = rec.get("cooldown_until", 0.0)
            wait = max(0, int(until - now + 0.999)) if until > now else 0
            failures = int(rec.get("failures", 0))
            return {
                "cooling_down": wait > 0,
                "cooldown_seconds": wait,
                "failures": failures,
                "limit": self.limit,
                "remaining_attempts": 0 if wait > 0 else max(0, self.limit - failures),
            }

    def require_available(self, owner: str, account: str) -> None:
        state = self.cooldown_state(owner, account)
        if state["cooling_down"]:
            wait_text = _wait_label(state["cooldown_seconds"])
            raise PortalError(
                f"为防止教务账号被锁定，该账号已进入登录冷却，请 {wait_text} 后再试。"
                "请先前往教务系统官网核对学号和密码。",
                429,
                extra=state,
            )

    def note_rejection(
        self,
        owner: str,
        account: str,
        *,
        school_remaining: int | None = None,
        locked: bool = False,
    ) -> dict:
        key = self._identity_pair(owner, account)
        now = time.monotonic()
        with self._lock:
            self._drop_stale_entries(now)
            rec = self._records.get(key)
            if not rec:
                rec = {"failures": 0, "cooldown_until": 0.0, "updated": now}
                self._records[key] = rec
            rec["failures"] = int(rec.get("failures", 0)) + 1
            rec["updated"] = now
            trigger_cooldown = (
                locked or rec["failures"] >= self.limit or (school_remaining is not None and school_remaining <= 2)
            )
            if trigger_cooldown:
                rec["cooldown_until"] = now + self.cooldown_seconds
            until = rec.get("cooldown_until", 0.0)
            wait = max(0, int(until - now + 0.999)) if until > now else 0
            failures = rec["failures"]
            result = {
                "cooling_down": wait > 0,
                "cooldown_seconds": wait,
                "failures": failures,
                "limit": self.limit,
                "remaining_attempts": 0 if wait > 0 else max(0, self.limit - failures),
            }
            if school_remaining is not None:
                result["school_remaining"] = school_remaining
            return result

    def note_acceptance(self, owner: str, account: str) -> None:
        key = self._identity_pair(owner, account)
        with self._lock:
            self._records.pop(key, None)

    def clear_history(self) -> None:
        with self._lock:
            self._records.clear()


sign_in_limits = SignInCooldown()


class _PortalMarkup(HTMLParser):
    def __init__(self, html: str):
        super().__init__()
        self.inputs: dict[str, str] = {}
        self.inputs_by_id: dict[str, str] = {}
        self.selects: dict[str, list[dict]] = {}
        self.text: list[str] = []
        self._select = ""
        self._option: dict | None = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "input":
            if a.get("name"):
                self.inputs[a["name"]] = a.get("value", "")
            if a.get("id"):
                self.inputs_by_id[a["id"]] = a.get("value", "")
        if tag == "select":
            self._select = a.get("name", "")
            self.selects[self._select] = []
        if tag == "option" and self._select:
            self._option = {"value": a.get("value", ""), "label": ""}

    def handle_data(self, data):
        self.text.append(data)
        if self._option is not None:
            self._option["label"] += data

    def handle_endtag(self, tag):
        if tag == "option" and self._option is not None:
            self._option["label"] = self._option["label"].strip()
            self.selects[self._select].append(self._option)
            self._option = None
        if tag == "select":
            self._select = ""


def _digest_piece(text: str, challenge: str = "") -> str:
    if challenge:
        text = f"{text}{{{challenge}}}"
    return hashlib.md5(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def build_login_field(password: str, token: str = "", encode_type: str = "md5") -> str:
    """Read the site-specific suffix locally before sending any login request."""
    mode = encode_type.lower()
    setting = {"sm3": "CAMPUS_JW_SM3_SALT", "md5": "CAMPUS_JW_MD5_SALT"}.get(mode)
    if not setting:
        raise PortalError("教务登录方式暂不支持。", 503)
    suffix = os.environ.get(setting, "")
    if not suffix.strip():
        raise PortalError(f"未配置本地教务参数 {setting}，本次未提交登录。", 503)
    if mode == "sm3":
        primary = hashlib.new("sm3", (password + suffix).encode("utf-8")).hexdigest()
    else:
        primary = _digest_piece(password + suffix)
    legacy = _digest_piece(password)
    return _digest_piece(primary, token) + "*" + _digest_piece(legacy, token)


def _embedded_list(html: str, name: str):
    match = re.search(r"\bvar\s+" + re.escape(name) + r"\s*=\s*'([^']*)'", html)
    if not match:
        raise PortalError("教务页面结构已变化，暂时无法读取查询选项")
    try:
        return json.loads(match[1])
    except ValueError:
        raise PortalError("教务系统返回的查询选项无法解析") from None


def read_room_filters(index: str, custom: str) -> dict:
    page = _PortalMarkup(custom)
    try:
        campuses = [
            {"value": str(c["campusNumber"]), "label": c["campusName"]} for c in _embedded_list(index, "xqList")
        ]
        raw_buildings = _embedded_list(index, "buildings")[0]
        buildings = {
            str(k): [
                {
                    "value": str(b["id"]["teachingBuildingNumber"]),
                    "label": b["teachingBuildingName"],
                }
                for b in v
            ]
            for k, v in raw_buildings.items()
        }
        terms = [t for t in page.selects["executiveEducationPlanNumber"] if t["value"]]
    except (KeyError, TypeError, IndexError):
        raise PortalError("教务页面结构已变化，暂时无法读取查询选项") from None
    if not campuses or not terms:
        raise PortalError("教务系统未返回可用的校区或学期")
    text = " ".join(page.text)
    term_match = re.search(r"(\d{4}-\d{4})\s*(春|秋)\s*第\s*(\d+)\s*周", text)
    current_term = next(
        (t["value"] for t in terms if term_match and term_match[1] in t["label"] and term_match[2] in t["label"]),
        "",
    )
    if not current_term:
        raise PortalError("无法确定教务当前学期，请稍后重试")
    sections = re.search(r'"tjc"\s*:\s*(\d+)', custom)
    weeks = re.search(r'"zs"\s*:\s*(\d+)', custom)
    if not sections or not weeks:
        raise PortalError("教务系统未返回教学周和节次设置")
    now = datetime.now(timezone(timedelta(hours=8)))
    return {
        "campuses": campuses,
        "buildings": buildings,
        "terms": terms,
        "current_term": current_term,
        "current_week": int(term_match[3]),
        "weekday": now.isoweekday(),
        "today": now.date().isoformat(),
        "sections": int(sections[1]),
        "weeks": int(weeks[1]),
    }


class PortalConnection:
    def __init__(self):
        self.http = requests.Session()
        self.http.headers.update({"User-Agent": "CampusStudyTools/1.0"})
        self.lock = threading.Lock()
        self.touched = time.monotonic()
        self.token = ""
        self.encode_type = "md5"
        self.account = ""
        self.metadata: dict | None = None

    def close(self):
        self.http.cookies.clear()
        self.http.close()
        self.token = self.account = ""
        self.encode_type = "md5"
        self.metadata = None

    def _send(self, method, path, **kwargs):
        origin = portal_origin()
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.setdefault("Referer", origin + ROOM_INDEX + "/index")
        try:
            response = self.http.request(
                method,
                origin + path,
                headers=headers,
                timeout=kwargs.pop("timeout", (8, 25)),
                **kwargs,
            )
            response.raise_for_status()
        except requests.Timeout:
            raise PortalError("教务系统响应超时，请稍后重试", 504) from None
        except requests.RequestException:
            raise PortalError("暂时无法连接教务系统，请稍后重试") from None
        response.encoding = "utf-8"
        return response

    def _signed_in_request(self, method, path, **kwargs):
        r = self._send(method, path, **kwargs)
        if "/login" in urlparse(r.url).path or "j_spring_security_check" in r.text:
            self.account = ""
            self.metadata = None
            self.token = ""
            raise PortalError("教务登录已过期，请重新登录", 409)
        return r

    def describe(self):
        return {
            "authenticated": bool(self.account),
            "account": self.account,
            "metadata": self.metadata,
        }

    def _restrict_buildings(self):
        if self.metadata is None:
            return
        allowed = building_allowlist()
        if not allowed:
            return
        self.metadata["buildings"] = {
            campus: [b for b in buildings if b["value"] in allowed.get(campus, frozenset())]
            for campus, buildings in self.metadata["buildings"].items()
        }

    def load_challenge(self):
        """获取图形验证码原图（纯手动输入，不包含自动识别）。"""
        if self.account:
            return self.describe()
        self.token = ""
        self.encode_type = "md5"
        page = _PortalMarkup(self._send("GET", "/login").text)
        self.token = page.inputs.get("tokenValue", "")
        self.encode_type = page.inputs_by_id.get("loginEncodeType", "md5").strip().lower() or "md5"
        if not self.token:
            raise PortalError("教务登录页面暂不可用，请稍后重试")
        r = self._send("GET", "/img/captcha.jpg", params={"_": time.time_ns()})
        if not r.headers.get("Content-Type", "").lower().startswith("image/"):
            raise PortalError("教务验证码加载失败，请刷新重试")
        encoded = base64.b64encode(r.content).decode("ascii")
        return {**self.describe(), "captcha": "data:image/jpeg;base64," + encoded}

    def authenticate(self, account: str, password: str, captcha: str, *, owner: str = ""):
        sign_in_limits.require_available(owner, account)
        if not self.token:
            raise PortalError("请先加载验证码再登录", 400)
        token = self.token
        login_field = build_login_field(password, token, self.encode_type)
        self.token = ""
        self.encode_type = "md5"
        r = self._send(
            "POST",
            "/j_spring_security_check",
            data={
                "lang": "zh",
                "tokenValue": token,
                "j_username": account,
                "j_password": login_field,
                "j_captcha": captcha,
            },
        )
        code = parse_qs(urlparse(r.url).available_rooms).get("errorCode", [""])[0]
        if code or "/login" in urlparse(r.url).path or "j_spring_security_check" in r.text:
            self.account = ""
            self.metadata = None
            if code in ("badCaptcha", "invalidCaptcha"):
                raise PortalError("验证码错误或已失效，请刷新后重试", 400)
            school_remaining = _remaining_tries(r.text)
            state = sign_in_limits.note_rejection(
                owner,
                account,
                school_remaining=school_remaining,
                locked=(code == "locked"),
            )
            if state["cooling_down"]:
                wait_text = _wait_label(state["cooldown_seconds"])
                if code == "locked":
                    msg = (
                        f"教务账号已被系统暂时锁定，本工具已进入 {wait_text} 冷却。"
                        "请先前往教务系统官网核对账号状态与密码后再试。"
                    )
                elif school_remaining is not None and school_remaining <= 2:
                    msg = (
                        f"学号或教务密码错误（教务系统提示仅剩 {school_remaining} 次机会）。"
                        f"为防止账号被锁定，已强制冷却 {wait_text}，请先前往教务官网核对后再试。"
                    )
                else:
                    msg = (
                        f"学号或教务密码已连续失败 {state['failures']} 次，为防止账号被锁定，"
                        f"已强制冷却 {wait_text}。请先前往教务系统官网核对学号和密码后再试。"
                    )
                raise PortalError(msg, 429, extra=state)
            base_msg = (
                "学号或教务密码错误"
                if code == "badCredentials" or "密码错误" in r.text
                else "教务登录失败，请检查学号和密码"
            )
            parts = [base_msg]
            if school_remaining is not None:
                parts.append(f"教务系统提示剩余 {school_remaining} 次机会")
            parts.append(
                f"本工具还可尝试 {state['remaining_attempts']} 次（连续失败 {state['limit']} 次将冷却 10 分钟）"
            )
            raise PortalError("；".join(parts), 400, extra=state)
        sign_in_limits.note_acceptance(owner, account)
        self.account = account
        return self.refresh_filters()

    def refresh_filters(self):
        if not self.account:
            return self.describe()
        index = self._signed_in_request("GET", ROOM_INDEX + "/index").text
        custom = self._signed_in_request("GET", ROOM_SEARCH + "/custom").text
        self.metadata = read_room_filters(index, custom)
        self._restrict_buildings()
        return self.describe()

    def available_rooms(self, filters: dict):
        if not self.account:
            raise PortalError("请先登录教务系统", 409)
        if self.metadata is None:
            self.refresh_filters()
        self._restrict_buildings()
        meta = self.metadata
        campus, building, term = filters["campus"], filters["building"], filters["term"]
        if campus not in {c["value"] for c in meta["campuses"]}:
            raise PortalError("请选择有效校区", 400)
        if building and building not in {b["value"] for b in meta["buildings"].get(campus, [])}:
            raise PortalError("所选教学楼不属于当前校区", 400)
        if term not in {t["value"] for t in meta["terms"]}:
            raise PortalError("请选择有效学期", 400)
        if not (
            1 <= filters["week"] <= meta["weeks"]
            and 1 <= filters["weekday"] <= 7
            and 1 <= filters["start"] <= filters["end"] <= meta["sections"]
        ):
            raise PortalError("请检查教学周、星期及起止节次", 400)
        data = {
            "executiveEducationPlanNumber": term,
            "codeCampusListNumber": campus,
            "weeks": str(filters["week"]),
            "wSection": ",".join(f"{filters['weekday']}/{s}" for s in range(filters["start"], filters["end"] + 1)),
            "pageNum": filters["page"],
            "pageSize": 20,
        }
        if building:
            data["teaNum"] = building
        else:
            data["teaNum"] = [b["value"] for b in meta["buildings"].get(campus, [])]
            if not data["teaNum"]:
                return {
                    "rows": [],
                    "total": 0,
                    "page": filters["page"],
                    "page_size": 20,
                    "filters": filters,
                    "metadata": meta,
                    "queried_at": datetime.now(timezone(timedelta(hours=8))).isoformat(),
                }
        r = self._signed_in_request("POST", ROOM_SEARCH + "/search", data=data)
        try:
            payload = r.json()[0]
            records = payload["records"]
            total = int(payload["pageContext"]["totalCount"])
            if not isinstance(records, list) or total < 0:
                raise ValueError
            rows = [
                {
                    "campus": str(row["campusName"]),
                    "building": str(row["teachingBuildingName"]),
                    "room": str(row["classroomName"]),
                    "type": str(row.get("classroomTypeName") or "—"),
                    "seats": row.get("classNumberOfSeats"),
                    "floor": str(row.get("szlc") or "—"),
                }
                for row in records
            ]
        except (ValueError, TypeError, KeyError, IndexError):
            raise PortalError("教务系统返回了异常查询结果，请稍后重试") from None
        return {
            "rows": rows,
            "total": total,
            "page": filters["page"],
            "page_size": 20,
            "filters": filters,
            "metadata": self.metadata,
            "queried_at": datetime.now(timezone(timedelta(hours=8))).isoformat(),
        }


class PortalPool:
    """按 Web 会话隔离的内存教务会话池；登出或闲置后自动释放。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._sessions: dict[str, PortalConnection] = {}

    @contextmanager
    def borrow(self, key: str):
        with self._lock:
            now = time.monotonic()
            for old_key, old in list(self._sessions.items()):
                if now - old.touched > SESSION_TTL and old.lock.acquire(blocking=False):
                    try:
                        old.close()
                        del self._sessions[old_key]
                    finally:
                        old.lock.release()
            session = self._sessions.get(key)
            if session is None:
                if len(self._sessions) >= CAPACITY:
                    raise PortalError("教务查询繁忙，请稍后重试", 429)
                session = self._sessions[key] = PortalConnection()
            if not session.lock.acquire(blocking=False):
                raise PortalError("上一条教务请求仍在处理，请稍候", 429)
            session.touched = now
        try:
            yield session
        finally:
            session.touched = time.monotonic()
            session.lock.release()

    def disconnect(self, key: str):
        with self._lock:
            session = self._sessions.pop(key, None)
        if session:
            with session.lock:
                session.close()

    def close(self):
        with self._lock:
            keys = list(self._sessions)
        for key in keys:
            self.disconnect(key)


connections = PortalPool()
