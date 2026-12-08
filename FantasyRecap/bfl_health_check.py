#!/usr/bin/env python3
"""
BFL Suite End-to-End Synthetic Canary & Pre-Flight Health Checker
=================================================================
Verifies EVERY critical dependency across the BFL automation stack in ~4 seconds:
  1. `ffmpeg` binary discoverable (including stripped macOS cron PATH)
  2. ESPN NFL Scoreboard API (`cdn.espn.com` + `site.api.espn.com` fallback)
  3. ESPN Fantasy League API (`ESPN_S2` / `ESPN_SWID` auth + 16 BFL teams)
  4. Gemini Paid Tier API (`GEMINI_API_KEY` + non-depleted prepay credits)
  5. BFL 18-Year SQLite Warehouse (`live_state/bfl_history.db`)
  6. Discord `/ask` Historian Bot (`com.bfl.historian_bot` LaunchAgent alive + code freshness)
  7. macOS Auto-Scheduler Cron (`BFL_AUTO_SCHEDULER_CRON`)
  8. GCS Private Podcast RSS Feed (`feed.xml` valid + >=2 episodes + `cover.jpg` reachable)

Usage:
  python3 bfl_health_check.py                # Print full status table (exit 0 if healthy, 1 if any FAIL)
  python3 bfl_health_check.py --alert        # Also send private ops alert on any FAIL
  python3 bfl_health_check.py --skip-gemini  # Skip live Gemini token ping (for ultra-fast local checks)
"""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Tuple

import requests

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from FantasyRecap.core.manifest import get_espn_credentials, load_project_env

load_project_env()

from FantasyRecap.build_league_hub import _find_gcloud
from FantasyRecap.core.espn_client import fetch_espn_week_data, fetch_nfl_scoreboard
from FantasyRecap.core.ops import notify_ops
from FantasyRecap.gemini_podcast_generator import _find_ffmpeg


CheckResult = Tuple[str, str, str]  # (name, status: PASS|WARN|FAIL, detail)


def check_ffmpeg() -> CheckResult:
    ff = _find_ffmpeg()
    if ff:
        return ("ffmpeg Binary", "PASS", f"Found at {ff}")
    return ("ffmpeg Binary", "FAIL", "ffmpeg not found in PATH or /opt/homebrew/bin")


def check_espn_nfl_scoreboard() -> CheckResult:
    try:
        data = fetch_nfl_scoreboard(timeout=10.0)
        events = data.get("events") or []
        wk = (data.get("week") or {}).get("number", "?")
        yr = (data.get("season") or {}).get("year", "?")
        if not events:
            return ("ESPN NFL Scoreboard", "WARN", f"HTTP 200 but 0 events returned ({yr} Wk {wk})")
        return ("ESPN NFL Scoreboard", "PASS", f"HTTP 200 • Season {yr} Week {wk} ({len(events)} NFL games)")
    except Exception as exc:
        return ("ESPN NFL Scoreboard", "FAIL", str(exc)[:180])


def check_espn_fantasy_league() -> CheckResult:
    try:
        creds = get_espn_credentials()
        data = fetch_espn_week_data(
            creds["league_id"],
            str(creds["season_year"]),
            1,
            creds["espn_s2"],
            creds["espn_swid"],
            views=("mTeam",),
            timeout=10.0,
        )
        teams = data.get("teams") or []
        if len(teams) != 16:
            return ("ESPN Fantasy Auth", "FAIL", f"Expected 16 BFL teams, got {len(teams)} (check ESPN_S2/SWID!)")
        return ("ESPN Fantasy Auth", "PASS", f"HTTP 200 • League {creds['league_id']} ({len(teams)} teams authenticated)")
    except Exception as exc:
        return ("ESPN Fantasy Auth", "FAIL", f"Auth/API error (expired ESPN_S2?): {str(exc)[:160]}")


