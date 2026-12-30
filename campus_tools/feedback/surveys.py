"""Final questionnaire templates and typed fields. Never guess a changed question or choice."""

from __future__ import annotations

import json
import os
import re
import unicodedata
from pathlib import Path

AGREEMENT_SCALE = ("非常赞同", "赞同", "比较赞同", "不太赞同", "很不赞同")
STUDY_HOURS = ("0-2", "3-5", "6-9", "10-14", "大于15")


class FeedbackError(Exception):
    """Only user-facing messages may leave the provider layer."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def writes_permitted() -> bool:
    return os.environ.get("CAMPUS_EVALUATION_SUBMIT") == "1" and bool(_local_templates())


def batch_permitted() -> bool:
    # Auto mode only chains the already gated submission; both flags must be on.
    return writes_permitted() and os.environ.get("CAMPUS_EVALUATION_AUTO") == "1"


def compact_label(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


TEMPLATE_MISMATCH = "问卷与本地模板不符，请在官网核对。"


def _local_templates() -> dict:
    """Load a deployment's private list of approved prompts, never a bundled questionnaire."""
    filename = os.environ.get("CAMPUS_EVAL_TEMPLATE_FILE", "").strip()
    if not filename:
        return {}
    try:
        source = Path(filename).resolve()
        if source.is_relative_to(Path(__file__).resolve().parents[1] / "static"):
            raise ValueError
        data = json.loads(source.read_text(encoding="utf-8-sig"))
        expected = {"theory": 15, "lab": 15, "sports": 16}
        if not isinstance(data, dict) or not expected.keys() & data.keys():
            raise ValueError
        if not isinstance(data.get("feedback"), str) or not data["feedback"].strip():
            raise ValueError
        for key, size in {**expected, "optional": 2}.items():
            if key not in data and key != "optional":
                continue
            prompts = data.get(key)
            if not isinstance(prompts, list) or len(prompts) != size:
                raise ValueError
            if any(not isinstance(text, str) or not text.strip() for text in prompts):
                raise ValueError
            if len({compact_label(text) for text in prompts}) != size:
                raise ValueError
        if compact_label(data["feedback"]) in {compact_label(text) for text in data["optional"]}:
            raise ValueError
        return data
    except (OSError, ValueError, RuntimeError):
        raise FeedbackError("本地问卷配置不可用，请检查模板文件。", 503) from None


CHOICES = {"rating": AGREEMENT_SCALE, "hours": STUDY_HOURS}
SUGGESTIONS = {"rating": AGREEMENT_SCALE[0], "hours": STUDY_HOURS[3], "feedback": "无"}


def standard_fields(kind, titles=None):
    """Build a list of fields when only the approved template is available."""
    if kind not in ("theory", "lab", "sports"):
        return []
    types = ["rating"] * (14 if kind == "theory" else 15)
    if kind != "lab":
        types.append("hours")
    types.append("feedback")
    if not titles:
        profile = _local_templates()
        if kind not in profile:
            return []
        titles = [*profile[kind], profile["feedback"]]
    return [
        {"type": t, "title": titles[i] if i < len(titles) else "", "options": CHOICES.get(t, ())}
        for i, t in enumerate(types)
    ]


def answers_match(answers, kind: str = "theory", fields=None) -> bool:
    fields = standard_fields(kind) if fields is None else fields
    if not fields or not isinstance(answers, list) or len(answers) != len(fields):
        return False
    for field, value in zip(fields, answers, strict=True):
        if not isinstance(value, str):
            return False
        if field["type"] == "feedback":
            if not value.strip() or re.search(r"[\x00\ud800-\udfff]", value) or len(value.encode("utf-16-le")) > 6000:
                return False
        elif value not in CHOICES.get(field["type"], ()) or value not in field["options"]:
            return False
    return True


def decode_survey(form: dict, *, allow_custom=False):
    """Only editable required fields enter the preview. Unknown scales fail closed."""
    groups, texts = form["groups"], form["texts"]
    if not groups or form["other"]:
        raise FeedbackError(TEMPLATE_MISMATCH)
    fields, answers = [], []
    for i, group in enumerate(groups):
        title = " ".join(group["title"].split())
        options = [compact_label(v) for v in group["options"]]
        typ = next((t for t, scale in CHOICES.items() if sorted(options) == sorted(scale)), None)
        selected = group["selected"]
        if (
            not typ
            or not group["required"]
            or group["disabled"]
            or not title
            or (typ == "hours" and "小时" not in title)
            or len(selected) > 1
            or (selected and selected[0] not in range(len(options)))
        ):
            raise FeedbackError(f"第 {i + 1} 题的题型、选项或已有答案异常，请在官网核对。")
        tail = "(?:" + r"\s*(?:" + "|".join(re.escape(opt) for opt in options) + r")){5}\s*$"
        fields.append({"type": typ, "title": re.sub(tail, "", title).strip(), "options": options})
        answers.append(options[selected[0]] if selected else "")
    types = [field["type"] for field in fields]
    titles = [compact_label(f["title"]) for f in fields]
    profile = _local_templates()
    shapes = {
        "theory": ["rating"] * 14 + ["hours"],
        "lab": ["rating"] * 15,
        "sports": ["rating"] * 15 + ["hours"],
    }
    kind = next(
        (
            name
            for name, shape in shapes.items()
            if types == shape and name in profile and titles == [compact_label(q) for q in profile[name]]
        ),
        "custom",
    )
    if types.count("hours") > 1:
        raise FeedbackError(TEMPLATE_MISMATCH)

    optional = {compact_label(text) for text in profile.get("optional", [])}
    feedback = compact_label(profile.get("feedback", ""))
    seen = set()
    has_feedback = False
    for text in texts:
        name = compact_label(text["title"])
        if not name or name in seen or (text["required"] and (text["disabled"] or has_feedback)):
            raise FeedbackError(TEMPLATE_MISMATCH)
        seen.add(name)
        if text["required"]:
            if name != feedback:
                kind = "custom"
            fields.append({"type": "feedback", "title": text["title"], "options": []})
            answers.append(text["value"])
            has_feedback = True
        elif name not in optional:
            kind = "custom"
    if not has_feedback or (kind in ("theory", "lab") and not optional.issubset(seen)):
        kind = "custom"
    if kind == "custom" and not allow_custom:
        raise FeedbackError(TEMPLATE_MISMATCH)
    return kind, answers, fields


def unpack_standard_survey(form: dict) -> tuple[str, list[str], list[str]]:
    kind, answers, fields = decode_survey(form)
    return kind, answers, [f["title"] for f in fields]


def theory_responses(form: dict) -> list[str]:
    kind, answers, _ = unpack_standard_survey(form)
    if kind != "theory":
        raise FeedbackError(TEMPLATE_MISMATCH)
    return answers
