"""Pure HTTP API client for MyCOS-compatible course evaluations (no browser dependency)."""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import time
from contextlib import suppress
from dataclasses import dataclass
from html import unescape
from urllib.parse import urlsplit
from uuid import uuid4

import requests

from .surveys import FeedbackError, answers_match, compact_label, decode_survey, writes_permitted

EXPIRED = "评教登录已失效，请重新验证账号。"
CHANGED = "任务或页面已变化，请刷新后核对。"
UNCONFIRMED = "未确认提交结果，请在官网核对，不要重复提交。"


def feedback_origin() -> str:
    raw = os.environ.get("CAMPUS_EVAL_ORIGIN", "").strip().rstrip("/")
    if not raw:
        raise FeedbackError("未配置评教平台地址，请先设置环境变量 CAMPUS_EVAL_ORIGIN。", 503)
    parts = urlsplit(raw)
    if parts.scheme != "https" or not parts.netloc:
        raise FeedbackError("环境变量 CAMPUS_EVAL_ORIGIN 必须为合法 https:// 地址。", 503)
    return f"https://{parts.netloc}"


def institution_id() -> str:
    return os.environ.get("CAMPUS_UNIVERSITY_CODE", "").strip()


def request_key() -> bytes:
    raw = os.environ.get("CAMPUS_EVAL_AES_KEY", "").encode("utf-8")
    if len(raw) not in (16, 24, 32):
        raise FeedbackError("未配置有效的评教加密参数（CAMPUS_EVAL_AES_KEY）。", 503)
    return raw


def payload_trailer() -> str:
    return os.environ.get("CAMPUS_EVAL_BODY_SUFFIX", "")


def credential_separator() -> str:
    return os.environ.get("CAMPUS_EVAL_PASSWORD_SEP", "")


EVA_FINAL = 1
SUBJECT_FEEDBACK = 0
SUBJECT_SINGLE = 1
SUBJECT_UEDITO = 4

_HTML_TAG = re.compile(r"<[^>]+>")


def belongs_to_provider(url: str) -> bool:
    try:
        expected = urlsplit(feedback_origin()).netloc
    except FeedbackError:
        return False
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.netloc == expected


def transport_available() -> bool:
    """True when the lightweight HTTP + AES dependencies are importable."""
    try:
        from cryptography.hazmat.primitives import padding as _padding  # noqa: F401
        from cryptography.hazmat.primitives.ciphers import Cipher as _cipher  # noqa: F401

        return True
    except ImportError:
        pass
    try:
        from Crypto.Cipher import AES as _aes  # noqa: F401

        return True
    except ImportError:
        return False


def seal_request_body(plaintext: str, key: bytes | None = None, suffix: str | None = None) -> str:
    """AES-ECB + PKCS7 envelope helper compatible with MyCOS JSON endpoints."""
    resolved_key = request_key() if key is None else key
    resolved_suffix = payload_trailer() if suffix is None else suffix
    raw = (plaintext + resolved_suffix).encode("utf-8")
    try:
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        padder = padding.PKCS7(128).padder()
        padded = padder.update(raw) + padder.finalize()
        encryptor = Cipher(algorithms.AES(resolved_key), modes.ECB()).encryptor()
        encrypted = encryptor.update(padded) + encryptor.finalize()
    except ImportError:
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import pad

        encrypted = AES.new(resolved_key, AES.MODE_ECB).encrypt(pad(raw, AES.block_size))
    return base64.b64encode(encrypted).decode("ascii")


