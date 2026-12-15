#!/usr/bin/env python3
"""Self-hosted UCAS SEP Dynamic Schedule & Exam .ics Subscription Server (Sanitized OSS Edition)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import asynccontextmanager
from datetime import date, timedelta
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, Form, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.ics_builder import build_ics
from core.sep_client import (
    SepAuthError,
    clean_cookie_input,
    fetch_jwxk_exams,
    fetch_sep_schedule,
    normalize_sessions,
    now_cn,
)

DATA_DIR = os.environ.get("DATA_DIR", os.path.join(REPO_ROOT, "data"))
DB_PATH = os.path.join(DATA_DIR, "schedule.db")
URL_PREFIX = os.environ.get("URL_PREFIX", "").rstrip("/")
PUBLIC_BASE_ENV = os.environ.get("PUBLIC_BASE", "").rstrip("/")
AUTO_POLL_INTERVAL_SEC = int(os.environ.get("POLL_INTERVAL_HOURS", "2")) * 3600

os.makedirs(DATA_DIR, exist_ok=True)

WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
_SYNC_LOCK = threading.Lock()
_STOP_EVENT = threading.Event()


def now_str() -> str:
    return now_cn().strftime("%Y-%m-%d %H:%M:%S")


def esc(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def p(subpath: str) -> str:
    """Prefix internal paths with configured URL_PREFIX ('' or '/schedule')."""
    if not subpath.startswith("/"):
        subpath = "/" + subpath
    return f"{URL_PREFIX}{subpath}"


def resolve_public_base(request: Request) -> str:
    if PUBLIC_BASE_ENV:
        return PUBLIC_BASE_ENV
    base = str(request.base_url).rstrip("/")
    return f"{base}{URL_PREFIX}" if (URL_PREFIX and not base.endswith(URL_PREFIX)) else base


# ---------------------------------------------------------------------- db ---

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def get_cfg(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_cfg(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO config(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def _hash_password(pwd: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"), salt.encode(), 200_000).hex()
    return f"pbkdf2${salt}${dk}"


def init_db() -> None:
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                uid TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                event_date TEXT NOT NULL,
                week INTEGER,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                course_name TEXT NOT NULL,
                campus TEXT NOT NULL DEFAULT '',
                room TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                instructor TEXT NOT NULL DEFAULT '',
                course_code TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                seq INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_date ON events(event_date, start_time);
            CREATE TABLE IF NOT EXISTS changelog (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                change_type TEXT NOT NULL,
                event_date TEXT NOT NULL,
                course_name TEXT NOT NULL,
                summary TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS exams (
                course_id TEXT PRIMARY KEY,
                course_code TEXT NOT NULL DEFAULT '',
                course_name TEXT NOT NULL,
                exam_type TEXT NOT NULL DEFAULT '',
                exam_date TEXT NOT NULL DEFAULT '',
                start_time TEXT NOT NULL DEFAULT '',
                end_time TEXT NOT NULL DEFAULT '',
                location TEXT NOT NULL DEFAULT '',
                is_tba INTEGER NOT NULL DEFAULT 1,
                seq INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            );
            """
        )
        if not get_cfg(conn, "cal_token"):
            set_cfg(conn, "cal_token", secrets.token_urlsafe(24))
        if not get_cfg(conn, "push_token"):
            set_cfg(conn, "push_token", secrets.token_urlsafe(24))
        if not get_cfg(conn, "auto_sync_enabled"):
            set_cfg(conn, "auto_sync_enabled", "0")
        if not get_cfg(conn, "session_secret"):
            set_cfg(conn, "session_secret", secrets.token_hex(32))

        env_user = os.environ.get("AUTH_USER", "").strip()
        env_pass = os.environ.get("AUTH_PASSWORD", "").strip()
        if env_user:
            set_cfg(conn, "auth_user", env_user)
        elif not get_cfg(conn, "auth_user"):
            set_cfg(conn, "auth_user", "admin")

        if env_pass:
            set_cfg(conn, "auth_pass_hash", _hash_password(env_pass))
        elif not get_cfg(conn, "auth_pass_hash"):
            gen_pass = secrets.token_urlsafe(12)
            set_cfg(conn, "auth_pass_hash", _hash_password(gen_pass))
            u = get_cfg(conn, "auth_user", "admin")
            print(f"[UCAS Schedule] First-run credentials generated -> username: {u}  password: {gen_pass}", flush=True)


# ------------------------------------------------------------ sync & diff ---