def check_gemini_api() -> CheckResult:
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        return ("Gemini Paid API", "FAIL", "GEMINI_API_KEY not set in .env")
    paid = os.getenv("GEMINI_PAID_TIER", "").strip()
    probe_model = "gemini-3.8-flash"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{probe_model}:generateContent?key={key}"
    try:
        resp = requests.post(
            url,
            json={
                "contents": [{"parts": [{"text": "OK"}]}],
                "generationConfig": {"maxOutputTokens": 4, "temperature": 0.0},
            },
            timeout=12,
        )
        if resp.status_code == 200:
            return ("Gemini Paid API", "PASS", f"HTTP 200 ({probe_model}) • Key ...{key[-4:]} (GEMINI_PAID_TIER={paid or '0'})")
        if resp.status_code == 402:
            return ("Gemini Paid API", "FAIL", f"HTTP 402 Prepayment credits depleted on key ...{key[-4:]}! Top up at ai.studio/projects")
        return ("Gemini Paid API", "FAIL", f"HTTP {resp.status_code} ({probe_model}): {resp.text[:140]}")
    except Exception as exc:
        return ("Gemini Paid API", "FAIL", str(exc)[:160])


def check_sqlite_warehouse() -> CheckResult:
    db_path = SCRIPT_DIR / "live_state" / "bfl_history.db"
    if not db_path.exists() or db_path.stat().st_size == 0:
        return ("SQLite History DB", "FAIL", f"Missing or empty: {db_path}")
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cur = conn.cursor()
        games_cnt = cur.execute("SELECT COUNT(*)/2, MIN(season), MAX(season) FROM games").fetchone()
        conn.close()
        if not games_cnt or games_cnt[0] < 1000:
            return ("SQLite History DB", "FAIL", f"Unexpectedly low matchup count: {games_cnt}")
        return ("SQLite History DB", "PASS", f"{int(games_cnt[0]):,} matchups ({games_cnt[1]}–{games_cnt[2]})")
    except Exception as exc:
        return ("SQLite History DB", "FAIL", str(exc)[:160])