def encode_login_value(text: str, public_key_hex: str, public_value_hex: str) -> str:
    """Encode the PKCS#1 v1.5 blocks in the byte order required by the provider."""
    exp = int(public_key_hex, 16)
    mod = int(public_value_hex, 16)
    num_words = (mod.bit_length() + 15) // 16
    digit_size = num_words * 2
    chunk_size = digit_size - 11
    if chunk_size <= 0:
        raise FeedbackError("评教加密参数异常，请稍后重试。", 502)
    data = text.encode("utf-8")
    chunks = []
    for offset in range(0, len(data) or 1, chunk_size):
        piece = data[offset : offset + chunk_size]
        block = bytearray(digit_size)
        for i, byte in enumerate(reversed(piece)):
            block[i] = byte
        block[len(piece)] = 0
        pad_len = max(8, digit_size - 3 - len(piece))
        for i in range(pad_len):
            block[len(piece) + 1 + i] = secrets.randbelow(254) + 1
        block[digit_size - 2] = 2
        block[digit_size - 1] = 0
        val = pow(int.from_bytes(block, "little"), exp, mod)
        hex_len = max(1, (val.bit_length() + 15) // 16) * 4
        chunks.append(f"{val:0{hex_len}x}")
    return " ".join(chunks)


def readable_label(value: object) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _HTML_TAG.sub("", unescape(value))
    return " ".join(cleaned.split())


def _field_property(item: dict) -> dict:
    props = item.get("Props") or {}
    raw = props.get("CustomAttr")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            raise FeedbackError("问卷属性异常，请在官网核对。") from None
        if not isinstance(parsed, dict):
            raise FeedbackError("问卷属性异常，请在官网核对。")
        return parsed
    return {}


def _mandatory_field(item: dict, subj_type: int) -> bool:
    attr = _field_property(item)

    def as_switch(value):
        if type(value) in (int, bool, str):
            text = str(value).strip().lower()
            if text in ("1", "true"):
                return True
            if text in ("0", "false"):
                return False
        raise FeedbackError("必填标记不明确，请在官网核对。")

    required = as_switch(item["IsRequired"]) if item.get("IsRequired") is not None else None
    if attr.get("IsAllowNull") is not None:
        inferred = not as_switch(attr["IsAllowNull"])
        if required is not None and inferred != required:
            raise FeedbackError("必填标记冲突，请在官网核对。")
        return inferred
    if required is not None:
        return required
    return subj_type == SUBJECT_FEEDBACK or subj_type == SUBJECT_SINGLE


def _response_choices(item: dict) -> list[dict]:
    props = item.get("Props") or {}
    items = props.get("Items") or {}
    options = items.get("Options") or []
    return [opt for opt in options if isinstance(opt, dict) and not opt.get("IsHide")]


def _question_label(item: dict) -> str:
    parts = [
        readable_label(item.get("Tag") or ""),
        readable_label(item.get("Title") or item.get("Name") or ""),
    ]
    return " ".join(p for p in parts if p)


def _linked_entries(entries):
    """Pin subject and choice identities without retaining the raw questionnaire."""
    result = []
    seen = set()
    for entry in entries:
        subject = entry["item"].get("Id")
        ids = tuple(opt.get("Id") for opt in entry["options"])
        if (
            any(type(v) not in (str, int) or v == "" for v in (subject, *ids))
            or subject in seen
            or len(set(ids)) != len(ids)
        ):
            raise FeedbackError("题目或选项编号异常，请在官网核对。")
        seen.add(subject)
        result.append((subject, ids))
    return tuple(result)


def unpack_questionnaire(data: dict) -> tuple[dict, list[dict], list[dict]]:
    """Convert MyCOS GetFinalQuestionnaireAsync JSON into the survey reader schema."""
    raw_items = data.get("Items") if isinstance(data, dict) else None
    if not isinstance(raw_items, list):
        raise FeedbackError("问卷结构异常，请在官网核对。")
    radio_items: list[dict] = []
    text_items: list[dict] = []
    groups: list[dict] = []
    texts: list[dict] = []
    other = 0
    seen_text = False
    for item in raw_items:
        if not isinstance(item, dict):
            other += 1
            continue
        subj_type = item.get("SubjectType")
        if subj_type == SUBJECT_SINGLE:
            if seen_text:
                other += 1
            options = _response_choices(item)
            existing = item.get("ItemAnswers") or []
            if (
                not isinstance(existing, list)
                or len(existing) > 1
                or any(not isinstance(a, dict) or type(a.get("OptionId")) not in (str, int) for a in existing)
            ):
                raise FeedbackError("原答案结构异常，请在官网核对。")
            selected = [idx for idx, opt in enumerate(options) if existing and opt.get("Id") == existing[0]["OptionId"]]
            if existing and len(selected) != 1:
                raise FeedbackError("原选项已失效，请在官网核对。")
            groups.append(
                {
                    "title": _question_label(item),
                    "required": _mandatory_field(item, subj_type),
                    "disabled": bool(item.get("Disabled") or item.get("IsReadOnly")),
                    "options": [readable_label(opt.get("Title") or opt.get("Text") or "") for opt in options],
                    "selected": selected,
                }
            )
            radio_items.append({"item": item, "options": options})
        elif subj_type in (SUBJECT_FEEDBACK, SUBJECT_UEDITO):
            seen_text = True
            required = _mandatory_field(item, subj_type)
            options = _response_choices(item)
            existing_text = ""
            if required:
                if len(options) != 1:
                    raise FeedbackError("必填反馈栏结构异常，请在官网核对。")
                answers = item.get("ItemAnswers") or []
                if not isinstance(answers, list) or len(answers) > 1 or (answers and not isinstance(answers[0], dict)):
                    raise FeedbackError("原反馈内容异常，请在官网核对。")
                if answers:
                    raw_val = answers[0].get("ItemValue")
                    if raw_val is not None and not isinstance(raw_val, str):
                        raise FeedbackError("原反馈内容异常，请在官网核对。")
                    existing_text = raw_val or ""
            texts.append(
                {
                    "title": _question_label(item),
                    "required": required,
                    "disabled": bool(item.get("Disabled") or item.get("IsReadOnly")),
                    "value": existing_text,
                }
            )
            if required:
                text_items.append({"item": item, "options": options})
        elif subj_type == 9:
            # Pure display text / section header (not an input).
            continue
        else:
            other += 1
    return {"groups": groups, "texts": texts, "other": other}, radio_items, text_items


@dataclass(frozen=True)
class FeedbackPeriod:
    task_id: str
    questionnaire_id: int | str
    title: str
    semester: str
    start: str
    end: str
    done: int
    total: int


@dataclass(frozen=True)
class TeachingAssignment:
    task: FeedbackPeriod
    name: str
    course_code: str
    questionnaire_id: int | str


@dataclass(frozen=True)
class ReviewTarget:
    course: TeachingAssignment
    teacher: str
    detail_id: int | str
    questionnaire_id: int | str
    questionnaire_type: int
    type_code: str
    version: int
    fields: list[dict]
    bindings: tuple
    before: list[str]
    kind: str


class FeedbackGateway:
    """Maintain a single in-memory connection to the feedback provider."""

    def __init__(self, http: requests.Session | None = None):
        self.http = http or requests.Session()
        self.token = ""
        self.user_code = ""
        self.university_code = institution_id()
        self.semester = ""
        self.client_id = uuid4().hex
        self.pub_key = ""
        self.pub_value = ""
        self.tasks: dict[str, FeedbackPeriod] = {}
        self.courses: dict[str, TeachingAssignment] = {}
        self.targets: dict[str, ReviewTarget] = {}
        self.attempted: set[tuple[str, str, str]] = set()
        self._closed = False

    def dispatch(self, cmd: str, *args):
        handlers = {
            "login": self.authenticate,
            "tasks": self.available_periods,
            "courses": self.teaching_assignments,
            "inspect": self.review_course,
            "submit": self.send_review,
        }
        return handlers[cmd](*args)

    def close(self):
        self._closed = True
        self.token = self.user_code = self.university_code = ""
        self.pub_key = self.pub_value = ""
        self.tasks.clear()
        self.courses.clear()
        self.targets.clear()
        with suppress(requests.RequestException, OSError):
            self.http.close()

    def _resolve_url(self, api_name: str, service_type: str | None) -> str:
        origin = feedback_origin()
        if service_type == "apiservice":
            url = f"{origin}/apiservice/{api_name}"
        elif service_type == "questionnaire":
            url = f"{origin}/questionnaire/{api_name}"
        else:
            url = f"{origin}/service/apis.do?ApiName={api_name}"
        if not belongs_to_provider(url):
            raise FeedbackError("评教服务地址异常。", 403)
        return url

    def _exchange(
        self,
        api_name: str,
        params: dict | None = None,
        *,
        service_type: str | None = None,
        page_context: dict | None = None,
        timeout: float = 15.0,
    ):
        if self._closed:
            raise FeedbackError(EXPIRED, 410)
        url = self._resolve_url(api_name, service_type)
        req_params = dict(params or {})
        extra_sys = req_params.pop("SystemParams", None) or {}
        system_params = {
            "DegreeLevel": 0,
            "UniversityCode": self.university_code,
            "ApiName": api_name,
            "ClientTime": time.strftime("%Y-%m-%d %H:%M:%S"),
            "ClientId": self.client_id,
            "ClientType": 0,
            **(extra_sys if isinstance(extra_sys, dict) else {}),
            "RequestOriginPageAddress": (
                f"{feedback_origin()}/index.html?v=4.9.0#/user/login"
                if api_name.startswith("Login/")
                else f"{feedback_origin()}/index.html?v=4.9.0#/my-task/main/UnFinished"
            ),
        }
        if self.token:
            system_params["Token"] = self.token
        if self.user_code:
            system_params["UserCode"] = self.user_code
        if self.semester and "Semester" not in system_params:
            system_params["Semester"] = self.semester
        if service_type is not None:
            system_params["SERVICE_TYPE"] = service_type
        if page_context is not None:
            system_params["PageContext"] = page_context
        envelope_req = {"SystemParams": system_params, "RequestParams": req_params}
        raw_json = json.dumps(envelope_req, ensure_ascii=False, separators=(",", ":"))
        # Login/GetEntity parses raw JSON directly; other endpoints use AES-ECB or plain JSON.
        body = raw_json if api_name == "Login/GetEntity" else seal_request_body(raw_json)
        try:
            resp = self.http.post(
                url,
                data=body.encode("utf-8"),
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json; charset=utf-8",
                    "Origin": feedback_origin(),
                    "Referer": f"{feedback_origin()}/index.html?v=4.9.0",
                },
                timeout=timeout,
                allow_redirects=False,
            )
        except requests.RequestException:
            raise FeedbackError("评教平台网络异常，请稍后重试。", 502) from None
        if resp.status_code == 401:
            raise FeedbackError(EXPIRED, 410)
        if resp.status_code >= 300:
            raise FeedbackError("评教平台响应异常，请稍后重试。", 502)
        try:
            envelope = resp.json()
        except ValueError:
            raise FeedbackError("评教平台返回格式异常，请稍后重试。", 502) from None
        if not isinstance(envelope, dict):
            raise FeedbackError("评教平台返回格式异常，请稍后重试。", 502)
        if envelope.get("Token"):
            self.token = str(envelope["Token"])
        code = envelope.get("Code")
        if code in (-3, "-3"):
            raise FeedbackError(EXPIRED, 410)
        if code or envelope.get("Success") is False:
            raise FeedbackError("评教平台拒绝了本次请求，请在官网核对。", 502)
        return envelope.get("Value")

    def _load_public_parameters(self):
        if self.pub_key and self.pub_value:
            return
        value = self._exchange("Login/GetPublicKey", service_type="apiservice")
        if not isinstance(value, dict) or not value.get("PublicKey") or not value.get("PublicValue"):
            raise FeedbackError("获取评教登录密钥失败，请稍后重试。", 502)
        self.pub_key = str(value["PublicKey"])
        self.pub_value = str(value["PublicValue"])

    def authenticate(self, account: str, password: str) -> bool:
        self.token = ""
        self._load_public_parameters()
        encrypted = encode_login_value(f"{password}{credential_separator()}{account}", self.pub_key, self.pub_value)
        try:
            value = self._exchange(
                "Login/GetEntity",
                {"Name": account, "Password": encrypted, "type": "account"},
                service_type="apiservice",
            )
        except FeedbackError as exc:
            if exc.status == 502:
                raise FeedbackError("登录失败，请检查学号和当前评教密码。", 403) from None
            raise
        finally:
            account = password = encrypted = ""
        # MyCOS may place Token on the top-level envelope (saved in _post) instead of Value.
        token = str((value or {}).get("Token") or self.token or "") if isinstance(value, dict) else self.token
        user_code = (
            str((value or {}).get("Code") or (value or {}).get("UserCode") or "") if isinstance(value, dict) else ""
        )
        if not token or not user_code:
            self.token = ""
            raise FeedbackError("登录失败，请检查学号和当前评教密码。", 403)
        self.token = token
        self.user_code = user_code
        self.university_code = str(value.get("UniversityCode") or self.university_code or "")
        self.semester = str(value.get("CurrentSemester") or "")
        return True

    def available_periods(self) -> list[dict]:
        self.tasks.clear()
        self.courses.clear()
        self.targets.clear()
        if not self.token:
            raise FeedbackError(EXPIRED, 410)
        result: list[dict] = []
        page_index = 1
        page_size = 50
        for _ in range(20):
            value = self._exchange(
                "Mycos.JP.MyTask.MyTask.GetMyTaskItemByAnswerStatus",
                {
                    "EvaType": EVA_FINAL,
                    "EvaCode": "Final",
                    "Status": "UnFinished",
                    "IsIncludeHistorySemester": 1,
                    "SystemParams": {"Semester": self.semester} if self.semester else {},
                },
                page_context={"PageIndex": page_index, "PageSize": page_size},
            )
            items = (value or {}).get("Items") if isinstance(value, dict) else None
            if not isinstance(items, list):
                raise FeedbackError(CHANGED)
            for raw in items:
                if not isinstance(raw, dict):
                    continue
                eva_type = raw.get("EvaType")
                eva_code = raw.get("EvaCode")
                if eva_type != EVA_FINAL and eva_code != "Final":
                    continue
                done = int(raw.get("AnsweredCount") or 0)
                total = int(raw.get("TotalAnswerCount") or 0)
                if done >= total or total <= 0:
                    continue
                title = str(raw.get("QuestionnaireName") or raw.get("Name") or "").strip()
                if not title:
                    raise FeedbackError(CHANGED)
                if any(t.title == title for t in self.tasks.values()):
                    raise FeedbackError("存在重名问卷，请前往官网核对。")
                task_id = str(raw.get("TaskId") or raw.get("Id") or "")
                q_id = raw.get("QuestionnaireId") or ""
                start = str(raw.get("StartTime") or "")[:10]
                end = str(raw.get("EndTime") or "")[:10]
                if not task_id or not q_id:
                    raise FeedbackError(CHANGED)
                key = uuid4().hex
                task = FeedbackPeriod(task_id, q_id, title, self.semester, start, end, done, total)
                self.tasks[key] = task
                result.append(
                    {"id": key, "title": title, "semester": self.semester, "done": done, "total": total, "end": end}
                )
            total_count = int((value or {}).get("TotalCount") or 0) if isinstance(value, dict) else 0
            if page_index * page_size >= total_count or not items:
                break
            page_index += 1
        return result

    def _assignment_page(self, task: FeedbackPeriod, api_name: str, status_new: int) -> list[dict]:
        collected: list[dict] = []
        page_index = 1
        page_size = 50
        for _ in range(20):
            value = self._exchange(
                api_name,
                {
                    "TaskId": int(task.task_id) if task.task_id.isdigit() else task.task_id,
                    "EvaType": EVA_FINAL,
                    "EvaCode": "Final",
                    "StatusNew": status_new,
                },
                service_type="questionnaire",
                page_context={"PageIndex": page_index, "PageSize": page_size},
            )
            items = (value or {}).get("Items") if isinstance(value, dict) else None
            if not isinstance(items, list):
                raise FeedbackError(CHANGED)
            collected.extend(row for row in items if isinstance(row, dict))
            total_count = int((value or {}).get("TotalCount") or 0) if isinstance(value, dict) else 0
            if page_index * page_size >= total_count or not items:
                break
            page_index += 1
        return collected

    def teaching_assignments(self, task_id: str) -> list[dict]:
        task = self.tasks.get(task_id)
        if not task:
            raise FeedbackError(CHANGED)
        rows = self._assignment_page(task, "FinalMyTask/GetMyTaskItemDetailAsync", 1)
        result: list[dict] = []
        for raw in rows:
            name = str(raw.get("CourseName") or "").strip()
            code = str(raw.get("CourseCode") or "").strip()
            q_id = raw.get("QuestionnaireId") or task.questionnaire_id
            if not name or not code:
                raise FeedbackError(CHANGED)
            key = uuid4().hex
            self.courses[key] = TeachingAssignment(task, name, code, q_id)
            result.append({"id": key, "name": name})
        return result

    def _questionnaire_index(self, course: TeachingAssignment) -> tuple[list[dict], int]:
        task_id_val = int(course.task.task_id) if course.task.task_id.isdigit() else course.task.task_id
        header = self._exchange(
            "FinalTaskAndQuestionnaire/GetFinalQuestionnaireHeaderAsync",
            {
                "PersonCode": self.user_code,
                "QuestionnaireId": course.questionnaire_id,
                "QId": course.questionnaire_id,
                "QuestionnaireType": EVA_FINAL,
                "TaskId": task_id_val,
            },
            service_type="questionnaire",
        )
        if not isinstance(header, dict):
            raise FeedbackError(CHANGED)
        course_list = header.get("CourseList") or []
        matched = next(
            (
                c
                for c in course_list
                if isinstance(c, dict) and str(c.get("CourseCode") or "").strip() == course.course_code
            ),
            None,
        )
        if not matched:
            raise FeedbackError(CHANGED)
        teachers = matched.get("TeacherList") or matched.get("allList") or []
        return [t for t in teachers if isinstance(t, dict)], int(header.get("Version") or 0)

    def _questionnaire_details(self, course: TeachingAssignment, detail_id, q_id, q_type: int, version: int) -> dict:
        task_id_val = int(course.task.task_id) if course.task.task_id.isdigit() else course.task.task_id
        data = self._exchange(
            "FinalTaskAndQuestionnaire/GetFinalQuestionnaireAsync",
            {
                "PersonCode": self.user_code,
                "QuestionnaireId": q_id,
                "QId": q_id,
                "QuestionnaireType": q_type,
                "TaskId": task_id_val,
                "DetailId": detail_id,
                "TotalAnsweredSecond": 0,
                "Version": version,
                "ClientType": 0,
            },
            service_type="questionnaire",
        )
        if not isinstance(data, dict):
            raise FeedbackError("问卷内容加载失败，请在官网核对。")
        return data

    def review_course(self, course_id: str) -> list[dict]:
        course = self.courses.get(course_id)
        if not course:
            raise FeedbackError(CHANGED)
        entries, header_version = self._questionnaire_index(course)
        if not entries:
            raise FeedbackError("未找到该课程的授课教师信息，请在官网核对。")
        items: list[dict] = []
        for entry in entries:
            # AnswerStatus == 1 means already completed; skip so we never double-submit.
            if entry.get("AnswerStatus") == 1:
                continue
            teacher = str(entry.get("TeacherName") or "").strip() or "授课教师"
            detail_id = entry.get("DetailId")
            q_id = entry.get("questionnaireId") or course.questionnaire_id
            raw_type = entry.get("TypeCode") or entry.get("questionnaireType")
            type_code = "Final" if raw_type in (None, "", 1, "1") else str(raw_type)
            q_type = EVA_FINAL if raw_type in (None, "", "Final", 1, "1") else int(raw_type)
            ident = uuid4().hex
            row = {"id": ident, "course": course.name, "teacher": teacher}
            key = (course.task.task_id, course.course_code, str(detail_id))
            try:
                if detail_id is None:
                    raise FeedbackError("缺少评价明细编号，请在官网核对。")
                if key in self.attempted:
                    raise FeedbackError(UNCONFIRMED)
                q_data = self._questionnaire_details(course, detail_id, q_id, q_type, header_version)
                form, radio_items, text_items = unpack_questionnaire(q_data)
                kind, before, fields = decode_survey(form, allow_custom=True)
                version = int(q_data.get("Version") or header_version or 0)
                self.targets[ident] = ReviewTarget(
                    course=course,
                    teacher=teacher,
                    detail_id=detail_id,
                    questionnaire_id=q_id,
                    questionnaire_type=q_type,
                    type_code=type_code,
                    version=version,
                    fields=fields,
                    bindings=_linked_entries(radio_items + text_items),
                    before=before,
                    kind=kind,
                )
                row.update(before=before, kind=kind, fields=fields, questions=[f["title"] for f in fields])
            except FeedbackError as exc:
                if exc.status == 410:
                    raise
                row["note"] = str(exc)
            items.append(row)
        return items

    def _check_receipt(self, course: TeachingAssignment, teacher: str) -> str | None:
        try:
            rows = self._assignment_page(course.task, "FinalMyTask/GetMyTaskItemDetailHadAnswerAsync", 1)
        except FeedbackError as exc:
            if exc.status == 410:
                raise
            return None
        target_name = compact_label(course.name)
        target_teacher = compact_label(teacher)
        for raw in rows:
            code = str(raw.get("CourseCode") or "").strip()
            name = compact_label(str(raw.get("CourseName") or ""))
            staff = str(raw.get("TeacherNames") or "")
            staff_list = [s for s in re.split(r"[,、;|/]+", compact_label(staff)) if s]
            if (code == course.course_code or name == target_name) and (
                not staff_list or target_teacher in staff_list or compact_label(staff) == target_teacher
            ):
                return "completed"
        return "missing"

    def send_review(self, ident: str, answers: list[str]):
        target = self.targets.pop(ident, None)
        if target is None:
            raise FeedbackError(CHANGED)
        if target.kind == "custom" or not writes_permitted() or not answers_match(answers, target.kind, target.fields):
            raise FeedbackError("未开放提交或答案不完整。", 403)
        course = target.course
        key = (course.task.task_id, course.course_code, str(target.detail_id))
        if key in self.attempted:
            raise FeedbackError(CHANGED)
        q_data = self._questionnaire_details(
            course,
            target.detail_id,
            target.questionnaire_id,
            target.questionnaire_type,
            target.version,
        )
        form, radio_items, text_items = unpack_questionnaire(q_data)
        kind, current, fields = decode_survey(form, allow_custom=True)
        bindings = _linked_entries(radio_items + text_items)
        if (
            kind != target.kind
            or fields != target.fields
            or bindings != target.bindings
            or current != target.before
            or q_data.get("Version") not in (None, "", target.version, str(target.version))
        ):
            raise FeedbackError("问卷或原答案已变更，请刷新后核对。")
        subjects = []
        for field, (subject, ids), value in zip(fields, bindings, answers, strict=True):
            if field["type"] == "feedback":
                answer = {"OptionId": ids[0], "ItemValue": value}
            else:
                answer = {"OptionId": ids[field["options"].index(value)]}
            subjects.append({"SubjectId": subject, "SubjectItems": [answer]})
        self._load_public_parameters()
        auth_key = encode_login_value(f"{target.detail_id}&{self.user_code}", self.pub_key, self.pub_value)
        task_id_val = int(course.task.task_id) if course.task.task_id.isdigit() else course.task.task_id
        payload = {
            "DetailId": target.detail_id,
            "QuestionnaireId": target.questionnaire_id,
            "TaskId": task_id_val,
            "QuestionnaireType": target.type_code,
            "Version": int(q_data.get("Version") or target.version or 0),
            "PersonCode": self.user_code,
            "TotalAnsweredSecond": 15,
            "ClientType": 0,
            "Subjects": subjects,
            "AuthKey": auth_key,
            "IsChange": 0,
        }
        # Never retry a submission once dispatched.
        self.attempted.add(key)
        self._exchange("Mycos.JP.Questionnaire.SaveAnswer", payload)
        for attempt in range(2):
            status = self._check_receipt(course, target.teacher)
            if status == "completed":
                return "completed"
            if status is None or attempt == 1:
                break
            time.sleep(1.2)
        return True