def _apply_sep_sync(
    conn: sqlite3.Connection,
    sessions: list[dict[str, Any]],
    range_start: str,
    range_end: str,
    term: str = "",
    source_label: str = "sep",
    record_diff: bool = True,
) -> dict[str, int]:
    norm = normalize_sessions(sessions)
    incoming = {ev["uid"]: ev for ev in norm if range_start <= ev["event_date"] <= range_end}
    existing_rows = conn.execute(
        "SELECT * FROM events WHERE source='sep' AND event_date >= ? AND event_date <= ?",
        (range_start, range_end),
    ).fetchall()
    existing = {r["uid"]: dict(r) for r in existing_rows}

    ts = now_str()
    added = removed = changed = unchanged = 0

    for uid, ev in incoming.items():
        old = existing.get(uid)
        if old is None:
            conn.execute(
                """
                INSERT INTO events(uid, source, event_date, week, start_time, end_time,
                    course_name, campus, room, location, instructor, course_code, note, seq, updated_at)
                VALUES(?, 'sep', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 1, ?)
                """,
                (
                    uid, ev["event_date"], ev["week"], ev["start_time"], ev["end_time"],
                    ev["course_name"], ev["campus"], ev["room"], ev["location"],
                    ev["instructor"], ev["course_code"], ts,
                ),
            )
            added += 1
            if record_diff:
                conn.execute(
                    "INSERT INTO changelog(created_at, change_type, event_date, course_name, summary) "
                    "VALUES(?, 'added', ?, ?, ?)",
                    (ts, ev["event_date"], ev["course_name"],
                     f"新增排课：{ev['start_time']}-{ev['end_time']} · {ev['location'] or '待定'}"),
                )
        else:
            diffs = []
            if old["start_time"] != ev["start_time"] or old["end_time"] != ev["end_time"]:
                diffs.append(f"时间 {old['start_time']}-{old['end_time']} → {ev['start_time']}-{ev['end_time']}")
            if old["location"] != ev["location"]:
                diffs.append(f"教室 {old['location'] or '无'} → {ev['location'] or '无'}")
            if diffs:
                new_seq = int(old.get("seq", 1)) + 1
                conn.execute(
                    """
                    UPDATE events SET week=?, start_time=?, end_time=?, campus=?, room=?,
                        location=?, seq=?, updated_at=?
                    WHERE uid=?
                    """,
                    (ev["week"], ev["start_time"], ev["end_time"], ev["campus"], ev["room"],
                     ev["location"], new_seq, ts, uid),
                )
                changed += 1
                if record_diff:
                    conn.execute(
                        "INSERT INTO changelog(created_at, change_type, event_date, course_name, summary) "
                        "VALUES(?, 'changed', ?, ?, ?)",
                        (ts, ev["event_date"], ev["course_name"], "；".join(diffs)),
                    )
            else:
                unchanged += 1

    for uid, old in existing.items():
        if uid not in incoming:
            conn.execute("DELETE FROM events WHERE uid=?", (uid,))
            removed += 1
            if record_diff:
                conn.execute(
                    "INSERT INTO changelog(created_at, change_type, event_date, course_name, summary) "
                    "VALUES(?, 'removed', ?, ?, ?)",
                    (ts, old["event_date"], old["course_name"],
                     f"取消/调离：{old['start_time']}-{old['end_time']} · {old['location'] or '无'}"),
                )

    if term:
        set_cfg(conn, "term", term)
    set_cfg(conn, "last_sync_at", ts)
    set_cfg(conn, "last_sync_source", source_label)
    set_cfg(conn, "last_sync_status", "ok")
    msg = f"同步区间 {range_start} ~ {range_end}，共 {len(incoming)} 节课" + (
        f"（+{added} / ~{changed} / -{removed}）" if record_diff else ""
    )
    set_cfg(conn, "last_sync_msg", msg)
    return {"total": len(incoming), "added": added, "changed": changed, "removed": removed, "unchanged": unchanged}


