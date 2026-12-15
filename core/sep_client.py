#!/usr/bin/env python3
"""Polite UCAS SEP schedule & jwxk exam fetcher using an existing authenticated Cookie."""

from __future__ import annotations

import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

import requests
from bs4 import BeautifulSoup

from core.ics_builder import make_event_uid

TZ_CN = timezone(timedelta(hours=8))
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def now_cn() -> datetime:
    return datetime.now(TZ_CN)


def clean_cookie_input(raw: str) -> str:
    """Extract clean Cookie header from raw cookies, 'Cookie: ...', cURL (bash/cmd), or fetch()."""
    s = (raw or "").strip()
    if not s:
        return ""
    # Unescape Windows cmd.exe caret escaping (Chrome/Edge Copy as cURL (cmd))
    if '^"' in s or "^\n" in s or "^\r\n" in s:
        s = re.sub(r"\^\r?\n\s*", " ", s)
        s = s.replace('^"', '"').replace("^^", "^").replace("^%", "%").replace("^&", "&")
    # Unescape bash line continuations
    s = re.sub(r"\\\r?\n\s*", " ", s)

    # 1. Match -b / --cookie in cURL
    m = re.search(r"""(?:^|\s)(?:-b|--cookie)\s+(['"])(.*?)\1""", s)
    if m:
        s = m.group(2).strip()
    else:
        # 2. Match -H 'cookie: ...' or "cookie": "..." (Copy as fetch)
        m2 = re.search(r"""(?:-H\s+['"]|[,'"\s])(?:[Cc]ookie)\s*[:"]\s*['"]?([^'"\r\n]+)['"]?""", s)
        if m2 and ("curl " in s.lower() or "fetch(" in s.lower() or "\n" in raw):
            s = m2.group(1).strip()

    s = re.sub(r"^[Cc]ookie\s*:\s*", "", s).strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1]
    return s.replace("\r", "").replace("\n", "")


