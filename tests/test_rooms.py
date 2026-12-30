"""Offline unit tests for URP classroom query, password encoding, and login cooldown guard."""

from __future__ import annotations

import pytest

from campus_tools import rooms


def test_portal_needs_an_origin(monkeypatch):
    monkeypatch.delenv("CAMPUS_JW_ORIGIN", raising=False)
    with pytest.raises(rooms.PortalError) as exc:
        rooms.portal_origin()
    assert exc.value.status == 503


def test_portal_accepts_web_protocols_only(monkeypatch):
    monkeypatch.setenv("CAMPUS_JW_ORIGIN", "ftp://portal.example.invalid")
    with pytest.raises(rooms.PortalError):
        rooms.portal_origin()
    monkeypatch.setenv("CAMPUS_JW_ORIGIN", "http://portal.example.invalid/")
    assert rooms.portal_origin() == "http://portal.example.invalid"


def test_login_field_supports_both_portal_modes(monkeypatch):
    monkeypatch.setenv("CAMPUS_JW_MD5_SALT", "sample-one")
    monkeypatch.setenv("CAMPUS_JW_SM3_SALT", "sample-two")
    md5_out = rooms.build_login_field("demo_pass", "tok123", "md5")
    assert "*" in md5_out
    left, right = md5_out.split("*")
    assert len(left) == 32 and len(right) == 32
    sm3_out = rooms.build_login_field("demo_pass", "tok123", "sm3")
    assert "*" in sm3_out
    assert sm3_out != md5_out


def test_rejections_pause_sign_in():
    guard = rooms.SignInCooldown(limit=3, cooldown_seconds=60)
    s1 = guard.note_rejection("u1", "demo-user")
    assert not s1["cooling_down"] and s1["remaining_attempts"] == 2
    s2 = guard.note_rejection("u1", "demo-user")
    assert not s2["cooling_down"] and s2["remaining_attempts"] == 1
    s3 = guard.note_rejection("u1", "demo-user")
    assert s3["cooling_down"] and s3["remaining_attempts"] == 0
    with pytest.raises(rooms.PortalError) as exc:
        guard.require_available("u1", "demo-user")
    assert exc.value.status == 429
    guard.note_acceptance("u1", "demo-user")
    guard.require_available("u1", "demo-user")


def test_campus_and_building_choices(monkeypatch):
    index_html = (
        "<script>"
        'var xqList = \'[{"campusNumber":"01","campusName":"主校区"}]\';'
        'var buildings = \'[{"01":[{"id":{"teachingBuildingNumber":"1"},"teachingBuildingName":"第一教学楼"},'
        '{"id":{"teachingBuildingNumber":"9"},"teachingBuildingName":"实验楼"}]}]\';'
        "</script>"
    )
    custom_html = (
        "<div>2025-2026 秋 第 8 周</div>"
        "<select name='executiveEducationPlanNumber'>"
        "<option value='2025-2026-1-1'>2025-2026学年秋</option>"
        "</select>"
        '<script>var cfg = {"tjc": 12, "zs": 20};</script>'
    )
    meta = rooms.read_room_filters(index_html, custom_html)
    assert meta["current_term"] == "2025-2026-1-1"
    assert meta["current_week"] == 8
    assert meta["sections"] == 12 and meta["weeks"] == 20
    assert len(meta["buildings"]["01"]) == 2

    # When CAMPUS_STUDY_BUILDINGS is set, only whitelisted buildings remain.
    monkeypatch.setenv("CAMPUS_STUDY_BUILDINGS", '{"01":["1"]}')
    sess = rooms.PortalConnection()
    sess.metadata = meta
    sess._restrict_buildings()
    assert [b["value"] for b in sess.metadata["buildings"]["01"]] == ["1"]
    sess.close()


def test_challenge_contains_no_solution(monkeypatch):
    monkeypatch.setenv("CAMPUS_JW_ORIGIN", "http://portal.example.invalid")
    sess = rooms.PortalConnection()

    class PortalReply:
        def __init__(self, text="", content=b"", content_type="text/html"):
            self.text = text
            self.content = content
            self.headers = {"Content-Type": content_type}
            self.url = "http://portal.example.invalid/login"

    def reply_from_fixture(method, path, **kwargs):
        if path == "/login":
            return PortalReply(text='<input name="tokenValue" value="abc999"><input id="loginEncodeType" value="md5">')
        if path == "/img/captcha.jpg":
            return PortalReply(content=b"\xff\xd8\xff\xd9", content_type="image/jpeg")
        raise AssertionError(path)

    monkeypatch.setattr(sess, "_send", reply_from_fixture)
    res = sess.load_challenge()
    assert res["captcha"].startswith("data:image/jpeg;base64,")
    assert set(res.keys()) == {"authenticated", "account", "metadata", "captcha"}
    sess.close()


@pytest.mark.parametrize("mode", ["md5", "sm3", "unknown"])
def test_missing_portal_settings_never_send_credentials(monkeypatch, mode):
    monkeypatch.delenv("CAMPUS_JW_MD5_SALT", raising=False)
    monkeypatch.delenv("CAMPUS_JW_SM3_SALT", raising=False)
    connection = rooms.PortalConnection()
    connection.token = "sample"
    connection.encode_type = mode
    monkeypatch.setattr(connection, "_send", lambda *a, **kw: pytest.fail("unexpected network call"))
    try:
        with pytest.raises(rooms.PortalError) as failure:
            connection.authenticate("student", "dummy", "sample")
        assert failure.value.status == 503
        assert connection.token == "sample"
    finally:
        connection.close()


def test_authenticate_reads_error_code_from_url_query(monkeypatch):
    monkeypatch.setenv("CAMPUS_JW_ORIGIN", "http://portal.example.invalid")
    monkeypatch.setenv("CAMPUS_JW_MD5_SALT", "sample-salt")
    connection = rooms.PortalConnection()
    connection.token = "tok1"
    connection.encode_type = "md5"

    class RedirectReply:
        url = "http://portal.example.invalid/login?errorCode=badCaptcha"
        text = ""

    monkeypatch.setattr(connection, "_send", lambda *a, **kw: RedirectReply())
    try:
        with pytest.raises(rooms.PortalError) as exc:
            connection.authenticate("student", "dummy", "wrong", owner="tester")
        assert exc.value.status == 400
        assert "验证码错误" in str(exc.value)
    finally:
        connection.close()