def _apply_exams_sync(conn: sqlite3.Connection, exams: list[dict[str, Any]], record_diff: bool = True) -> dict[str, int]:
    ts = now_str()
    existing = {r["course_id"]: dict(r) for r in conn.execute("SELECT * FROM exams").fetchall()}
    added = changed = scheduled = 0
    for item in exams:
        cid = str(item.get("course_id") or item.get("courseId") or "").strip()
        cname = str(item.get("course_name") or item.get("courseName") or "").strip()
        if not cid or not cname:
            continue
        ccode = str(item.get("course_code") or item.get("courseCode") or "").strip()
        edate = str(item.get("exam_date") or item.get("examDate") or "").strip()
        st = str(item.get("start_time") or item.get("startTime") or "").strip()
        et = str(item.get("end_time") or item.get("endTime") or "").strip()
        loc = str(item.get("location") or "").strip()
        is_tba = 0 if (re.match(r"^\d{4}-\d{2}-\d{2}$", edate) and st and et) else 1
        if not is_tba:
            scheduled += 1
        old = existing.get(cid)
        etype = str(item.get("exam_type") or item.get("examType") or (old["exam_type"] if old else "") or "").strip()

        if old is None:
            conn.execute(
                """
                INSERT INTO exams(course_id, course_code, course_name, exam_type, exam_date,
                    start_time, end_time, location, is_tba, seq, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (cid, ccode, cname, etype, edate, st, et, loc, is_tba, ts),
            )
            if not is_tba:
                added += 1
                if record_diff:
                    conn.execute(
                        "INSERT INTO changelog(created_at, change_type, event_date, course_name, summary) "
                        "VALUES(?, 'added', ?, ?, ?)",
                        (ts, edate, f"[考试] {cname}", f"新增考试：{st}-{et} · {loc or '地点待定'}"),
                    )
        else:
            was_tba = int(old.get("is_tba", 1))
            diffs = []
            if was_tba and not is_tba:
                diffs.append(f"考试已公布：{edate} {st}-{et} · {loc or '地点待定'}")
            elif not was_tba and is_tba:
                diffs.append(f"考试时间被撤回（原 {old['exam_date']} {old['start_time']}-{old['end_time']}）")
            elif not is_tba:
                if old["exam_date"] != edate or old["start_time"] != st or old["end_time"] != et:
                    diffs.append(f"考试时间 {old['exam_date']} {old['start_time']}-{old['end_time']} → {edate} {st}-{et}")
                if old["location"] != loc:
                    diffs.append(f"考场 {old['location'] or '无'} → {loc or '无'}")
            new_seq = int(old.get("seq", 1)) + (1 if diffs else 0)
            conn.execute(
                """
                UPDATE exams SET course_code=?, course_name=?, exam_type=?, exam_date=?,
                    start_time=?, end_time=?, location=?, is_tba=?, seq=?, updated_at=?
                WHERE course_id=?
                """,
                (ccode or old["course_code"], cname, etype, edate, st, et, loc, is_tba, new_seq, ts, cid),
            )
            if diffs:
                changed += 1
                if record_diff:
                    conn.execute(
                        "INSERT INTO changelog(created_at, change_type, event_date, course_name, summary) "
                        "VALUES(?, 'changed', ?, ?, ?)",
                        (ts, edate or old["exam_date"] or now_cn().strftime("%Y-%m-%d"), f"[考试] {cname}", "；".join(diffs)),
                    )
    return {"total_courses": len(exams), "scheduled": scheduled, "added": added, "changed": changed}


def poll_sep_with_cookie(days_ahead: int = 42, source_label: str = "Cookie 自动同步") -> dict[str, Any]:
    with _SYNC_LOCK:
        with db() as conn:
            cookie = get_cfg(conn, "sep_cookie", "").strip()
        if not cookie:
            return {"ok": False, "status": "no_cookie", "msg": "未配置 SEP Cookie"}

        try:
            sched = fetch_sep_schedule(cookie, days_ahead=days_ahead)
        except SepAuthError as exc:
            with db() as conn:
                set_cfg(conn, "last_sync_status", "expired")
                set_cfg(conn, "last_sync_msg", f"{now_str()} {exc}")
            return {"ok": False, "status": "expired", "msg": str(exc)}
        except Exception as exc:  # noqa: BLE001
            with db() as conn:
                set_cfg(conn, "last_sync_status", "error")
                set_cfg(conn, "last_sync_msg", f"同步失败：{type(exc).__name__}")
            return {"ok": False, "status": "error", "msg": f"请求 SEP 失败：{exc}"}

        with db() as conn:
            stats = _apply_sep_sync(
                conn,
                sessions=sched["sessions"],
                range_start=sched["range_start"],
                range_end=sched["range_end"],
                term=sched["term"],
                source_label=source_label,
                record_diff=True,
            )

        exam_note = ""
        try:
            exams = fetch_jwxk_exams(cookie)
            with db() as conn:
                es = _apply_exams_sync(conn, exams, record_diff=True)
            exam_note = f"；考试 {es['scheduled']}/{es['total_courses']} 门已公布"
            if es["added"] or es["changed"]:
                exam_note += f"（+{es['added']} ~{es['changed']}）"
        except Exception as exc:  # noqa: BLE001
            exam_note = f"（考试同步跳过：{type(exc).__name__}）"

        if exam_note:
            with db() as conn:
                set_cfg(conn, "last_sync_msg", get_cfg(conn, "last_sync_msg", "") + exam_note)

        return {"ok": True, "status": "ok", "stats": stats, "exam_note": exam_note}


def _auto_poll_loop() -> None:
    while not _STOP_EVENT.wait(AUTO_POLL_INTERVAL_SEC):
        try:
            with db() as conn:
                enabled = get_cfg(conn, "auto_sync_enabled", "0") == "1"
                has_cookie = bool(get_cfg(conn, "sep_cookie", "").strip())
            if enabled and has_cookie:
                poll_sep_with_cookie(days_ahead=42, source_label="定时自动同步")
        except Exception:
            pass


# --------------------------------------------------------------- FastAPI ---

@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    threading.Thread(target=_auto_poll_loop, daemon=True).start()
    yield
    _STOP_EVENT.set()


app = FastAPI(title="UCAS Schedule ICS", docs_url=None, redoc_url=None, lifespan=lifespan)


def _verify_password(conn: sqlite3.Connection, user: str, pwd: str) -> bool:
    exp_user = get_cfg(conn, "auth_user", "admin")
    stored = get_cfg(conn, "auth_pass_hash", "")
    if not secrets.compare_digest(user.strip(), exp_user):
        return False
    parts = stored.split("$")
    if len(parts) != 3 or parts[0] != "pbkdf2":
        return False
    _, salt, expected_hex = parts
    dk = hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"), salt.encode(), 200_000).hex()
    return secrets.compare_digest(dk, expected_hex)


def _sign_session(secret: str, user: str, ttl_sec: int = 30 * 86400) -> str:
    exp = int(time.time()) + ttl_sec
    payload = f"{user}|{exp}"
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}|{sig}"


def _check_session(request: Request) -> bool:
    with db() as conn:
        secret = get_cfg(conn, "session_secret", "")
        exp_user = get_cfg(conn, "auth_user", "admin")
        raw = request.cookies.get("sched_session", "")
        if raw and secret:
            parts = raw.split("|")
            if len(parts) == 3:
                u, exp_s, sig = parts
                try:
                    if int(exp_s) > int(time.time()) and secrets.compare_digest(u, exp_user):
                        want = hmac.new(secret.encode(), f"{u}|{exp_s}".encode(), hashlib.sha256).hexdigest()
                        if secrets.compare_digest(sig, want):
                            return True
                except ValueError:
                    pass
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("basic "):
            try:
                dec = base64.b64decode(auth[6:].strip()).decode("utf-8")
                if ":" in dec:
                    u, pw = dec.split(":", 1)
                    if _verify_password(conn, u, pw):
                        return True
            except Exception:
                pass
    return False


def _redirect(path: str, msg: str | None = None, err: str | None = None) -> RedirectResponse:
    params = []
    if msg:
        params.append(f"msg={quote(msg, safe='')}")
    if err:
        params.append(f"err={quote(err, safe='')}")
    qs = ("?" + "&".join(params)) if params else ""
    return RedirectResponse(f"{path}{qs}", status_code=303)


def _cors_headers(origin: str | None) -> dict[str, str]:
    allowed = ("https://sep.ucas.ac.cn", "https://xkgodj.ucas.ac.cn", "https://jwxk.ucas.ac.cn")
    use_origin = origin if origin in allowed else allowed[0]
    return {
        "Access-Control-Allow-Origin": use_origin,
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, X-Sync-Token",
        "Access-Control-Max-Age": "3600",
    }


def _build_bookmarklet(push_url: str, push_token: str) -> str:
    js = (
        "(async()=>{"
        "if(!location.hostname.includes('sep.ucas.ac.cn')){alert('请先打开已登录的 SEP 个人工作台页面再点此书签');return;}"
        "const b=document.createElement('div');"
        "b.style='position:fixed;top:16px;right:16px;z-index:999999;background:#111c31;color:#fff;padding:12px 16px;border-radius:12px;font:14px/1.5 sans-serif;box-shadow:0 8px 24px rgba(0,0,0,.35)';"
        "b.textContent='正在同步未来 6 周课表...';document.body.appendChild(b);"
        "const pad=n=>String(n).padStart(2,'0');"
        "const fmt=d=>d.getFullYear()+'-'+pad(d.getMonth()+1)+'-'+pad(d.getDate());"
        "const now=new Date();const mon=new Date(now);mon.setDate(now.getDate()-((now.getDay()+6)%7));"
        "const sessions=[];let term='';let lastD=fmt(mon);let oob=0;"
        "for(let i=0;i<42;i++){"
        "const d=new Date(mon);d.setDate(mon.getDate()+i);const ds=fmt(d);"
        "b.textContent='同步中 ('+(i+1)+'/42): '+ds;"
        "const r=await fetch('/sepCardData/schedule?scheduleDate='+ds,{credentials:'include'});"
        "const j=await r.json();if(j.code!==200||!j.data){b.textContent='SEP 登录态异常，请刷新重试';return;}"
        "if(j.data.term)term=j.data.term;"
        "if(j.data.error){oob++;if(oob>=3)break;continue;}oob=0;lastD=ds;"
        "for(const c of(j.data.course||[]))sessions.push({...c,date:ds,week:j.data.week});"
        "await new Promise(r=>setTimeout(r,80));}"
        "b.textContent='正在推送至服务器...';"
        f"const pr=await fetch({json.dumps(push_url)},{{method:'POST',headers:{{'Content-Type':'application/json','X-Sync-Token':{json.dumps(push_token)}}},body:JSON.stringify({{term,range_start:fmt(mon),range_end:lastD,sessions}})}});"
        "const res=await pr.json();"
        "if(res.ok){const s=res.stats;b.style.background='#047857';b.textContent='同步成功！共 '+s.total+' 节课 (+'+s.added+' ~'+s.changed+' -'+s.removed+')';}"
        "else{b.style.background='#b91c1c';b.textContent='推送失败: '+(res.detail||res.msg||'未知错误');}"
        "setTimeout(()=>b.remove(),6000);})();"
    )
    return "javascript:" + js


# --------------------------------------------------------------- ICS API ---

@app.get("/cal/{token}.ics")
def ics_feed(
    token: str,
    alarm: int = Query(default=20, ge=0, le=180),
    exams: int = Query(default=1, ge=0, le=1),
    dl: int = Query(default=0),
) -> Response:
    with db() as conn:
        expected = get_cfg(conn, "cal_token", "")
        if not expected or not secrets.compare_digest(token, expected):
            raise HTTPException(status_code=404, detail="Not found")
        term = get_cfg(conn, "term", "")
        rows = [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY event_date ASC, start_time ASC").fetchall()]
        exam_rows = (
            [dict(r) for r in conn.execute("SELECT * FROM exams WHERE is_tba=0 ORDER BY exam_date ASC, start_time ASC").fetchall()]
            if exams
            else []
        )
    content = build_ics(rows, term=term, alarm_minutes=alarm, exams=exam_rows)
    headers = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache"}
    if dl:
        headers["Content-Disposition"] = 'attachment; filename="ucas-schedule.ics"'
    return Response(content=content, media_type="text/calendar; charset=utf-8", headers=headers)


# -------------------------------------------------------------- Push API ---

@app.options("/api/push")
def api_push_options(request: Request) -> Response:
    return Response(status_code=204, headers=_cors_headers(request.headers.get("origin")))


@app.post("/api/push")
async def api_push(request: Request, x_sync_token: str | None = Header(default=None)) -> JSONResponse:
    cors = _cors_headers(request.headers.get("origin"))
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "msg": "Invalid JSON"}, status_code=400, headers=cors)

    tok = x_sync_token or str(payload.get("token") or "")
    with db() as conn:
        expected = get_cfg(conn, "push_token", "")
        if not expected or not secrets.compare_digest(tok, expected):
            return JSONResponse({"ok": False, "msg": "Invalid sync token"}, status_code=403, headers=cors)
        r_start = str(payload.get("range_start") or "")
        r_end = str(payload.get("range_end") or "")
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", r_start) or not re.match(r"^\d{4}-\d{2}-\d{2}$", r_end):
            return JSONResponse({"ok": False, "msg": "Invalid date range"}, status_code=400, headers=cors)
        stats = _apply_sep_sync(
            conn,
            sessions=payload.get("sessions") or [],
            range_start=r_start,
            range_end=r_end,
            term=str(payload.get("term") or ""),
            source_label="SEP 书签一键同步",
            record_diff=True,
        )
        if isinstance(payload.get("exams"), list):
            _apply_exams_sync(conn, payload["exams"], record_diff=True)
    return JSONResponse({"ok": True, "stats": stats}, headers=cors)


# --------------------------------------------------------------- Web UI ---

CSS = """
*{box-sizing:border-box;margin:0;padding:0;-webkit-tap-highlight-color:transparent}
:root{
  --bg1:#f4f7fc; --bg2:#e8effa; --card:#ffffff; --card-alt:#f8fafd; --line:#e2e8f4;
  --fg:#131b2b; --dim:#64748b; --accent:#4f6bed; --accent2:#7c3aed;
  --shadow:0 1px 2px rgba(15,23,42,.04), 0 8px 24px rgba(15,23,42,.06);
  --ok-bg:rgba(16,185,129,.12); --ok-fg:#047857;
  --warn-bg:rgba(245,158,11,.15); --warn-fg:#b45309;
  --bad-bg:rgba(239,68,68,.12); --bad-fg:#b91c1c;
  --info-bg:rgba(79,107,237,.10); --info-fg:#3730a3;
}
:root[data-theme="dark"]{
  --bg1:#09101e; --bg2:#0d1629; --card:#111c31; --card-alt:#16233b; --line:#1f2e47;
  --fg:#eaf0fa; --dim:#90a4c0; --accent:#708dff; --accent2:#a78bfa;
  --shadow:0 1px 2px rgba(0,0,0,.45), 0 12px 32px rgba(0,0,0,.38);
  --ok-bg:rgba(16,185,129,.18); --ok-fg:#4ade80;
  --warn-bg:rgba(245,158,11,.18); --warn-fg:#fbbf24;
  --bad-bg:rgba(239,68,68,.18); --bad-fg:#f87171;
  --info-bg:rgba(112,141,255,.16); --info-fg:#a5b4fc;
}
@media (prefers-color-scheme: dark){
  :root:not([data-theme="light"]){
    --bg1:#09101e; --bg2:#0d1629; --card:#111c31; --card-alt:#16233b; --line:#1f2e47;
    --fg:#eaf0fa; --dim:#90a4c0; --accent:#708dff; --accent2:#a78bfa;
    --shadow:0 1px 2px rgba(0,0,0,.45), 0 12px 32px rgba(0,0,0,.38);
    --ok-bg:rgba(16,185,129,.18); --ok-fg:#4ade80;
    --warn-bg:rgba(245,158,11,.18); --warn-fg:#fbbf24;
    --bad-bg:rgba(239,68,68,.18); --bad-fg:#f87171;
    --info-bg:rgba(112,141,255,.16); --info-fg:#a5b4fc;
  }
}
body{
  background:linear-gradient(180deg,var(--bg1),var(--bg2)) fixed;color:var(--fg);
  font:14.5px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  padding:20px 16px calc(48px + env(safe-area-inset-bottom));
  max-width:940px;margin:0 auto;min-height:100vh;
}
.topbar{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;margin-bottom:14px}
h1{font-size:23px;font-weight:800;letter-spacing:-.4px}
h2{font-size:12px;margin:0 0 12px;color:var(--dim);font-weight:750;text-transform:uppercase;letter-spacing:.6px;
  display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}
.sub{color:var(--dim);font-size:13px;margin-top:2px}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:18px;margin-bottom:14px;box-shadow:var(--shadow)}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px}
input,select,textarea{width:100%;padding:10px 12px;border-radius:10px;border:1.5px solid var(--line);
  background:var(--card);color:var(--fg);font-size:14px;font-family:inherit}
