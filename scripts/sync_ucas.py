#!/usr/bin/env python3
"""CLI & GitHub Actions sync script: fetch UCAS SEP classes + exams and output an .ics file.

Usage:
    python scripts/sync_ucas.py --out dist/ucas.ics
    SEP_COOKIE="JSESSIONID=...; sepuser=..." python scripts/sync_ucas.py --days 42 --out dist/ucas.ics
"""

from __future__ import annotations

import argparse
import os
import sys

# Ensure repo root is on sys.path when invoked as `python scripts/sync_ucas.py`
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.ics_builder import build_ics
from core.sep_client import (
    SepAuthError,
    fetch_jwxk_exams,
    fetch_sep_schedule,
    normalize_sessions,
    now_cn,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Export UCAS SEP classes & exams to RFC 5545 .ics")
    parser.add_argument("--cookie", default=os.environ.get("SEP_COOKIE", ""), help="SEP Cookie or Copy as cURL")
    parser.add_argument("--days", type=int, default=42, help="Number of days ahead to fetch (default: 42)")
    parser.add_argument("--alarm", type=int, default=20, help="Class reminder minutes before start (0 disables)")
    parser.add_argument("--no-exams", action="store_true", help="Skip fetching jwxk exam schedules")
    parser.add_argument("--out", default="ucas-schedule.ics", help="Output .ics file path")
    args = parser.parse_args()

    if not args.cookie.strip():
        print("Error: missing SEP Cookie. Pass --cookie or set SEP_COOKIE environment variable.", file=sys.stderr)
        return 2

    try:
        print(f"[1/2] Fetching UCAS SEP schedule for next {args.days} days...")
        sched = fetch_sep_schedule(args.cookie, days_ahead=args.days)
    except SepAuthError as exc:
        print(f"Auth error: {exc}", file=sys.stderr)
        return 1

    ts = now_cn().strftime("%Y-%m-%d %H:%M:%S")
    events = normalize_sessions(sched["sessions"])
    for ev in events:
        ev["updated_at"] = ts

    exams = []
    if not args.no_exams:
        print("[2/2] Fetching exam schedules from jwxk.ucas.ac.cn via SEP SSO...")
        try:
            exams = fetch_jwxk_exams(args.cookie)
            for ex in exams:
                ex["updated_at"] = ts
            published = sum(1 for e in exams if not e["is_tba"])
            print(f"      Found {published} published exams out of {len(exams)} courses.")
        except Exception as exc:  # noqa: BLE001
            print(f"Warning: exam sync skipped ({exc})", file=sys.stderr)

    ics_text = build_ics(events, term=sched["term"], alarm_minutes=args.alarm, exams=exams)

    out_dir = os.path.dirname(os.path.abspath(args.out))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(args.out, "w", encoding="utf-8", newline="") as fh:
        fh.write(ics_text)

    pub_exams = sum(1 for e in exams if not e["is_tba"])
    print(
        f"Done! Wrote {len(events)} classes + {pub_exams} exams "
        f"({sched['range_start']} ~ {sched['range_end']}) to {args.out}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
