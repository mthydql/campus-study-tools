"""Offline unit tests for GPA formulas, URP payload parsing, and semester summaries."""

from __future__ import annotations

import pytest

from campus_tools import transcript


def test_grade_scale_and_inverse():
    assert transcript.points_for_percent(100) == 4.0
    assert transcript.points_for_percent(90) == 3.81
    assert transcript.points_for_percent(80) == 3.25
    assert transcript.points_for_percent(60) == 1.0
    assert transcript.points_for_percent(59.9) == 0.0
    assert round(transcript.equivalent_percent(4.0), 1) == 100.0
    assert round(transcript.equivalent_percent(1.0), 1) == 60.0


def test_marks_excluded_from_average():
    assert transcript.grade_points("优秀") == 4.0
    assert transcript.grade_points("良好") == 3.0
    assert transcript.grade_points("合格") == 3.0
    assert transcript.grade_points("不及格") == 0.0
    assert transcript.grade_points("缓考") is None
    assert transcript.grade_points("免修") is None
    assert transcript.grade_points("W") is None


def test_transcript_uses_credit_weights():
    payload = {
        "lnList": [
            {
                "cjbh": "2024-2025-1-1",
                "cjlx": "2024-2025学年秋",
                "cjList": [
                    {
                        "courseNumber": "CS101",
                        "coureSequenceNumber": "01",
                        "courseName": "程序设计基础",
                        "courseAttributeName": "必修",
                        "credit": "4.0",
                        "cj": "90",
                    },
                    {
                        "courseNumber": "PE101",
                        "coureSequenceNumber": "01",
                        "courseName": "体育",
                        "courseAttributeName": "必修",
                        "credit": "1.0",
                        "cj": "95",
                        "levelName": "优秀",
                        "scoreEntryModeCode": "002",
                    },
                ],
            }
        ]
    }
    courses = transcript.unpack_transcript(payload)
    assert len(courses) == 2
    assert courses[0]["score"] == "90"
    assert courses[1]["score"] == "优秀"
    summary = transcript.build_summary(courses)
    assert summary["total_credits"] == 5.0
    assert summary["counted_courses"] == 2
    # (3.81*4 + 4.0*1) / 5 = 3.848
    assert summary["avg_gpa"] == pytest.approx(3.848, abs=1e-4)


def test_html_transcript_reader():
    html = """
    <h3>2024-2025学年 春</h3>
    <table>
      <tr><th>课程号</th><th>课程名</th><th>学分</th><th>成绩</th></tr>
      <tr><td>MATH201</td><td>线性代数</td><td>3</td><td>85</td></tr>
    </table>
    """
    courses = transcript.read_transcript_tables(html)
    assert len(courses) == 1
    assert courses[0]["name"] == "线性代数"
    assert courses[0]["semester"] == [2024, 2]


def test_grade_feed_stays_on_portal(monkeypatch):
    monkeypatch.setenv("CAMPUS_JW_ORIGIN", "http://portal.example.invalid")
    html = "$.get('/student/integratedQuery/scoreQuery/tok99/allPassingScores/callback', cb);"
    path, method = transcript.locate_grade_feed(html, transcript.ALL_PASSING_INDEX, "allPassingScores")
    assert path == "/student/integratedQuery/scoreQuery/tok99/allPassingScores/callback"
    assert method == "GET"
