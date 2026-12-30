"""URP 教务系统成绩抓取与 4.0 抛物线 GPA 计算（成绩仅在内存中解析，不落盘）。"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse

from campus_tools.rooms import PortalConnection, PortalError, portal_origin

SCORE_QUERY_PREFIX = "/student/integratedQuery/scoreQuery"
ALL_PASSING_INDEX = SCORE_QUERY_PREFIX + "/allPassingScores/index"
UNPASSED_INDEX_PATHS = (
    SCORE_QUERY_PREFIX + "/unpassedScores/index",
    SCORE_QUERY_PREFIX + "/unPassedScores/index",
)
FALLBACK_INDEX_PATHS = (
    ("schemeScores", SCORE_QUERY_PREFIX + "/schemeScores/index"),
    ("coursePropertyScores", SCORE_QUERY_PREFIX + "/coursePropertyScores/index"),
    ("allTermScores", SCORE_QUERY_PREFIX + "/allTermScores/index"),
)

LETTER_POINTS: dict[str, float] = {
    "A": 4.0,
    "B": 3.0,
    "C": 2.0,
    "D": 1.0,
    "E": 0.0,
    "P": 3.0,
    "NP": 0.0,
    "F": 0.0,
}

EQUIVALENT_SCORE_BY_CODE: dict[str, float] = {
    "A": 95.0,
    "B": 85.0,
    "C": 75.0,
    "D": 65.0,
    "E": 55.0,
    "P": 85.0,
    "NP": 55.0,
    "F": 55.0,
}

MARK_LABELS: dict[str, str] = {
    "优秀": "A",
    "良好": "B",
    "中等": "C",
    "及格": "D",
    "不及格": "E",
    "合格": "P",
    "不合格": "NP",
    "通过": "P",
    "未通过": "NP",
    "优": "A",
    "良": "B",
    "中": "C",
    "退课": "W",
    "缓考": "I",
    "免修": "EX",
}

EXEMPT_MARKS = frozenset({"W", "I", "EX"})
GRADE_SYMBOLS = frozenset(LETTER_POINTS) | EXEMPT_MARKS | {"DEL"}

_TERM_MAP = {
    "秋": 1,
    "第一学期": 1,
    "第1学期": 1,
    "1": 1,
    "春": 2,
    "第二学期": 2,
    "第2学期": 2,
    "2": 2,
    "夏": 3,
    "暑": 3,
    "第三学期": 3,
    "第3学期": 3,
    "3": 3,
}

_KNOWN_LEVEL_LABELS = frozenset(
    {
        "优秀",
        "良好",
        "中等",
        "及格",
        "不及格",
        "合格",
        "不合格",
        "通过",
        "未通过",
        "优",
        "良",
        "中",
        "A",
        "B",
        "C",
        "D",
        "E",
        "P",
        "NP",
        "F",
        "W",
        "I",
        "EX",
        "退课",
        "缓考",
        "免修",
    }
)

_LEVEL_REPRESENTATIVE_SCORES = frozenset(
    {
        0.0,
        50.0,
        55.0,
        60.0,
        65.0,
        70.0,
        75.0,
        80.0,
        85.0,
        90.0,
        95.0,
        100.0,
    }
)


def canonical_grade(score: Any) -> str:
    if score is None:
        return ""
    if isinstance(score, bool):
        return ""
    if isinstance(score, (int, float)):
        if math.isnan(score) or math.isinf(score):
            return ""
        text = str(int(score)) if float(score).is_integer() else f"{score:g}"
    else:
        text = str(score).strip()
    if not text:
        return ""
    upper = text.upper()
    alias = MARK_LABELS.get(upper) or MARK_LABELS.get(text)
    return alias or upper


def _numeric_mark(normalized: str) -> float | None:
    if not normalized:
        return None
    try:
        value = float(normalized)
    except ValueError:
        return None
    if math.isnan(value) or math.isinf(value):
        return None
    return value


def accepts_grade(score: Any) -> bool:
    normalized = canonical_grade(score)
    if not normalized:
        return False
    if normalized in GRADE_SYMBOLS:
        return True
    numeric = _numeric_mark(normalized)
    return numeric is not None and 0.0 <= numeric <= 100.0


def points_for_percent(score: float) -> float:
    """标准 4.0 抛物线绩点换算（4 - 3*(100-score)^2/1600），单科绩点按两位小数四舍五入。"""
    if score < 0.0 or score > 100.0:
        raise ValueError(f"成绩 {score} 无法进行 GPA 计算")
    if score < 60.0:
        return 0.0
    diff = Decimal(100) - Decimal(str(score))
    exact = Decimal(4) - (Decimal(3) * diff * diff) / Decimal(1600)
    return float(exact.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def grade_points(score: Any) -> float | None:
    normalized = canonical_grade(score)
    if not normalized:
        return None
    numeric = _numeric_mark(normalized)
    if numeric is not None:
        if numeric < 0.0 or numeric > 100.0:
            return None
        return points_for_percent(numeric)
    if normalized in EXEMPT_MARKS or normalized == "DEL":
        return None
    return LETTER_POINTS.get(normalized)


def equivalent_percent(gpa: float) -> float:
    if gpa < 0.0 or gpa > 4.0:
        raise ValueError(f"GPA {gpa} 无法进行分数折合")
    inner = max(0.0, (6400.0 - 1600.0 * gpa) / 3.0)
    return 100.0 - math.sqrt(inner)


def credit_weighted_mean(courses: list[dict[str, Any]]) -> float | None:
    credit_total = 0.0
    gpa_total = 0.0
    for item in courses:
        gpa = grade_points(item.get("score"))
        if gpa is None:
            continue
        try:
            credit = float(item.get("credit", 0))
        except (TypeError, ValueError):
            continue
        if math.isnan(credit) or credit <= 0:
            continue
        gpa_total += gpa * credit
        credit_total += credit
    if credit_total <= 0:
        return None
    return gpa_total / credit_total


def _compact_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _credit_value(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    if math.isnan(val) or math.isinf(val) or val < 0:
        return None
    return round(val, 4)


def term_coordinates(
    code: str = "",
    label: str = "",
    exam_time: str = "",
) -> tuple[list[int], str, str]:
    """解析学期为 ([start_year, term_num], canonical_code, display_label)。"""
    code_str = str(code or "").strip()
    label_str = str(label or "").strip()

    # 1. 优先解析标准 URP 教学计划编号：如 "2024-2025-2-1" 或 "2024-2025-1"
    for source in (code_str, label_str):
        m = re.search(r"(\d{4})-(\d{4})-(\d+)", source)
        if m:
            y1, y2, term = int(m[1]), int(m[2]), int(m[3])
            season = {1: "秋", 2: "春", 3: "暑"}.get(term, f"第{term}学期")
            return [y1, term], f"{y1}-{y2}-{term}", f"{y1}-{y2}学年 {season}"

    # 2. 解析中文描述：如 "2024-2025学年春(两学期)"、"2024-2025学年 第一学期"
    for source in (label_str, code_str):
        m = re.search(
            r"(\d{4})-(\d{4})\s*学年\s*(秋|春|夏|暑|第一学期|第二学期|第三学期|第\s*\d+\s*学期)",
            source,
        )
        if m:
            y1, y2 = int(m[1]), int(m[2])
            raw_term = re.sub(r"\s+", "", m[3])
            term = _TERM_MAP.get(raw_term)
            if term is None:
                num_m = re.search(r"(\d+)", raw_term)
                term = int(num_m[1]) if num_m else 1
            season = {1: "秋", 2: "春", 3: "暑"}.get(term, f"第{term}学期")
            return [y1, term], f"{y1}-{y2}-{term}", f"{y1}-{y2}学年 {season}"

    # 3. 退回从考试时间 YYYYMMDD / YYYY-MM-DD 推导学年学期
    et = re.sub(r"[^0-9]", "", str(exam_time or ""))
    if len(et) >= 6:
        year = int(et[:4])
        month = int(et[4:6])
        if 1990 <= year <= 2100 and 1 <= month <= 12:
            if month >= 9:
                y1, term = year, 1
            elif month <= 2:
                y1, term = year - 1, 1
            elif month <= 7:
                y1, term = year - 1, 2
            else:
                y1, term = year - 1, 3
            season = {1: "秋", 2: "春", 3: "暑"}.get(term, f"第{term}学期")
            return [y1, term], f"{y1}-{y1 + 1}-{term}", f"{y1}-{y1 + 1}学年 {season}"

    # 4. 无法识别具体学期但有分组标签时保留原标签，避免丢课
    clean = label_str or code_str or "未分学期"
    return [0, 0], clean, clean


def _plain_text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _display_mark(row: dict[str, Any]) -> str:
    """从 URP 课程记录提取成绩显示文本，严格优先识别等级制（避免优秀/良好/合格被 numeric cj 覆盖）。"""
    reason = _plain_text(row.get("notByReasonName") or row.get("unpassedReasonExplain") or row.get("examRemark"))
    if reason in ("缓考", "免修", "退课"):
        return reason

    # 先读取 cj 原始值与数值形式
    raw_cj_text = ""
    raw_cj_num: float | None = None
    for key in ("cj", "courseScoreText", "score", "cjxs", "zpcj"):
        val = row.get(key)
        if val is None or isinstance(val, bool):
            continue
        text = _plain_text(val)
        if not text or text in ("-", "--", "无", "null", "None"):
            continue
        num = _numeric_mark(text)
        if num is not None:
            if num < 0:
                continue  # 忽略 -1 / -999 等未出分占位值
            raw_cj_text = _compact_number(num)
            raw_cj_num = num
        else:
            raw_cj_text = text
        break

    # 若 cj 本身已是等级制文字（如「优秀」「良好」「合格」），直接返回
    if raw_cj_text and raw_cj_num is None:
        return raw_cj_text

    # 其次优先检查等级名称（URP 五级制/二级制往往同时返回 numeric cj=95/85 与 levelName=优秀/良好/合格）
    entry_mode = _plain_text(row.get("scoreEntryModeCode") or row.get("inputMethodCode") or row.get("cjlrfs"))
    course_score_num: float | None = None
    for key in ("courseScore", "bfcj", "numericScore"):
        val = row.get(key)
        if val is None or isinstance(val, bool):
            continue
        num = _numeric_mark(_plain_text(val))
        if num is not None and 0.0 <= num <= 100.0:
            course_score_num = num
            break

    probe_num = raw_cj_num if raw_cj_num is not None else course_score_num
    if entry_mode != "001":
        for key in ("levelName", "gradeName", "cjmc", "djmc", "scoreLevelName", "gradeLevelName"):
            text = _plain_text(row.get(key))
            if not text:
                continue
            known_label = text in _KNOWN_LEVEL_LABELS or text.upper() in _KNOWN_LEVEL_LABELS
            if known_label and (
                entry_mode in ("002", "003") or probe_num is None or probe_num in _LEVEL_REPRESENTATIVE_SCORES
            ):
                return text

    # 百分制数值成绩
    if raw_cj_text:
        return raw_cj_text
    if course_score_num is not None:
        return _compact_number(course_score_num)

    if reason:
        return reason
    return ""


def _reported_points(row: dict[str, Any]) -> float | None:
    for key in ("gradePointScore", "levelPoint", "gradePoint", "jd"):
        val = row.get(key)
        if val is None or isinstance(val, bool):
            continue
        num = _numeric_mark(_plain_text(val))
        if num is not None and 0.0 <= num <= 5.0:
            return round(num, 4)
    return None


def _decode_envelope(text: str) -> Any:
    raw = text.strip()
    if not raw:
        raise ValueError("empty payload")
    # 兼容 JSONP 包装：callback({...})
    if not raw.startswith(("{", "[")):
        m = re.match(r"^[A-Za-z_$][\w$.]*\((.*)\);?$", raw, re.DOTALL)
        if m:
            raw = m[1].strip()
    return json.loads(raw)


def _term_blocks(payload: Any) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """统一解包 URP v6 常见响应结构，返回 [(group_meta, course_rows), ...]。"""
    groups: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []

    def visit_blocks(node: Any, parent_meta: dict[str, Any] | None = None):
        if isinstance(node, dict):
            # 1) allPassingScores: {"lnList": [...]}
            for list_key in ("lnList", "stateList", "schemeList", "propertyList"):
                sub = node.get(list_key)
                if isinstance(sub, list):
                    visit_blocks(sub, parent_meta)
                    return
            # 2) 单组含课程数组：{"cjlx": ..., "cjList": [...]} / {"records": [...]} / {"list": [...]}
            for items_key in ("cjList", "records", "list", "scoreList", "data", "rows"):
                items = node.get(items_key)
                if isinstance(items, list):
                    meta = {**(parent_meta or {}), **{k: v for k, v in node.items() if k != items_key}}
                    # 嵌套分组（例如 schemeScores 中某项下又包含子分组或直接课程）
                    if items and all(
                        isinstance(x, dict) and any(k in x for k in ("cjList", "list", "records")) for x in items
                    ):
                        for child in items:
                            visit_blocks(child, meta)
                    else:
                        rows = [x for x in items if isinstance(x, dict)]
                        groups.append((meta, rows))
                    return
            # 3) 单条课程对象
            if any(k in node for k in ("courseName", "coureName", "kcm", "kcmc")):
                groups.append((parent_meta or {}, [node]))
        elif isinstance(node, list):
            # 可能是 [{"lnList": ...}] / [{"cjlx": ..., "cjList": ...}] / [course, ...]
            course_rows: list[dict[str, Any]] = []
            for item in node:
                if not isinstance(item, dict):
                    continue
                if any(k in item for k in ("lnList", "stateList", "cjList", "records", "list", "scoreList", "rows")):
                    visit_blocks(item, parent_meta)
                elif any(k in item for k in ("courseName", "coureName", "kcm", "kcmc")):
                    course_rows.append(item)
            if course_rows:
                groups.append((parent_meta or {}, course_rows))

    visit_blocks(payload)
    return groups


def _historical_failure_list(meta: dict[str, Any]) -> bool:
    for key in ("cjlx", "name", "typeName", "title", "label"):
        text = _plain_text(meta.get(key))
        if "曾不及格" in text or "已及格" in text:
            return True
    return False


def _course_record(
    row: dict[str, Any],
    group_meta: dict[str, Any],
    *,
    source: str,
    default_unpassed: bool = False,
) -> dict[str, Any] | None:
    row_id = row.get("id") if isinstance(row.get("id"), dict) else {}
    name = _plain_text(row.get("courseName") or row.get("coureName") or row.get("kcm") or row.get("kcmc"))
    if not name:
        return None
    credit = _credit_value(
        row.get("credit")
        if row.get("credit") is not None
        else (row.get("xf") if row.get("xf") is not None else row.get("courseCredit"))
    )
    if credit is None:
        return None
    score = _display_mark(row)
    if not score:
        return None

    course_code = _plain_text(
        row.get("courseNumber") or row_id.get("courseNumber") or row.get("kch") or row.get("courseCode")
    )
    seq = _plain_text(
        row.get("coureSequenceNumber")
        or row.get("courseSequenceNumber")
        or row_id.get("coureSequenceNumber")
        or row_id.get("courseSequenceNumber")
        or row.get("kxh")
    )
    english_name = _plain_text(row.get("englishCourseName") or row.get("ywkcm"))
    course_type = (
        _plain_text(
            row.get("courseAttributeName")
            or row.get("coursePropertyName")
            or row.get("kcsxmc")
            or row.get("kcxzmc")
            or row.get("kcxz")
        )
        or "其他"
    )
    teacher = _plain_text(row.get("teacherName") or row.get("jsxm"))
    exam_type = _plain_text(row.get("examTypeName") or row.get("ksxzmc"))

    sem_code_raw = _plain_text(
        row_id.get("executiveEducationPlanNumber")
        or row.get("executiveEducationPlanNumber")
        or row.get("zxjxjhh")
        or row.get("academicYearCode")
        or row.get("termCode")
        or group_meta.get("cjbh")
        or group_meta.get("executiveEducationPlanNumber")
        or group_meta.get("zxjxjhh")
    )
    sem_label_raw = _plain_text(
        row.get("executiveEducationPlanName")
        or row.get("planName")
        or row.get("academicYearName")
        or row.get("termName")
        or group_meta.get("cjlx")
        or group_meta.get("planName")
        or group_meta.get("termName")
    )
    exam_time = _plain_text(row_id.get("examtime") or row.get("examTime") or row.get("kssj"))
    semester, sem_code, sem_label = term_coordinates(sem_code_raw, sem_label_raw, exam_time)

    # 判断是否不及格（仅用于 UI 标识；实际 GPA 严格按 score_to_gpa 计算）
    gpa_val = grade_points(score)
    unpassed = bool(default_unpassed or (gpa_val is not None and gpa_val == 0.0))

    return {
        "course_code": course_code,
        "seq": seq,
        "name": name,
        "english_name": english_name,
        "type": course_type,
        "credit": credit,
        "score": score,
        "official_gpa": _reported_points(row),
        "level_name": _plain_text(row.get("levelName") or row.get("gradeName")),
        "semester": semester,
        "semester_code": sem_code,
        "semester_label": sem_label,
        "teacher": teacher,
        "exam_type": exam_type,
        "unpassed": unpassed,
        "source": source,
    }


def unpack_transcript(
    payload: Any,
    *,
    source: str = "allPassingScores",
    default_unpassed: bool = False,
    skip_previously_failed: bool = False,
) -> list[dict[str, Any]]:
    courses: list[dict[str, Any]] = []
    for meta, rows in _term_blocks(payload):
        if skip_previously_failed and _historical_failure_list(meta):
            continue
        for row in rows:
            parsed = _course_record(row, meta, source=source, default_unpassed=default_unpassed)
            if parsed is not None:
                courses.append(parsed)
    return courses


class _TranscriptTable(HTMLParser):
    """兜底解析静态 HTML 成绩表格（当页面直接渲染 <table> 且无 AJAX callback 时）。"""

    def __init__(self, html: str):
        super().__init__()
        self.tables: list[tuple[str, list[list[str]]]] = []
        self._last_heading = ""
        self._in_heading = False
        self._heading_buf: list[str] = []
        self._in_table = False
        self._rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._in_cell = False
        self._cell_buf: list[str] = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in ("h1", "h2", "h3", "h4", "h5", "caption", "div", "span", "p"):
            # 记录最近的学年学期标题文本
            if not self._in_table:
                self._in_heading = True
                self._heading_buf = []
        elif t == "table":
            self._in_table = True
            self._rows = []
        elif self._in_table and t == "tr":
            self._row = []
        elif self._in_table and self._row is not None and t in ("td", "th"):
            self._in_cell = True
            self._cell_buf = []

    def handle_data(self, data):
        if self._in_cell:
            self._cell_buf.append(data)
        elif self._in_heading and not self._in_table:
            self._heading_buf.append(data)

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            if self._row is not None:
                self._row.append(_plain_text("".join(self._cell_buf)))
            self._in_cell = False
            self._cell_buf = []
        elif t == "tr" and self._in_table and self._row is not None:
            if any(self._row):
                self._rows.append(self._row)
            self._row = None
        elif t == "table" and self._in_table:
            self._in_table = False
            if self._rows:
                self.tables.append((self._last_heading, self._rows))
        elif self._in_heading and not self._in_table:
            text = _plain_text("".join(self._heading_buf))
            if re.search(r"\d{4}-\d{4}", text):
                self._last_heading = text
            self._in_heading = False
            self._heading_buf = []


def read_transcript_tables(html: str, *, source: str = "html", default_unpassed: bool = False) -> list[dict[str, Any]]:
    parser = _TranscriptTable(html)
    courses: list[dict[str, Any]] = []
    for heading, rows in parser.tables:
        if len(rows) < 2:
            continue
        header = rows[0]
        col_idx: dict[str, int] = {}
        for i, col in enumerate(header):
            if "课程号" in col or "课程代码" in col:
                col_idx.setdefault("course_code", i)
            elif "课序号" in col:
                col_idx.setdefault("seq", i)
            elif "英文" in col:
                col_idx.setdefault("english_name", i)
            elif "课程名" in col:
                col_idx.setdefault("name", i)
            elif "属性" in col or "性质" in col:
                col_idx.setdefault("type", i)
            elif "学分" in col:
                col_idx.setdefault("credit", i)
            elif "成绩" in col and "绩点" not in col:
                col_idx.setdefault("score", i)
            elif "学期" in col or "学年" in col:
                col_idx.setdefault("semester", i)
        if not {"name", "credit", "score"} <= set(col_idx):
            continue
        for row in rows[1:]:
            columns = {name: row[position] for name, position in col_idx.items() if position < len(row)}
            column_value = columns.get

            name = column_value("name", "")
            credit = _credit_value(column_value("credit", ""))
            score = column_value("score", "")
            if not name or credit is None or not score or not accepts_grade(score):
                continue
            sem_raw = column_value("semester", "") or heading
            semester, sem_code, sem_label = term_coordinates(sem_raw, sem_raw)
            gpa_val = grade_points(score)
            courses.append(
                {
                    "course_code": column_value("course_code", ""),
                    "seq": column_value("seq", ""),
                    "name": name,
                    "english_name": column_value("english_name", ""),
                    "type": column_value("type", "") or "其他",
                    "credit": credit,
                    "score": score,
                    "semester": semester,
                    "semester_code": sem_code,
                    "semester_label": sem_label,
                    "teacher": "",
                    "exam_type": "",
                    "unpassed": bool(default_unpassed or (gpa_val is not None and gpa_val == 0.0)),
                    "source": source,
                }
            )
    return courses


def locate_grade_feed(html: str, index_path: str, kind: str) -> tuple[str, str]:
    """从 URP 成绩索引页 HTML 中提取实际的数据回调 URL（含动态路径令牌）与 HTTP 方法。"""
    # 匹配任意 /student/integratedQuery/scoreQuery/.../<kind>/(callback|data)
    pattern = re.compile(
        r"""(['"])([^'"\s<>]*?/scoreQuery(?:/[A-Za-z0-9._-]+)?/"""
        + re.escape(kind)
        + r"""/(?:callback|data)(?:\?[^'"\s<>]*)?)\1""",
        re.IGNORECASE,
    )
    match = pattern.search(html)
    if match:
        raw_url = match[2]
        url_path = _local_feed_path(raw_url, index_path)
        method = _request_verb(html, match.start(), match.end(), url_path)
        return url_path, method

    # 匹配通用的 /scoreQuery/.../(callback|data)
    generic = re.compile(
        r"""(['"])([^'"\s<>]*?/scoreQuery(?:/[A-Za-z0-9._-]+)*/(?:callback|data)(?:\?[^'"\s<>]*)?)\1""",
        re.IGNORECASE,
    )
    match = generic.search(html)
    if match:
        url_path = _local_feed_path(match[2], index_path)
        method = _request_verb(html, match.start(), match.end(), url_path)
        return url_path, method

    # 匹配字符串拼接形式："/student/integratedQuery/scoreQuery/" + token + "/allPassingScores/callback"
    concat = re.compile(
        r"""scoreQuery/['"]\s*\+\s*([A-Za-z_$][\w$]*)\s*\+\s*['"]/""" + re.escape(kind) + r"""/(callback|data)""",
        re.IGNORECASE,
    )
    cm = concat.search(html)
    if cm:
        var_name = cm[1]
        var_val = re.search(
            r"""\b(?:var|let|const)\s+""" + re.escape(var_name) + r"""\s*=\s*['"]([A-Za-z0-9._-]+)['"]""",
            html,
        )
        if var_val:
            url_path = f"{SCORE_QUERY_PREFIX}/{var_val[1]}/{kind}/{cm[2]}"
            method = _request_verb(html, cm.start(), cm.end(), url_path)
            return url_path, method

    # 兜底默认路径
    suffix = "data" if kind in ("allTermScores", "thisTermScores") else "callback"
    method = "POST" if suffix == "data" else "GET"
    return f"{SCORE_QUERY_PREFIX}/{kind}/{suffix}", method


def _local_feed_path(raw_url: str, index_path: str) -> str:
    joined = urljoin(portal_origin() + index_path, raw_url)
    parsed = urlparse(joined)
    if parsed.netloc and parsed.netloc != urlparse(portal_origin()).netloc:
        raise PortalError("教务成绩接口地址异常，请稍后重试")
    path = parsed.path or "/"
    return f"{path}?{parsed.query}" if parsed.query else path


def _request_verb(html: str, start: int, end: int, url_path: str) -> str:
    # 向前/向后扫描所属的 $.ajax / $.post / $.get 调用上下文
    before = html[max(0, start - 120) : start]
    around = html[max(0, start - 200) : min(len(html), end + 260)]
    if re.search(r"\$\.post\s*\(\s*$", before):
        return "POST"
    if re.search(r"\$\.(?:get|getJSON)\s*\(\s*$", before):
        return "GET"
    type_match = re.search(r"""\b(?:type|method)\s*:\s*['"](get|post)['"]""", around, re.IGNORECASE)
    if type_match:
        return type_match[1].upper()
    return "POST" if url_path.rstrip("/").endswith("/data") else "GET"


def _read_feed(
    session: PortalConnection,
    path: str,
    method: str,
    referer: str,
    *,
    post_data: dict[str, Any] | None = None,
) -> Any:
    headers = {
        "Referer": portal_origin() + referer,
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json, text/javascript, */*; q=0.01",
    }
    methods = [method, "POST" if method == "GET" else "GET"]
    last_error: Exception | None = None
    for idx, verb in enumerate(methods):
        kwargs: dict[str, Any] = {"headers": headers}
        if verb == "POST":
            kwargs["data"] = post_data if post_data is not None else {}
        try:
            resp = session._signed_in_request(verb, path, **kwargs)
        except PortalError as exc:
            # 409（登录过期）和 504（超时）直接抛出，不做二次请求
            if exc.status in (409, 504):
                raise
            last_error = exc
            if idx == 0:
                continue
            raise
        try:
            return _decode_envelope(resp.text)
        except ValueError as exc:
            last_error = exc
            if idx == 0:
                continue
    raise PortalError("教务系统返回的成绩数据无法解析，请稍后重试") from last_error


def _collect_pages(session: PortalConnection, path: str, referer: str) -> list[Any]:
    pages: list[Any] = []
    page_num = 1
    page_size = 200
    for _ in range(20):
        payload = _read_feed(
            session,
            path,
            "POST",
            referer,
            post_data={"zxjxjhh": "", "kch": "", "kcm": "", "pageNum": page_num, "pageSize": page_size},
        )
        pages.append(payload)
        total = 0
        count = 0
        if isinstance(payload, list) and payload and isinstance(payload[0], dict):
            ctx = payload[0].get("pageContext") or {}
            if isinstance(ctx, dict):
                total = int(ctx.get("totalCount") or 0)
            recs = payload[0].get("records")
            if isinstance(recs, list):
                count = len(recs)
        if not total or count == 0 or page_num * page_size >= total:
            break
        page_num += 1
    return pages


def _empty_result(payload: Any) -> bool:
    if isinstance(payload, list):
        if not payload:
            return True
        if all(isinstance(item, dict) for item in payload):
            return any(
                any(k in item for k in ("lnList", "stateList", "cjList", "records", "list", "scoreList", "rows"))
                for item in payload
            )
        return False
    if isinstance(payload, dict):
        return any(
            k in payload
            for k in (
                "lnList",
                "stateList",
                "schemeList",
                "propertyList",
                "cjList",
                "records",
                "list",
                "scoreList",
                "rows",
            )
        )
    return False


def _requires_feedback(html: str) -> bool:
    if "/scoreQuery/" in html and ("/callback" in html or "/data" in html):
        return False
    return bool(re.search(r"(?:未完成|请先完成).{0,12}(?:教学评估|评教)", html))


def _read_grade_view(
    session: PortalConnection,
    kind: str,
    index_path: str,
    *,
    default_unpassed: bool = False,
    skip_previously_failed: bool = False,
) -> list[dict[str, Any]]:
    index_resp = session._signed_in_request("GET", index_path, headers={"Referer": portal_origin() + "/index"})
    html = index_resp.text
    if _requires_feedback(html):
        raise PortalError("教务系统提示需先完成教学评估后才能查询成绩，可前往「教评调查」处理", 400)
    endpoint, method = locate_grade_feed(html, index_path, kind)

    try:
        if kind == "allTermScores":
            payloads = _collect_pages(session, endpoint, index_path)
            courses: list[dict[str, Any]] = []
            for payload in payloads:
                if not _empty_result(payload):
                    raise PortalError("教务系统返回了异常成绩结构，请稍后重试")
                courses.extend(
                    unpack_transcript(
                        payload,
                        source=kind,
                        default_unpassed=default_unpassed,
                        skip_previously_failed=skip_previously_failed,
                    )
                )
            return courses
        payload = _read_feed(session, endpoint, method, index_path)
        parsed = unpack_transcript(
            payload,
            source=kind,
            default_unpassed=default_unpassed,
            skip_previously_failed=skip_previously_failed,
        )
        if parsed:
            return parsed
        if _empty_result(payload):
            return []
        raise PortalError("教务系统返回了异常成绩结构，请稍后重试")
    except PortalError as exc:
        if exc.status in (400, 409, 504):
            raise
        # 若索引页本身已包含静态成绩表，尝试直接从 HTML 表格提取
        table_courses = read_transcript_tables(html, source=kind, default_unpassed=default_unpassed)
        if table_courses:
            return table_courses
        raise


def _unique_attempts(courses: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str, str, str]] = set()
    result: list[dict[str, Any]] = []
    for item in courses:
        key = (
            item.get("semester_code") or "",
            item.get("course_code") or item.get("name") or "",
            item.get("seq") or "",
            item.get("score") or "",
        )
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def build_summary(courses: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总总绩点、有效学分与按学期累计绩点。"""
    counted_credits = 0.0
    counted_courses = 0
    for item in courses:
        if grade_points(item.get("score")) is not None and float(item.get("credit") or 0) > 0:
            counted_credits += float(item["credit"])
            counted_courses += 1

    avg_gpa = credit_weighted_mean(courses)
    equiv_score = round(equivalent_percent(avg_gpa), 1) if avg_gpa is not None else None

    # 按学期升序汇总当期绩点与累计绩点
    sem_buckets: dict[tuple[int, int, str], list[dict[str, Any]]] = {}
    for item in courses:
        sem = item.get("semester") or [0, 0]
        key = (int(sem[0]), int(sem[1]), str(item.get("semester_label") or ""))
        sem_buckets.setdefault(key, []).append(item)

    ordered_keys = sorted(sem_buckets.keys(), key=lambda k: (k[0], k[1], k[2]))
    semester_rows: list[dict[str, Any]] = []
    accumulated: list[dict[str, Any]] = []
    for key in ordered_keys:
        bucket = sem_buckets[key]
        accumulated.extend(bucket)
        term_gpa = credit_weighted_mean(bucket)
        cum_gpa = credit_weighted_mean(accumulated)
        term_credits = sum(
            float(c["credit"])
            for c in bucket
            if grade_points(c.get("score")) is not None and float(c.get("credit") or 0) > 0
        )
        semester_rows.append(
            {
                "semester": [key[0], key[1]],
                "semester_label": key[2] or "未分学期",
                "course_count": len(bucket),
                "credits": round(term_credits, 2),
                "term_gpa": round(term_gpa, 4) if term_gpa is not None else None,
                "term_equivalent_score": round(equivalent_percent(term_gpa), 1) if term_gpa is not None else None,
                "cumulative_gpa": round(cum_gpa, 4) if cum_gpa is not None else None,
            }
        )

    return {
        "avg_gpa": round(avg_gpa, 4) if avg_gpa is not None else None,
        "equivalent_score": equiv_score,
        "total_credits": round(counted_credits, 2),
        "counted_courses": counted_courses,
        "total_courses": len(courses),
        "semesters": semester_rows,
    }


def load_transcript(session: PortalConnection) -> dict[str, Any]:
    """通过已登录的教务会话抓取成绩页面、自动识别课程并计算 GPA。"""
    if not session.account:
        raise PortalError("请先登录教务系统", 409)

    primary_source = "allPassingScores"
    courses: list[dict[str, Any]] = []
    primary_ok = False
    last_error: PortalError | None = None

    try:
        courses = _read_grade_view(session, "allPassingScores", ALL_PASSING_INDEX)
        primary_ok = True
    except PortalError as exc:
        if exc.status in (400, 409, 504):
            raise
        last_error = exc

    if not primary_ok:
        for fallback_kind, fallback_path in FALLBACK_INDEX_PATHS:
            try:
                courses = _read_grade_view(session, fallback_kind, fallback_path)
                primary_source = fallback_kind
                primary_ok = True
                break
            except PortalError as exc:
                if exc.status in (400, 409, 504):
                    raise
                last_error = exc

    if not primary_ok:
        raise last_error or PortalError("暂时无法读取教务成绩页面，请稍后重试")

    # 若主来源为「全部及格成绩」，顺带尝试抓取「尚不及格」课程（失败或 404 时静默忽略，不阻断主结果）
    unpassed_included = False
    if primary_source == "allPassingScores":
        passed_codes = {c["course_code"] for c in courses if c.get("course_code")}
        passed_names = {c["name"] for c in courses if c.get("name")}
        for idx_path in UNPASSED_INDEX_PATHS:
            kind = "unPassedScores" if "unPassedScores" in idx_path else "unpassedScores"
            try:
                failed = _read_grade_view(
                    session,
                    kind,
                    idx_path,
                    default_unpassed=True,
                    skip_previously_failed=True,
                )
            except PortalError as exc:
                if exc.status in (409, 504):
                    raise
                continue
            unpassed_included = True
            for item in failed:
                # 已经重修通过出现在全部及格成绩中的课程不再重复计入
                if item.get("course_code") and item["course_code"] in passed_codes:
                    continue
                if not item.get("course_code") and item.get("name") in passed_names:
                    continue
                courses.append(item)
            break

    courses = _unique_attempts(courses)
    for idx, item in enumerate(courses, start=1):
        item["id"] = f"c-{idx}"
        item["gpa"] = grade_points(item["score"])

    return {
        "account": session.account,
        "source": primary_source,
        "unpassed_checked": unpassed_included,
        "courses": courses,
        "summary": build_summary(courses),
        "queried_at": datetime.now(timezone(timedelta(hours=8))).isoformat(),
    }
