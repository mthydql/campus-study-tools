"""Offline unit tests for evaluation form validation, crypto helpers, and state machine."""

from __future__ import annotations

import json
import secrets

import pytest

from campus_tools.feedback import gateway, surveys, workspaces


def test_feedback_requires_connection_settings(monkeypatch):
    monkeypatch.delenv("CAMPUS_EVAL_ORIGIN", raising=False)
    monkeypatch.delenv("CAMPUS_EVAL_AES_KEY", raising=False)
    with pytest.raises(surveys.FeedbackError):
        gateway.feedback_origin()
    with pytest.raises(surveys.FeedbackError):
        gateway.request_key()
    assert gateway.belongs_to_provider("https://feedback.example.invalid/test") is False


def test_feedback_request_envelope(monkeypatch):
    monkeypatch.setenv("CAMPUS_EVAL_ORIGIN", "https://feedback.example.invalid")
    monkeypatch.setenv("CAMPUS_EVAL_AES_KEY", secrets.token_hex(8))
    monkeypatch.setenv("CAMPUS_EVAL_BODY_SUFFIX", "suffix")
    assert gateway.belongs_to_provider("https://feedback.example.invalid/apiservice/Login/GetEntity") is True
    assert gateway.belongs_to_provider("http://feedback.example.invalid/apiservice/Login/GetEntity") is False
    assert gateway.belongs_to_provider("https://other.example.invalid/x") is False

    enc = gateway.seal_request_body('{"ok":1}')
    assert isinstance(enc, str) and len(enc) > 16

    # Small synthetic RSA parameters just to verify chunked PKCS#1 v1.5 encoding runs cleanly.
    n_hex = format(0xE0F1A2B3C4D5E6F708192A3B4C5D6E7F8091A2B3C4D5E6F708192A3B4C5D6E7F, "x")
    out = gateway.encode_login_value("demo", "10001", n_hex)
    assert out and all(c in "0123456789abcdef " for c in out)


def test_reviews_are_read_only_by_default(monkeypatch):
    monkeypatch.delenv("CAMPUS_EVALUATION_SUBMIT", raising=False)
    monkeypatch.delenv("CAMPUS_EVALUATION_AUTO", raising=False)
    assert surveys.writes_permitted() is False
    assert surveys.batch_permitted() is False


@pytest.fixture
def local_survey(tmp_path, monkeypatch):
    profile = {
        "theory": [f"示例题 {i}" for i in range(1, 15)] + ["学习小时数"],
        "feedback": "示例意见",
        "optional": ["选答一", "选答二"],
    }
    path = tmp_path / "template.json"
    path.write_text(json.dumps(profile), encoding="utf-8")
    monkeypatch.setenv("CAMPUS_EVAL_TEMPLATE_FILE", str(path))
    return profile


def sample_form(profile):
    groups = [
        {"title": q, "required": True, "disabled": False, "options": list(surveys.AGREEMENT_SCALE), "selected": []}
        for q in profile["theory"][:14]
    ]
    groups.append(
        {
            "title": profile["theory"][14],
            "required": True,
            "disabled": False,
            "options": list(surveys.STUDY_HOURS),
            "selected": [],
        }
    )
    texts = [
        {"title": profile["optional"][0], "required": False, "disabled": False, "value": ""},
        {"title": profile["optional"][1], "required": False, "disabled": False, "value": ""},
        {"title": profile["feedback"], "required": True, "disabled": False, "value": ""},
    ]
    return {"groups": groups, "texts": texts, "other": 0}


def test_configured_survey_round_trip(local_survey):
    kind, before, fields = surveys.decode_survey(sample_form(local_survey))
    assert kind == "theory"
    assert len(fields) == 16
    assert len(before) == 16
    answers = [surveys.SUGGESTIONS[field["type"]] for field in fields]
    assert surveys.answers_match(answers, kind, fields)
    bad = answers.copy()
    bad[-1] = "   "
    assert surveys.answers_match(bad, kind, fields) is False


def test_preview_hides_account_details(monkeypatch):
    monkeypatch.delenv("CAMPUS_EVALUATION_SUBMIT", raising=False)

    class DemoProvider:
        def dispatch(self, cmd, *args):
            if cmd == "login":
                return True
            if cmd == "tasks":
                return []
            raise AssertionError(cmd)

        def close(self):
            pass

    pool = workspaces.WorkspacePool(factory=DemoProvider, capacity=2)
    try:
        snap = pool.connect("local", "k1", lambda: True, "sample-user", "pw")
        assert snap["authenticated"] is True
        assert snap["account"] == "sam****ser"
        assert snap["can_submit"] is False
        previous = pool.lookup("k1")
        assert previous is not None
        pool.connect("local", "k2", lambda: True, "sample-user", "pw")
        assert previous.is_stale()
        assert pool.lookup("k1") is None
        assert pool.lookup("k2").describe()["authenticated"]
    finally:
        pool.close()


def test_templates_are_local_only(monkeypatch, local_survey):
    form = sample_form(local_survey)
    monkeypatch.setenv("CAMPUS_EVALUATION_SUBMIT", "1")
    monkeypatch.setenv("CAMPUS_EVALUATION_AUTO", "1")
    monkeypatch.delenv("CAMPUS_EVAL_TEMPLATE_FILE")
    assert not surveys.writes_permitted()
    assert not surveys.batch_permitted()
    assert surveys.decode_survey(form, allow_custom=True)[0] == "custom"
    with pytest.raises(surveys.FeedbackError):
        surveys.decode_survey(form)


def test_new_question_prevents_default_selection(local_survey):
    form = sample_form(local_survey)
    form["groups"][1]["title"] += "（变更）"
    assert surveys.decode_survey(form, allow_custom=True)[0] == "custom"
    with pytest.raises(surveys.FeedbackError):
        surveys.decode_survey(form)


def test_bad_config_does_not_display_private_text(tmp_path, monkeypatch):
    path = tmp_path / "private.json"
    path.write_text("private contents", encoding="utf-8")
    monkeypatch.setenv("CAMPUS_EVAL_TEMPLATE_FILE", str(path))
    monkeypatch.setenv("CAMPUS_EVALUATION_SUBMIT", "1")
    with pytest.raises(surveys.FeedbackError) as err:
        surveys.writes_permitted()
    assert "private" not in str(err.value)
    assert err.value.status == 503
