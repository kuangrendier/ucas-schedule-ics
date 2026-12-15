#!/usr/bin/env python3
"""RFC 5545 iCalendar (.ics) generator with Asia/Shanghai VTIMEZONE and dual exam alerts."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any


def ics_escape(text: str) -> str:
    return (
        (text or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def fold_ics_line(line: str) -> str:
    """Fold an iCalendar content line at 75 UTF-8 octets per RFC 5545."""
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    out: list[str] = []
    cur = ""
    for ch in line:
        cand = cur + ch
        if len(cand.encode("utf-8")) > 75:
            out.append(cur)
            cur = " " + ch
        else:
            cur = cand
    if cur:
        out.append(cur)
    return "\r\n".join(out)


def make_event_uid(
    source: str,
    ev_date: str,
    course_name: str,
    slot_idx: int = 0,
    domain: str = "ucas-schedule-ics.local",
) -> str:
    raw = f"{source}|{ev_date}|{course_name}|{slot_idx}"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return f"ucas-{source}-{digest}@{domain}"


def build_ics(
    events: list[dict[str, Any]],
    term: str = "",
    alarm_minutes: int = 20,
    exams: list[dict[str, Any]] | None = None,
    cal_name_prefix: str = "国科大课表与考试",
    uid_domain: str = "ucas-schedule-ics.local",
) -> str:
    """Build a complete RFC 5545 calendar string for classes and exams."""
    dtstamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    cal_name = f"{cal_name_prefix} ({term})" if term else cal_name_prefix
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//UCAS Schedule ICS//Open Source//CN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{ics_escape(cal_name)}",
        "X-WR-TIMEZONE:Asia/Shanghai",
        "X-PUBLISHED-TTL:PT1H",
        "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
        "BEGIN:VTIMEZONE",
        "TZID:Asia/Shanghai",
        "X-LIC-LOCATION:Asia/Shanghai",
        "BEGIN:STANDARD",
        "TZOFFSETFROM:+0800",
        "TZOFFSETTO:+0800",
        "TZNAME:CST",
        "DTSTART:19700101T000000",
        "END:STANDARD",
        "END:VTIMEZONE",
    ]

    for ev in events:
        ev_date = str(ev.get("event_date") or ev.get("date") or "").strip()
        start_time = str(ev.get("start_time") or ev.get("start") or "").strip()
        end_time = str(ev.get("end_time") or ev.get("end") or "").strip()
        cname = str(ev.get("course_name") or ev.get("courseName") or "").strip()
        if not ev_date or not start_time or not end_time or not cname:
            continue

        d_compact = ev_date.replace("-", "")
        st = start_time.replace(":", "").zfill(4) + "00"
        et = end_time.replace(":", "").zfill(4) + "00"
        uid = ev.get("uid") or make_event_uid("sep", ev_date, cname, 0, uid_domain)
        loc = str(ev.get("location") or "").strip()

        desc_parts: list[str] = []
        if ev.get("week"):
            desc_parts.append(f"第 {ev['week']} 周")
        if ev.get("instructor"):
            desc_parts.append(f"教师：{ev['instructor']}")
        if ev.get("course_code"):
            desc_parts.append(f"代码：{ev['course_code']}")
        if ev.get("note"):
            desc_parts.append(f"备注：{ev['note']}")
        src_txt = "手动日程" if ev.get("source") == "manual" else "SEP 自动同步"
        desc_parts.append(f"来源：{src_txt}")
        if ev.get("updated_at"):
            desc_parts.append(f"更新：{ev['updated_at']}")

        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{uid}",
                f"DTSTAMP:{dtstamp}",
                f"SEQUENCE:{int(ev.get('seq', 1))}",
                f"DTSTART;TZID=Asia/Shanghai:{d_compact}T{st}",
                f"DTEND;TZID=Asia/Shanghai:{d_compact}T{et}",
                f"SUMMARY:{ics_escape(cname)}",
            ]
        )
        if loc:
            lines.append(f"LOCATION:{ics_escape(loc)}")
        lines.append(f"DESCRIPTION:{ics_escape(chr(10).join(desc_parts))}")

        if alarm_minutes > 0:
            room_hint = ev.get("room") or loc or "见详情"
            lines.extend(
                [
                    "BEGIN:VALARM",
                    "ACTION:DISPLAY",
                    f"TRIGGER:-PT{alarm_minutes}M",
                    f"DESCRIPTION:{ics_escape(f'{cname} 即将开始（{room_hint}）')}",
                    "END:VALARM",
                ]
            )
        lines.append("END:VEVENT")

    for ex in exams or []:
        if int(ex.get("is_tba", 0)):
            continue
        edate = str(ex.get("exam_date") or ex.get("examDate") or "").strip()
        start_time = str(ex.get("start_time") or ex.get("startTime") or "").strip()
        end_time = str(ex.get("end_time") or ex.get("endTime") or "").strip()
        cname = str(ex.get("course_name") or ex.get("courseName") or "").strip()
        cid = str(ex.get("course_id") or ex.get("courseId") or hashlib.sha1(cname.encode()).hexdigest()[:8])
        if not edate or not start_time or not end_time or not cname:
            continue

        d_compact = edate.replace("-", "")
        st = start_time.replace(":", "").zfill(4) + "00"
        et = end_time.replace(":", "").zfill(4) + "00"
        etype = str(ex.get("exam_type") or ex.get("examType") or "").strip()
        title = f"📝 [考试] {cname}" + (f"（{etype}）" if etype else "")
        loc = str(ex.get("location") or "").strip()

        desc_parts = []
        if etype:
            desc_parts.append(f"考核方式：{etype}")
        if ex.get("course_code") or ex.get("courseCode"):
            desc_parts.append(f"课程代码：{ex.get('course_code') or ex.get('courseCode')}")
        if loc:
            desc_parts.append(f"考场地点：{loc}")
        desc_parts.append("来源：国科大选课系统自动同步")
        if ex.get("updated_at"):
            desc_parts.append(f"更新：{ex['updated_at']}")

        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:ucas-exam-{cid}@{uid_domain}",
                f"DTSTAMP:{dtstamp}",
                f"SEQUENCE:{int(ex.get('seq', 1))}",
                f"DTSTART;TZID=Asia/Shanghai:{d_compact}T{st}",
                f"DTEND;TZID=Asia/Shanghai:{d_compact}T{et}",
                f"SUMMARY:{ics_escape(title)}",
                "CATEGORIES:考试",
            ]
        )
        if loc:
            lines.append(f"LOCATION:{ics_escape(loc)}")
        lines.append(f"DESCRIPTION:{ics_escape(chr(10).join(desc_parts))}")

        if alarm_minutes > 0:
            loc_day = loc or "待定"
            loc_hr = loc or "见详情"
            lines.extend(
                [
                    "BEGIN:VALARM",
                    "ACTION:DISPLAY",
                    "TRIGGER:-P1D",
                    f"DESCRIPTION:{ics_escape(f'明天考试：{cname}（{start_time} · {loc_day}）')}",
                    "END:VALARM",
                    "BEGIN:VALARM",
                    "ACTION:DISPLAY",
                    "TRIGGER:-PT60M",
                    f"DESCRIPTION:{ics_escape(f'1小时后考试：{cname}（{loc_hr}）')}",
                    "END:VALARM",
                ]
            )
        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    return "\r\n".join(fold_ics_line(ln) for ln in lines) + "\r\n"