input:focus,textarea:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px rgba(79,107,237,.14)}
button,.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;padding:9px 15px;border:none;
  border-radius:10px;background:linear-gradient(135deg,var(--accent),var(--accent2));color:#fff;
  font-size:13.5px;font-weight:700;font-family:inherit;cursor:pointer;text-decoration:none;white-space:nowrap}
button.ghost,.btn.ghost{background:var(--card-alt);border:1.5px solid var(--line);color:var(--fg)}
button.sm,.btn.sm{padding:6px 11px;font-size:12.5px}
.tag{display:inline-flex;align-items:center;padding:3px 9px;border-radius:999px;font-size:11.5px;font-weight:700;white-space:nowrap}
.tag.ok{background:var(--ok-bg);color:var(--ok-fg)}
.tag.warn{background:var(--warn-bg);color:var(--warn-fg)}
.tag.bad{background:var(--bad-bg);color:var(--bad-fg)}
.tag.info{background:var(--info-bg);color:var(--info-fg)}
.tag.dim{background:rgba(100,116,139,.14);color:var(--dim)}
.alert{padding:11px 14px;border-radius:12px;margin-bottom:14px;font-size:13.5px}
.alert.ok{background:var(--ok-bg);color:var(--ok-fg)}
.alert.bad{background:var(--bad-bg);color:var(--bad-fg)}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-variant-numeric:tabular-nums}
.note{font-size:12.5px;color:var(--dim);line-height:1.65}
.url-box{display:flex;gap:8px;align-items:center;background:var(--card-alt);border:1px solid var(--line);
  border-radius:11px;padding:8px 10px}
