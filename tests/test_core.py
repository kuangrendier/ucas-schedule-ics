#!/usr/bin/env python3
"""Unit tests for UCAS Schedule ICS core modules (no network calls required)."""

from __future__ import annotations

import os
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.ics_builder import build_ics, fold_ics_line
from core.sep_client import clean_cookie_input, normalize_sessions


class TestCookieCleaning(unittest.TestCase):
    def test_raw_and_header(self) -> None:
        self.assertEqual(
            clean_cookie_input("JSESSIONID=abc; sepuser=\"bW9jaw==\""),
            'JSESSIONID=abc; sepuser="bW9jaw=="',
        )
        self.assertEqual(
            clean_cookie_input("Cookie: JSESSIONID=abc; sepuser=\"bW9jaw==\""),
            'JSESSIONID=abc; sepuser="bW9jaw=="',
        )

    def test_curl_bash(self) -> None:
        sample = (
            "curl 'https://sep.ucas.ac.cn/sepCardData/schedule?scheduleDate=2026-09-01' \\\n"
            "  -H 'accept: application/json' \\\n"
            "  -b 'JSESSIONID=bash123; sepuser=\"dGVzdA==\"'"
        )
        self.assertEqual(clean_cookie_input(sample), 'JSESSIONID=bash123; sepuser="dGVzdA=="')

    def test_curl_windows_cmd(self) -> None:
        sample = (
            'curl ^"https://sep.ucas.ac.cn/sepCardData/schedule^" ^\n'
            '  -H ^"accept: */*^" ^\n'
            '  -b ^"JSESSIONID=win999; sepuser=ok^"'
        )
        self.assertEqual(clean_cookie_input(sample), "JSESSIONID=win999; sepuser=ok")


class TestICSBuilder(unittest.TestCase):
    def test_classes_and_exams_ics(self) -> None:
        sessions = normalize_sessions(
            [
                {
                    "date": "2026-10-12",
                    "week": 6,
                    "courseName": "高等算法设计",
                    "timeRange": "08:30-11:10",
                    "xq": "雁栖湖园区",
                    "classRoomName": "教一楼101",
                }
            ]
        )
        exams = [
            {
                "course_id": "100001",
                "course_code": "DEMO001",
                "course_name": "高等算法设计",
                "exam_type": "闭卷笔试",
                "exam_date": "2026-12-20",
                "start_time": "14:00",
                "end_time": "16:00",
                "location": "教一楼201,教一楼202",
                "is_tba": 0,
            },
            {
                "course_id": "100002",
                "course_name": "未公布课程",
                "is_tba": 1,
            },
        ]
        ics = build_ics(sessions, term="2026秋", alarm_minutes=20, exams=exams)
        self.assertIn("BEGIN:VCALENDAR\r\n", ics)
        self.assertIn("TZID:Asia/Shanghai\r\n", ics)
        self.assertEqual(ics.count("BEGIN:VEVENT\r\n"), 2)
        self.assertIn("SUMMARY:高等算法设计\r\n", ics)
        self.assertIn("SUMMARY:📝 [考试] 高等算法设计（闭卷笔试）\r\n", ics)
        self.assertIn("TRIGGER:-PT20M\r\n", ics)
        self.assertIn("TRIGGER:-P1D\r\n", ics)
        self.assertIn("TRIGGER:-PT60M\r\n", ics)
        # Verify RFC 5545 folding: every physical line <= 75 UTF-8 octets
        for raw_line in ics.split("\r\n"):
            self.assertLessEqual(len(raw_line.encode("utf-8")), 75, f"Line too long: {raw_line}")

    def test_fold_line(self) -> None:
        long_cn = "DESCRIPTION:" + "国科大雁栖湖校区教室通知" * 10
        folded = fold_ics_line(long_cn)
        for part in folded.split("\r\n"):
            self.assertLessEqual(len(part.encode("utf-8")), 75)


if __name__ == "__main__":
    unittest.main()