def parse_cookie_pairs(cookie_str: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for part in cookie_str.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if k:
                pairs.append((k, v))
    return pairs


def parse_time_range(tr: str) -> tuple[str, str]:
    m = re.match(r"^\s*(\d{1,2}:\d{2})\s*[-–~]\s*(\d{1,2}:\d{2})\s*$", tr or "")
    if not m:
        return "08:30", "10:10"
    return m.group(1).zfill(5), m.group(2).zfill(5)


def parse_dt_cell(text: str) -> tuple[str, str]:
    m = re.search(r"(\d{4}-\d{2}-\d{2})\s+(\d{1,2}:\d{2})", text or "")
    if not m:
        return "", ""
    return m.group(1), m.group(2).zfill(5)


def normalize_sessions(
    raw_sessions: list[dict[str, Any]],
    uid_domain: str = "ucas-schedule-ics.local",
) -> list[dict[str, Any]]:
    """Normalize SEP session items and assign deterministic UIDs."""
    cleaned: list[dict[str, Any]] = []
    for item in raw_sessions:
        ev_date = str(item.get("date") or item.get("event_date") or "").strip()
        cname = str(item.get("courseName") or item.get("course_name") or "").strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", ev_date) or not cname:
            continue
        if item.get("start") and item.get("end"):
            st = str(item["start"]).strip().zfill(5)
            et = str(item["end"]).strip().zfill(5)
        elif item.get("start_time") and item.get("end_time"):
            st = str(item["start_time"]).strip().zfill(5)
            et = str(item["end_time"]).strip().zfill(5)
        else:
            st, et = parse_time_range(str(item.get("timeRange") or item.get("time_range") or ""))
        campus = str(item.get("xq") or item.get("campus") or "").strip()
        room = str(item.get("classRoomName") or item.get("room") or "").strip()
        loc = str(item.get("location") or "").strip() or " ".join(x for x in (campus, room) if x)
        wk = item.get("week")
        try:
            wk_int = int(wk) if wk is not None and str(wk).strip() != "" else None
        except ValueError:
            wk_int = None
        cleaned.append(
            {
                "source": "sep",
                "event_date": ev_date,
                "week": wk_int,
                "start_time": st,
                "end_time": et,
                "course_name": cname,
                "campus": campus,
                "room": room,
                "location": loc,
                "instructor": str(item.get("instructor") or ""),
                "course_code": str(item.get("course_code") or ""),
            }
        )

    cleaned.sort(key=lambda x: (x["event_date"], x["course_name"], x["start_time"], x["room"]))
    counts: dict[tuple[str, str], int] = {}
    for ev in cleaned:
        k = (ev["event_date"], ev["course_name"])
        idx = counts.get(k, 0)
        counts[k] = idx + 1
        ev["uid"] = make_event_uid("sep", ev["event_date"], ev["course_name"], idx, uid_domain)
    return cleaned


class SepAuthError(RuntimeError):
    """Raised when the SEP session cookie is missing or expired."""


def fetch_sep_schedule(
    cookie_str: str,
    days_ahead: int = 42,
    start_date: date | None = None,
    delay_sec: float = 0.2,
) -> dict[str, Any]:
    """Fetch upcoming daily classes via SEP's /sepCardData/schedule endpoint."""
    ck = clean_cookie_input(cookie_str)
    if not ck or "=" not in ck:
        raise SepAuthError("未提供有效的 SEP Cookie")

    today = now_cn().date()
    start_d = start_date or (today - timedelta(days=today.weekday()))
    end_d = start_d + timedelta(days=max(1, days_ahead))

    headers = {
        "Cookie": ck,
        "User-Agent": DEFAULT_UA,
        "Referer": "https://sep.ucas.ac.cn/sepCard/card",
        "Accept": "application/json, text/plain, */*",
    }

    sess = requests.Session()
    collected: list[dict[str, Any]] = []
    term_found = ""
    last_valid_d = start_d
    consecutive_oob = 0

    cur = start_d
    while cur <= end_d:
        ds = cur.strftime("%Y-%m-%d")
        resp = sess.get(
            f"https://sep.ucas.ac.cn/sepCardData/schedule?scheduleDate={ds}",
            headers=headers,
            timeout=12,
            allow_redirects=False,
        )
        if resp.status_code in (301, 302, 303, 401, 403):
            raise SepAuthError("SEP 登录态已过期（重定向至登录页），请更新 Cookie")
        try:
            payload = resp.json()
        except Exception as exc:
            raise SepAuthError("SEP 返回非 JSON，登录态可能已过期") from exc
        if payload.get("code") != 200 or not isinstance(payload.get("data"), dict):
            raise SepAuthError(f"SEP 接口返回异常：code={payload.get('code')} msg={payload.get('msg')}")

        data = payload["data"]
        if data.get("term"):
            term_found = str(data["term"])
        if data.get("error"):
            consecutive_oob += 1
            if consecutive_oob >= 3:
                break
        else:
            consecutive_oob = 0
            last_valid_d = cur
            for c in data.get("course") or []:
                if isinstance(c, dict):
                    item = dict(c)
                    item["date"] = ds
                    item["week"] = data.get("week")
                    collected.append(item)

        cur += timedelta(days=1)
        if delay_sec > 0:
            time.sleep(delay_sec)

    return {
        "term": term_found,
        "range_start": start_d.strftime("%Y-%m-%d"),
        "range_end": last_valid_d.strftime("%Y-%m-%d"),
        "sessions": collected,
    }


def fetch_jwxk_exams(cookie_str: str, delay_sec: float = 0.2) -> list[dict[str, Any]]:
    """Follow SEP -> jwxk SSO and fetch /course/examtime/<courseId> for all selected courses."""
    ck = clean_cookie_input(cookie_str)
    if not ck or "=" not in ck:
        raise SepAuthError("未提供有效的 SEP Cookie")

    sess = requests.Session()
    sess.headers.update(
        {
            "User-Agent": DEFAULT_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
    )
    for k, v in parse_cookie_pairs(ck):
        sess.cookies.set(k, v, domain="sep.ucas.ac.cn")

    r_sso = sess.get("https://sep.ucas.ac.cn/portal/site/226/821", timeout=15, allow_redirects=True)
    if "jwxk.ucas.ac.cn" not in r_sso.url:
        raise SepAuthError("未能通过 SEP SSO 进入选课系统（登录态可能已过期）")

    r_list = sess.get("https://jwxk.ucas.ac.cn/courseManage/selectedCourse", timeout=15)
    if r_list.status_code != 200 or "selectedCourse" not in r_list.url:
        raise RuntimeError(f"获取已选课程页失败 (HTTP {r_list.status_code})")

    soup = BeautifulSoup(r_list.text, "html.parser")
    courses: list[dict[str, str]] = []
    seen: set[str] = set()
    for tr in soup.select("table tbody tr"):
        exam_a = tr.select_one('a[href*="/course/examtime/"]')
        if not exam_a:
            continue
        m = re.search(r"/course/examtime/(\d+)", exam_a.get("href", ""))
        if not m or m.group(1) in seen:
            continue
        cid = m.group(1)
        seen.add(cid)
        tds = tr.find_all("td")
        ccode = tds[1].get_text(strip=True) if len(tds) > 1 else ""
        cname = tds[2].get_text(strip=True) if len(tds) > 2 else ""
        if cname:
            courses.append({"course_id": cid, "course_code": ccode, "course_name": cname})

    exams: list[dict[str, Any]] = []
    for c in courses:
        if delay_sec > 0:
            time.sleep(delay_sec)
        r_ex = sess.get(f"https://jwxk.ucas.ac.cn/course/examtime/{c['course_id']}", timeout=12)
        if r_ex.status_code != 200:
            continue
        esoup = BeautifulSoup(r_ex.text, "html.parser")
        loc = start_raw = end_raw = ""
        for tr in esoup.select("table tr"):
            th, td = tr.find("th"), tr.find("td")
            if not th or not td:
                continue
            label, val = th.get_text(strip=True), td.get_text(strip=True)
            if "考试地点" in label:
                loc = val
            elif "开始时间" in label:
                start_raw = val
            elif "结束时间" in label:
                end_raw = val
        edate, st = parse_dt_cell(start_raw)
        edate2, et = parse_dt_cell(end_raw)
        ed = edate or edate2
        is_tba = 0 if (re.match(r"^\d{4}-\d{2}-\d{2}$", ed) and st and et) else 1
        exams.append(
            {
                "course_id": c["course_id"],
                "course_code": c["course_code"],
                "course_name": c["course_name"],
                "exam_type": "",
                "exam_date": ed,
                "start_time": st,
                "end_time": et,
                "location": loc,
                "is_tba": is_tba,
            }
        )
    return exams