.url-box code{flex:1;overflow-x:auto;font-size:12.5px;white-space:nowrap;color:var(--fg)}
.day-block{border:1px solid var(--line);border-radius:13px;padding:12px 14px;margin-bottom:10px;background:var(--card-alt)}
.day-block.today{border-color:var(--accent);box-shadow:0 0 0 2px rgba(79,107,237,.16)}
.day-head{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;font-weight:750;font-size:14px}
.ev-item{display:flex;gap:12px;align-items:flex-start;padding:9px 10px;border-radius:10px;background:var(--card);
  border:1px solid var(--line);margin-bottom:6px}
.ev-item:last-child{margin-bottom:0}
.ev-time{min-width:96px;font-weight:750;color:var(--accent);font-size:13px}
.ev-main{flex:1;min-width:0}
.ev-title{font-weight:750;font-size:14.5px}
.ev-meta{font-size:12px;color:var(--dim);margin-top:2px}
.bmark{display:inline-flex;align-items:center;gap:6px;padding:8px 14px;border-radius:10px;
  background:linear-gradient(135deg,#10b981,#059669);color:#fff;font-weight:750;font-size:13px;text-decoration:none}
details summary{cursor:pointer;font-weight:700;font-size:13px;color:var(--accent)}
.field label{display:block;font-size:11.5px;color:var(--dim);font-weight:650;margin-bottom:4px}
"""


@app.get("/login", response_class=HTMLResponse)
def login_page(err: str | None = Query(default=None)) -> HTMLResponse:
    with db() as conn:
        default_user = get_cfg(conn, "auth_user", "admin")
    err_html = f'<div class="alert bad">{esc(err)}</div>' if err else ""
    return HTMLResponse(
        f"""<!doctype html><html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>登录 · 国科大动态课表</title><style>{CSS}</style>
</head><body style="max-width:440px;padding-top:10vh">
<div class="card">
  <h1 style="margin-bottom:4px">国科大动态课表</h1>
  <div class="sub" style="margin-bottom:16px">登录后查看周课表、考试倒计时与同步设置</div>
  {err_html}
  <form method="post" action="{p('/login')}">
    <div class="field" style="margin-bottom:10px">
      <label>用户名</label>
      <input name="username" value="{esc(default_user)}" required autocomplete="username">
    </div>
    <div class="field" style="margin-bottom:14px">
      <label>密码</label>
      <input name="password" type="password" required autocomplete="current-password" autofocus>
    </div>
    <button type="submit" style="width:100%">登录（保持 30 天）</button>
  </form>
</div>
</body></html>"""
    )


@app.post("/login")
def do_login(request: Request, username: str = Form(...), password: str = Form(...)) -> Response:
    with db() as conn:
        if not _verify_password(conn, username, password):
            return _redirect(p("/login"), err="用户名或密码错误")
        secret = get_cfg(conn, "session_secret")
        user = get_cfg(conn, "auth_user", "admin")
    token = _sign_session(secret, user)
    is_https = resolve_public_base(request).startswith("https://") or request.url.scheme == "https"
    resp = RedirectResponse(p("/"), status_code=303)
    resp.set_cookie(
        key="sched_session",
        value=token,
        max_age=30 * 86400,
        path=URL_PREFIX or "/",
        httponly=True,
        secure=is_https,
        samesite="lax",
    )
    return resp


@app.post("/logout")
def do_logout() -> Response:
    resp = RedirectResponse(p("/login"), status_code=303)
    resp.delete_cookie(key="sched_session", path=URL_PREFIX or "/")
    return resp


@app.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    week_offset: int = Query(default=0, ge=-20, le=30),
    msg: str | None = Query(default=None),
    err: str | None = Query(default=None),
) -> Response:
    if not _check_session(request):
        return RedirectResponse(p("/login"), status_code=303)

    today = now_cn().date()
    cur_monday = today - timedelta(days=today.weekday())
    view_monday = cur_monday + timedelta(days=7 * week_offset)
    view_sunday = view_monday + timedelta(days=6)
    vs, ve = view_monday.strftime("%Y-%m-%d"), view_sunday.strftime("%Y-%m-%d")

    with db() as conn:
        cal_token = get_cfg(conn, "cal_token")
        push_token = get_cfg(conn, "push_token")
        term = get_cfg(conn, "term", "待首次同步")
        last_sync_at = get_cfg(conn, "last_sync_at", "尚未同步")
        last_sync_src = get_cfg(conn, "last_sync_source", "")
        last_sync_status = get_cfg(conn, "last_sync_status", "idle")
        last_sync_msg = get_cfg(conn, "last_sync_msg", "请在下方粘贴 SEP Cookie 或使用书签完成首次同步")
        has_cookie = bool(get_cfg(conn, "sep_cookie", "").strip())
        auto_enabled = get_cfg(conn, "auto_sync_enabled", "0") == "1"

        week_events = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM events WHERE event_date >= ? AND event_date <= ? ORDER BY event_date ASC, start_time ASC",
                (vs, ve),
            ).fetchall()
        ]
        total_events = conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
        next_ev = conn.execute(
            "SELECT * FROM events WHERE (event_date > ?) OR (event_date = ? AND end_time >= ?) "
            "ORDER BY event_date ASC, start_time ASC LIMIT 1",
            (today.strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d"), now_cn().strftime("%H:%M")),
        ).fetchone()
        changes = [dict(r) for r in conn.execute("SELECT * FROM changelog ORDER BY id DESC LIMIT 20").fetchall()]
        all_exams = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM exams ORDER BY is_tba ASC, exam_date ASC, start_time ASC, course_name ASC"
            ).fetchall()
        ]

    pub_base = resolve_public_base(request)
    ics_url = f"{pub_base}/cal/{cal_token}.ics"
    ics_webcal = re.sub(r"^https?://", "webcal://", ics_url)
    bookmarklet = _build_bookmarklet(f"{pub_base}/api/push", push_token)

    wk_nums = [e["week"] for e in week_events if e.get("week")]
    wk_label = f"第 {wk_nums[0]} 周" if wk_nums else f"{vs} ~ {ve}"

    by_day: dict[str, list[dict[str, Any]]] = {}
    for ev in week_events:
        by_day.setdefault(ev["event_date"], []).append(ev)
    for ex in all_exams:
        if not ex["is_tba"] and vs <= ex["exam_date"] <= ve:
            by_day.setdefault(ex["exam_date"], []).append(
                {
                    "uid": f"exam-{ex['course_id']}",
                    "source": "exam",
                    "event_date": ex["exam_date"],
                    "start_time": ex["start_time"],
                    "end_time": ex["end_time"],
                    "course_name": ex["course_name"],
                    "location": ex["location"],
                    "note": ex.get("exam_type") or "期末考试",
                }
            )
    for k in by_day:
        by_day[k].sort(key=lambda x: (x["start_time"], 0 if x["source"] == "exam" else 1))

    days_html = []
    for i in range(7):
        d = view_monday + timedelta(days=i)
        ds = d.strftime("%Y-%m-%d")
        evs = by_day.get(ds, [])
        is_today = d == today
        day_cls = "day-block today" if is_today else "day-block"
        badge = '<span class="tag info">今天</span>' if is_today else f'<span class="note">{len(evs)} 节</span>'
        if not evs:
            ev_body = '<div class="note" style="opacity:.7">今日无排课</div>'
        else:
            ev_items = []
            for ev in evs:
                if ev["source"] == "exam":
                    src_tag = '<span class="tag bad">📝 考试</span>'
                elif ev["source"] == "manual":
                    src_tag = '<span class="tag dim">手动</span>'
                else:
                    src_tag = ""
                ev_style = ' style="border-left:3px solid #ef4444;background:var(--bad-bg)"' if ev["source"] == "exam" else ""
                del_btn = (
                    f'<form method="post" action="{p("/manual/del")}" style="margin:0">'
                    f'<input type="hidden" name="uid" value="{esc(ev["uid"])}">'
                    f'<input type="hidden" name="week_offset" value="{week_offset}">'
                    f'<button type="submit" class="ghost sm" style="padding:3px 7px;font-size:11px">删除</button></form>'
                    if ev["source"] == "manual"
                    else ""
                )
                meta_bits = [ev.get("location") or "教室待定"]
                if ev.get("note"):
                    meta_bits.append(ev["note"])
                ev_items.append(
                    f'<div class="ev-item"{ev_style}>'
                    f'<div class="ev-time mono">{esc(ev["start_time"])}–{esc(ev["end_time"])}</div>'
                    f'<div class="ev-main"><div class="ev-title">{esc(ev["course_name"])} {src_tag}</div>'
                    f'<div class="ev-meta">{" · ".join(esc(b) for b in meta_bits)}</div></div>{del_btn}</div>'
                )
            ev_body = "".join(ev_items)
        days_html.append(
            f'<div class="{day_cls}"><div class="day-head"><span>{WEEKDAY_CN[i]} · <span class="mono">{ds}</span></span>{badge}</div>{ev_body}</div>'
        )

    next_banner = ""
    if next_ev:
        nd = dict(next_ev)
        next_banner = (
            f'<div class="card" style="border-left:4px solid var(--accent)">'
            f'<h2>下一节课</h2><div style="font-size:17px;font-weight:800">{esc(nd["course_name"])}</div>'
            f'<div class="note mono" style="margin-top:4px">{esc(nd["event_date"])} {esc(nd["start_time"])}–{esc(nd["end_time"])} · {esc(nd["location"])}</div></div>'
        )

    sched_exams = [e for e in all_exams if not e["is_tba"]]
    tba_exams = [e for e in all_exams if e["is_tba"]]
    exam_items = []
    for ex in sched_exams:
        try:
            ed = date.fromisoformat(ex["exam_date"])
            delta_d = (ed - today).days
            wd_cn = WEEKDAY_CN[ed.weekday()]
        except ValueError:
            delta_d, wd_cn = 999, ""
        if delta_d < 0:
            cd_tag, opacity = '<span class="tag dim">已考完</span>', "opacity:.62;"
        elif delta_d == 0:
            cd_tag, opacity = '<span class="tag bad">今天考试</span>', ""
        elif delta_d <= 7:
            cd_tag, opacity = f'<span class="tag bad">{delta_d} 天后</span>', ""
        elif delta_d <= 21:
            cd_tag, opacity = f'<span class="tag warn">{delta_d} 天后</span>', ""
        else:
            cd_tag, opacity = f'<span class="tag info">{delta_d} 天后</span>', ""
        exam_items.append(
            f'<div class="ev-item" style="{opacity}">'
            f'<div class="ev-time mono" style="min-width:118px">{esc(ex["exam_date"])} {wd_cn}<br>'
            f'<span style="font-size:12px;color:var(--dim)">{esc(ex["start_time"])}–{esc(ex["end_time"])}</span></div>'
            f'<div class="ev-main"><div class="ev-title">{esc(ex["course_name"])}</div>'
            f'<div class="ev-meta">考场：{esc(ex["location"] or "待定")}</div></div><div>{cd_tag}</div></div>'
        )
    tba_html = ""
    if tba_exams:
        tba_rows = "".join(
            f'<div style="padding:6px 0;border-bottom:1px solid var(--line);display:flex;justify-content:space-between;font-size:13px">'
            f'<span>{esc(e["course_name"])}</span><span class="tag dim">待公布</span></div>'
            for e in tba_exams
        )
        tba_html = f'<details style="margin-top:10px"><summary>暂未公布考试时间的课程（{len(tba_exams)} 门）</summary><div style="margin-top:6px">{tba_rows}</div></details>'

    status_tag = {
        "ok": '<span class="tag ok">同步正常</span>',
        "expired": '<span class="tag warn">Cookie 已过期</span>',
        "error": '<span class="tag bad">同步异常</span>',
    }.get(last_sync_status, '<span class="tag dim">待同步</span>')

    diff_rows = [
        f'<div style="padding:8px 0;border-bottom:1px solid var(--line);display:flex;gap:8px;align-items:baseline;flex-wrap:wrap">'
        f'<span class="tag {({"added":"ok","changed":"warn","removed":"bad"}.get(ch["change_type"],"dim"))}">'
        f'{({"added":"新增","changed":"变动","removed":"取消"}.get(ch["change_type"],ch["change_type"]))}</span>'
        f'<span class="mono" style="font-size:12px">{esc(ch["event_date"])}</span>'
        f'<strong style="font-size:13.5px">{esc(ch["course_name"])}</strong>'
        f'<span class="note">{esc(ch["summary"])}</span>'
        f'<span class="note mono" style="margin-left:auto;font-size:11px">{esc(ch["created_at"])}</span></div>'
        for ch in changes
    ]
    diff_html = "".join(diff_rows) if diff_rows else '<div class="note">暂无调课或考试变动记录。</div>'

    flash = (f'<div class="alert ok">{esc(msg)}</div>' if msg else "") + (
        f'<div class="alert bad">{esc(err)}</div>' if err else ""
    )

    body = f"""<!doctype html><html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>国科大动态课表 · ICS 订阅</title><style>{CSS}</style>
<script>
(function(){{
  const r = document.documentElement;
  const s = localStorage.getItem('sched_theme');
  if (s === 'light' || s === 'dark') r.setAttribute('data-theme', s);
  window.toggleTheme = function(){{
    const dark = getComputedStyle(r).getPropertyValue('--bg1').trim().startsWith('#0');
    const nxt = dark ? 'light' : 'dark';
    r.setAttribute('data-theme', nxt); localStorage.setItem('sched_theme', nxt);
  }};
  window.copyText = async function(id, btn){{
    const el = document.getElementById(id);
    await navigator.clipboard.writeText(el.value !== undefined ? el.value : el.textContent);
    const old = btn.textContent; btn.textContent = '已复制 ✓';
    setTimeout(() => btn.textContent = old, 1600);
  }};
}})();
</script>
</head><body>
<div class="topbar">
  <div>
    <h1>国科大动态课表</h1>
    <div class="sub">{esc(term)} · 已入库 {total_events} 节课 · 上次同步 {esc(last_sync_at)}</div>
  </div>
  <div class="row">
    <button type="button" class="ghost sm" onclick="toggleTheme()">◐ 主题</button>
    <form method="post" action="{p('/logout')}" style="margin:0"><button type="submit" class="ghost sm">退出</button></form>
  </div>
</div>

{flash}
{next_banner}

<div class="card">
  <h2><span>📝 期末考试倒计时（已公布 {len(sched_exams)} / {len(all_exams)} 门）</span>
      <span class="note" style="font-weight:500">已自动合并进 .ics（提前 1 天 + 1 小时双提醒）</span></h2>
  {"".join(exam_items) if exam_items else '<div class="note">暂无已公布的考试时间（完成一次 Cookie 同步即可拉取）</div>'}
  {tba_html}
</div>

<div class="card">
  <h2><span>手机 / 电脑日历 .ics 动态订阅</span>{status_tag}</h2>
  <div class="url-box">
    <code id="ics-url" class="mono">{esc(ics_url)}</code>
    <button type="button" class="sm" onclick="copyText('ics-url', this)">复制链接</button>
  </div>
  <div class="row" style="margin-top:10px">
    <a href="{esc(ics_webcal)}" class="btn sm">📅 iPhone / Mac 一键订阅</a>
    <a href="{p('/cal/' + cal_token + '.ics?dl=1')}" class="btn ghost sm">⬇ 下载 .ics 文件</a>
  </div>
</div>

<div class="card">
  <h2>
    <span>周课表 · {esc(wk_label)}（{vs} ~ {ve}）</span>
    <span class="row">
      <a class="btn ghost sm" href="{p('/')}?week_offset={week_offset - 1}">← 上周</a>
      <a class="btn ghost sm" href="{p('/')}?week_offset=0">本周</a>
      <a class="btn ghost sm" href="{p('/')}?week_offset={week_offset + 1}">下周 →</a>
    </span>
  </h2>
  {"".join(days_html)}
</div>

<div class="card">
  <h2>实时同步 SEP 课表与考试</h2>
  <div class="note" style="margin-bottom:10px">最近状态：{esc(last_sync_src)} · {esc(last_sync_msg)}</div>
  <details open>
    <summary>方式 1（推荐 · 服务端自动轮询）：保存 SEP Cookie 每 {AUTO_POLL_INTERVAL_SEC // 3600} 小时自动同步课表 + 考试</summary>
    <form method="post" action="{p('/sync/cookie')}" style="margin-top:10px">
      <div class="field" style="margin-bottom:8px">
        <label>粘贴请求头中的 Cookie，或右键 <code>schedule?...</code> 选择 Copy as cURL (bash / cmd) 整段粘贴</label>
        <textarea name="cookie" rows="3" placeholder="JSESSIONID=...; sepuser=... 或整段 Copy as cURL" style="font-family:ui-monospace,monospace;font-size:12px"></textarea>
      </div>
      <div class="row" style="margin-bottom:10px">
        <label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer">
          <input type="checkbox" name="auto_sync" value="1" style="width:auto"{' checked' if (auto_enabled or not has_cookie) else ''}>
          开启后台自动同步（不保存密码，Cookie 过期自动提示）
        </label>
      </div>
      <button type="submit" class="sm">保存并立即同步一次</button>
    </form>
    {f'<form method="post" action="{p("/sync/now")}" style="margin-top:8px"><button type="submit" class="ghost sm">使用已存 Cookie 立即同步</button></form>' if has_cookie else ''}
  </details>
  <details style="margin-top:10px">
    <summary>方式 2：浏览器书签一键推送（仅同步课表）</summary>
    <div class="row" style="margin-top:8px">
      <a class="bmark" href="{esc(bookmarklet)}" onclick="alert('请拖拽到浏览器书签栏并在 SEP 页面点击');return false;">⚡ 同步国科大课表</a>
      <button type="button" class="ghost sm" onclick="copyText('bm-raw', this)">复制书签代码</button>
    </div>
    <textarea id="bm-raw" style="display:none">{esc(bookmarklet)}</textarea>
  </details>
</div>

<div class="card">
  <h2>调课 / 考试变动历史</h2>
  {diff_html}
</div>

<div class="card">
  <details>
    <summary>+ 手动添加临时日程 / 补课 / 考试</summary>
    <form method="post" action="{p('/manual/add')}" style="margin-top:10px">
      <div class="grid2" style="margin-bottom:10px">
        <div class="field"><label>名称</label><input name="course_name" required></div>
        <div class="field"><label>日期</label><input name="event_date" type="date" value="{today.strftime('%Y-%m-%d')}" required></div>
        <div class="field"><label>开始</label><input name="start_time" type="time" value="14:00" required></div>
        <div class="field"><label>结束</label><input name="end_time" type="time" value="16:00" required></div>
        <div class="field"><label>地点</label><input name="location"></div>
        <div class="field"><label>备注</label><input name="note"></div>
      </div>
      <input type="hidden" name="week_offset" value="{week_offset}">
      <button type="submit" class="sm">添加到课表与 .ics</button>
    </form>
  </details>
</div>
</body></html>"""
    return HTMLResponse(body)


@app.post("/sync/cookie")
def save_cookie_and_sync(request: Request, cookie: str = Form(default=""), auto_sync: str = Form(default="0")) -> Response:
    if not _check_session(request):
        return RedirectResponse(p("/login"), status_code=303)
    ck = clean_cookie_input(cookie)
    if cookie.strip() and ("=" not in ck or ck.lower().startswith("http")):
        return _redirect(p("/"), err="未识别到有效的 Cookie，请确认复制了 Request Headers 的 Cookie 或完整的 Copy as cURL")
    with db() as conn:
        if ck:
            set_cfg(conn, "sep_cookie", ck)
            set_cfg(conn, "auto_sync_enabled", "1" if auto_sync == "1" else "0")
        else:
            set_cfg(conn, "sep_cookie", "")
            set_cfg(conn, "auto_sync_enabled", "0")
            return _redirect(p("/"), msg="已清除 Cookie 并关闭自动轮询")
    res = poll_sep_with_cookie(days_ahead=42, source_label="Cookie 手动同步")
    if res.get("ok"):
        st = res["stats"]
        return _redirect(p("/"), msg=f"同步成功！共 {st['total']} 节课（+{st['added']} ~{st['changed']} -{st['removed']}）{res.get('exam_note','')}")
    return _redirect(p("/"), err=res.get("msg", "同步失败"))


@app.post("/sync/now")
def sync_now(request: Request) -> Response:
    if not _check_session(request):
        return RedirectResponse(p("/login"), status_code=303)
    res = poll_sep_with_cookie(days_ahead=42, source_label="Cookie 手动同步")
    if res.get("ok"):
        st = res["stats"]
        return _redirect(p("/"), msg=f"同步成功！共 {st['total']} 节课（+{st['added']} ~{st['changed']} -{st['removed']}）{res.get('exam_note','')}")
    return _redirect(p("/"), err=res.get("msg", "同步失败"))


@app.post("/manual/add")
def manual_add(
    request: Request,
    course_name: str = Form(...),
    event_date: str = Form(...),
    start_time: str = Form(...),
    end_time: str = Form(...),
    location: str = Form(default=""),
    note: str = Form(default=""),
    week_offset: int = Form(default=0),
) -> Response:
    if not _check_session(request):
        return RedirectResponse(p("/login"), status_code=303)
    cname = course_name.strip()
    if not cname or not re.match(r"^\d{4}-\d{2}-\d{2}$", event_date):
        return _redirect(f"{p('/')}?week_offset={week_offset}", err="请填写正确的名称与日期")
    uid = f"ucas-manual-{secrets.token_hex(8)}@ucas-schedule-ics.local"
    ts = now_str()
    with db() as conn:
        conn.execute(
            """
            INSERT INTO events(uid, source, event_date, week, start_time, end_time,
                course_name, campus, room, location, instructor, course_code, note, seq, updated_at)
            VALUES(?, 'manual', ?, NULL, ?, ?, ?, '', ?, ?, '', '', ?, 1, ?)
            """,
            (uid, event_date, start_time.zfill(5), end_time.zfill(5), cname, location.strip(), location.strip(), note.strip(), ts),
        )
    return _redirect(f"{p('/')}?week_offset={week_offset}", msg=f"已添加：{cname}")


@app.post("/manual/del")
def manual_del(request: Request, uid: str = Form(...), week_offset: int = Form(default=0)) -> Response:
    if not _check_session(request):
        return RedirectResponse(p("/login"), status_code=303)
    with db() as conn:
        conn.execute("DELETE FROM events WHERE uid=? AND source='manual'", (uid,))
    return _redirect(f"{p('/')}?week_offset={week_offset}", msg="已删除")


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"ok": "1"}