def check_historian_bot() -> CheckResult:
    try:
        res = subprocess.run(["pgrep", "-f", "bfl_historian_bot.py"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        pids = [p.strip() for p in (res.stdout or "").splitlines() if p.strip()]
        if not pids:
            return ("Discord /ask Bot", "FAIL", "bfl_historian_bot.py is NOT running! Run: python3 bfl_historian_bot.py --install-launchd")
        pid = pids[0]
        # Check if script on disk is newer than running process start time
        bot_file = SCRIPT_DIR / "bfl_historian_bot.py"
        lstart = subprocess.run(["ps", "-p", pid, "-o", "lstart="], stdout=subprocess.PIPE, text=True).stdout.strip()
        stale_note = ""
        if lstart and bot_file.exists():
            try:
                proc_dt = datetime.strptime(lstart, "%a %b %d %H:%M:%S %Y")
                if bot_file.stat().st_mtime > proc_dt.timestamp() + 5:
                    return (
                        "Discord /ask Bot",
                        "WARN",
                        f"PID {pid} running STALE code (started {lstart}, file edited later) — run `--install-launchd` to reload",
                    )
            except Exception:
                pass
        return ("Discord /ask Bot", "PASS", f"Running (PID {pid}, started {lstart or 'unknown'}){stale_note}")
    except Exception as exc:
        return ("Discord /ask Bot", "WARN", str(exc)[:140])


def check_cron_installed() -> CheckResult:
    try:
        res = subprocess.run(["crontab", "-l"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if "BFL_AUTO_SCHEDULER_CRON" in (res.stdout or ""):
            return ("macOS Auto-Cron", "PASS", "BFL_AUTO_SCHEDULER_CRON installed (every 5m)")
        return ("macOS Auto-Cron", "FAIL", "BFL_AUTO_SCHEDULER_CRON missing from crontab!")
    except Exception as exc:
        return ("macOS Auto-Cron", "WARN", str(exc)[:140])


def check_gcs_podcast_rss() -> CheckResult:
    bucket = os.getenv("GCS_PODCAST_BUCKET", "").strip()
    if not bucket:
        return ("GCS Podcast RSS", "WARN", "GCS_PODCAST_BUCKET not set in .env")
    base = f"https://storage.googleapis.com/{bucket}"
    try:
        cb = int(time.time())
        r_xml = requests.get(f"{base}/feed.xml?cb={cb}", timeout=10)
        if r_xml.status_code != 200:
            return ("GCS Podcast RSS", "FAIL", f"feed.xml returned HTTP {r_xml.status_code}")
        root = ET.fromstring(r_xml.text)
        items = root.findall("./channel/item")
        titles = [it.findtext("title", "") for it in items]
        if len(items) < 2 or any("Test Episode" in t for t in titles):
            return ("GCS Podcast RSS", "FAIL", f"feed.xml corrupted/test data! ({len(items)} items: {titles[:2]})")
        r_img = requests.head(f"{base}/cover.jpg?cb={cb}", timeout=8)
        art_ok = r_img.status_code == 200
        if not art_ok:
            return ("GCS Podcast RSS", "WARN", f"{len(items)} live episodes, but cover.jpg HTTP {r_img.status_code}")
        return ("GCS Podcast RSS", "PASS", f"{len(items)} live episodes (latest: {titles[0][:42]}) + cover.jpg OK")
    except Exception as exc:
        return ("GCS Podcast RSS", "FAIL", str(exc)[:160])


def check_gcs_hub_deploy() -> CheckResult:
    gc = _find_gcloud()
    if not gc:
        return ("GCS Hub Deploy", "FAIL", "gcloud binary not found (Hub uploads will fail under cron PATH!)")
    try:
        cb = int(time.time())
        r = requests.get(f"https://storage.googleapis.com/bfl-hub-7x9k2/hub_data.json?cb={cb}", timeout=10)
        if r.status_code != 200:
            return ("GCS Hub Deploy", "FAIL", f"hub_data.json returned HTTP {r.status_code}")
        d = r.json()
        cwk = d.get("completed_week", "?")
        gen = str(d.get("generated_at", ""))[:19]
        # Also verify last local hub refresh didn't fail silently
        st_file = SCRIPT_DIR / "live_state" / "gameday_refresh_state.json"
        if st_file.exists():
            st = json.loads(st_file.read_text(encoding="utf-8"))
            bad = [s for s, info in (st.get("results") or {}).items() if not info.get("ok")]
            if bad:
                return ("GCS Hub Deploy", "WARN", f"gcloud OK ({gc}), but last refresh failed for {bad} (live hub_data Wk {cwk}, {gen})")
        return ("GCS Hub Deploy", "PASS", f"gcloud OK • Live Hub Wk {cwk} (generated {gen})")
    except Exception as exc:
        return ("GCS Hub Deploy", "FAIL", str(exc)[:160])


def run_all_checks(*, skip_gemini: bool = False) -> List[CheckResult]:
    checks = [
        check_ffmpeg(),
        check_espn_nfl_scoreboard(),
        check_espn_fantasy_league(),
        check_sqlite_warehouse(),
        check_historian_bot(),
        check_cron_installed(),
        check_gcs_podcast_rss(),
        check_gcs_hub_deploy(),
    ]
    if not skip_gemini:
        checks.insert(3, check_gemini_api())
    return checks


def main():
    parser = argparse.ArgumentParser(description="BFL Suite End-to-End Synthetic Canary & Health Checker")
    parser.add_argument("--alert", action="store_true", help="Send private ops alert on any FAIL check")
    parser.add_argument("--skip-gemini", action="store_true", help="Skip live Gemini API ping")
    args = parser.parse_args()

    results = run_all_checks(skip_gemini=args.skip_gemini)
    fails = [r for r in results if r[1] == "FAIL"]
    warns = [r for r in results if r[1] == "WARN"]

    print("=" * 80)
    print(f"🩺 BFL SUITE PRE-FLIGHT HEALTH CHECK — {datetime.now().strftime('%a %b %d, %Y %I:%M:%S %p')}")
    print("=" * 80)
    icons = {"PASS": "✅", "WARN": "⚠️ ", "FAIL": "❌"}
    for name, status, detail in results:
        print(f"  {icons[status]} {name:<22} [{status:<4}]  {detail}")
    print("=" * 80)
    print(f"Summary: {len(results) - len(fails) - len(warns)} PASS | {len(warns)} WARN | {len(fails)} FAIL")

    if fails and args.alert:
        lines = [f"• **{n}:** {d}" for n, _, d in fails]
        notify_ops(
            f"🚨 BFL Pre-Flight Health Check FAILED ({len(fails)} issue{'s' if len(fails) != 1 else ''})",
            "\n".join(lines),
            level="error",
        )

    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
