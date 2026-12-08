#!/usr/bin/env python3
"""
BFL NotebookLM Payload Generator
================================
Fetches ESPN data, historical data, standings, transactions, and real-time player news
to generate a comprehensive, highly analytical Markdown file for Google NotebookLM.
"""

import os
import sys
import json
import argparse
import datetime
import requests
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from FantasyRecap.league_recap_generator import fetch_espn_week_data, parse_league_members_and_teams, analyze_week, ESPN_LEAGUE_ID, ESPN_S2, ESPN_SWID
from FantasyRecap.league_history_intelligence import get_owner_storyline_context, BFL_CHAMPIONSHIPS, standardize_name, compile_all_time_h2h
from FantasyRecap.press_conference_manager import (
    get_verified_manager_quotes,
    harvest_detailed_discord_chatter,
    attribute_discord_chatter_to_matchups,
    extract_trade_desk_discord_chatter,
)
from FantasyRecap.playoff_odds_simulator import (
    simulate_league_playoff_odds_from_espn,
    resolve_division_tiebreakers,
    resolve_wildcard_tiebreakers,
)
from FantasyRecap.config import CURRENT_YEAR

NFL_TEAMS = {
    22: 'ARI', 1: 'ATL', 33: 'BAL', 2: 'BUF', 29: 'CAR', 3: 'CHI', 4: 'CIN', 5: 'CLE',
    6: 'DAL', 7: 'DEN', 8: 'DET', 9: 'GB', 34: 'HOU', 11: 'IND', 30: 'JAX', 12: 'KC',
    13: 'LV', 24: 'LAC', 14: 'LAR', 15: 'MIA', 16: 'MIN', 17: 'NE', 18: 'NO', 19: 'NYG',
    20: 'NYJ', 21: 'PHI', 23: 'PIT', 25: 'SF', 26: 'SEA', 27: 'TB', 10: 'TEN', 28: 'WSH'
}

rotowire_cache = {}

def _parse_recent_gamelog_trend(gl: dict) -> str:
    """Extracts a concise 3-game NFL usage & stat trend from ESPN's overview gameLog."""
    if not isinstance(gl, dict):
        return ""
    ev_meta = gl.get('events', {})
    stat_groups = gl.get('statistics', [])
    if not ev_meta or not stat_groups:
        return ""

    # Collect per-event stats in chronological order of the most recent 3 games
    ordered_eids = []
    by_eid = {}

    for sg in stat_groups:
        gname = (sg.get('displayName') or '').lower()
        labels = [str(l).upper() for l in sg.get('labels', [])]
        for row in sg.get('events', [])[:3]:
            eid = str(row.get('eventId', ''))
            if not eid:
                continue
            if eid not in by_eid:
                if len(ordered_eids) < 3:
                    ordered_eids.append(eid)
                em = ev_meta.get(eid, {})
                opp_abbr = (em.get('opponent') or {}).get('abbreviation', '')
                at_vs = em.get('atVs', 'vs')
                by_eid[eid] = {
                    'week': em.get('week', '?'),
                    'opp': f"{at_vs} {opp_abbr}".strip(),
                    'pass_yds': 0, 'pass_td': 0, 'ints': 0,
                    'rush_car': 0, 'rush_yds': 0, 'rush_td': 0,
                    'rec': 0, 'tgts': 0, 'rec_yds': 0, 'rec_td': 0,
                }
            vals = row.get('stats', [])
            smap = {labels[i]: vals[i] for i in range(min(len(labels), len(vals)))}

            def _to_int(v):
                try:
                    return int(float(str(v).replace(',', '')))
                except Exception:
                    return 0

            if 'passing' in gname:
                by_eid[eid]['pass_yds'] = _to_int(smap.get('YDS', 0))
                by_eid[eid]['pass_td'] = _to_int(smap.get('TD', 0))
                by_eid[eid]['ints'] = _to_int(smap.get('INT', 0))
            elif 'rushing' in gname:
                by_eid[eid]['rush_car'] = _to_int(smap.get('CAR', 0))
                by_eid[eid]['rush_yds'] = _to_int(smap.get('YDS', 0))
                by_eid[eid]['rush_td'] = _to_int(smap.get('TD', 0))
            elif 'receiving' in gname:
                by_eid[eid]['rec'] = _to_int(smap.get('REC', 0))
                by_eid[eid]['tgts'] = _to_int(smap.get('TGTS', 0))
                by_eid[eid]['rec_yds'] = _to_int(smap.get('YDS', 0))
                by_eid[eid]['rec_td'] = _to_int(smap.get('TD', 0))

    recent_list = [by_eid[eid] for eid in reversed(ordered_eids) if eid in by_eid]
    if len(recent_list) < 2:
        return ""

    tot_pass_yds = sum(x['pass_yds'] for x in recent_list)
    tot_pass_td = sum(x['pass_td'] for x in recent_list)
    tot_ints = sum(x['ints'] for x in recent_list)
    tot_rush_car = sum(x['rush_car'] for x in recent_list)
    tot_rush_yds = sum(x['rush_yds'] for x in recent_list)
    tot_rush_td = sum(x['rush_td'] for x in recent_list)
    tot_rec = sum(x['rec'] for x in recent_list)
    tot_tgts = sum(x['tgts'] for x in recent_list)
    tot_rec_yds = sum(x['rec_yds'] for x in recent_list)
    tot_rec_td = sum(x['rec_td'] for x in recent_list)
    n_gms = len(recent_list)

    if tot_pass_yds >= 150:
        gm_strs = [
            f"Wk {g['week']} ({g['opp']}): {g['pass_yds']} pass yds, {g['pass_td']} TD"
            + (f", {g['ints']} INT" if g['ints'] else "")
            + (f", +{g['rush_td']} rush TD" if g['rush_td'] else "")
            for g in recent_list
        ]
        rush_note = f" (+ {tot_rush_yds} rush yds & {tot_rush_td} rush TDs)" if tot_rush_td or tot_rush_yds >= 40 else ""
        return f"Last {n_gms} Games ({' ➡️ '.join(gm_strs)}) — **{tot_pass_yds} pass yds, {tot_pass_td} pass TDs vs. {tot_ints} INTs{rush_note} over his last {n_gms} starts!**"
    elif tot_rush_car >= 18 and tot_rush_yds >= tot_rec_yds:
        gm_strs = [
            f"Wk {g['week']} ({g['opp']}): {g['rush_car']} car, {g['rush_yds']} yds, {g['rush_td'] + g['rec_td']} TD"
            + (f" ({g['rec']} rec)" if g['rec'] else "")
            for g in recent_list
        ]
        rec_note = f", plus {tot_rec} catches for {tot_rec_yds} rec yds" if tot_rec >= 3 else ""
        return f"Last {n_gms} Games ({' ➡️ '.join(gm_strs)}) — **{tot_rush_car} carries for {tot_rush_yds} rush yds{rec_note} & {tot_rush_td + tot_rec_td} total TDs over his last {n_gms} games!**"
    elif tot_rec >= 4 or tot_tgts >= 6:
        gm_strs = [
            f"Wk {g['week']} ({g['opp']}): {g['rec']}-{g['rec_yds']}-{g['rec_td']}"
            + (f" ({g['tgts']} tgts)" if g['tgts'] else "")
            for g in recent_list
        ]
        tgt_note = f" on {tot_tgts} targets" if tot_tgts else ""
        return f"Last {n_gms} Games ({' ➡️ '.join(gm_strs)}) — **{tot_rec} catches{tgt_note} for {tot_rec_yds} rec yds & {tot_rec_td} TDs over his last {n_gms} games!**"
    return ""


def _parse_rotowire_age_days(pub_str: str):
    """
    Parses ESPN's rotowire 'published' timestamp (e.g. 'Mon Nov 09 14:17:43 PST 2026')
    and returns the age in days relative to current time (or None if unparseable).
    """
    if not pub_str or not isinstance(pub_str, str):
        return None
    try:
        parts = pub_str.strip().split()
        if len(parts) == 6:
            # Strip timezone token at index 4 (e.g. PST / PDT / EST / EDT)
            dt_clean = f"{parts[0]} {parts[1]} {parts[2]} {parts[3]} {parts[5]}"
            dt = datetime.datetime.strptime(dt_clean, "%a %b %d %H:%M:%S %Y")
            now = datetime.datetime.now()
            return max(0.0, (now - dt).total_seconds() / 86400.0)
    except Exception:
        pass
    return None


def fetch_rotowire_details(pid: int) -> dict:
    """
    Fetch real-time Rotowire headline, story, global fantasy ownership, and 3-game usage trends.
    Strictly parses the 'published' timestamp so stale news (> 3 days old for injury news,
    or > 4.3 days old for TNF box-score recaps) is never surfaced as current news.
    """
    if pid in rotowire_cache:
        return rotowire_cache[pid]
    res = {
        'headline': '',
        'story': '',
        'date': '',
        'age_days': None,
        'is_fresh_3d': False,
        'sentiment': '',
        'spin': '',
        'trend_3gm': '',
    }
    try:
        url = f"https://site.web.api.espn.com/apis/common/v3/sports/football/nfl/athletes/{pid}/overview"
        r = requests.get(url, timeout=3)
        if r.status_code == 200:
            data = r.json()
            roto = data.get('rotowire', {})
            fantasy_data = data.get('fantasy', {})
            trend_3gm = _parse_recent_gamelog_trend(data.get('gameLog', {}))
            
            sentiment = ""
            if fantasy_data.get('percentOwned'):
                trend = fantasy_data.get('last7Days', '0.0')
                trend_dir = "Up" if float(trend) > 0 else "Down"
                sentiment = f" | Global Sentiment: Rostered in {fantasy_data['percentOwned']}% of leagues ({trend_dir} {abs(float(trend))}% this week)."
            
            raw_headline = roto.get('headline', '') if isinstance(roto, dict) else ''
            raw_story = roto.get('story', '') if isinstance(roto, dict) else ''
            pub_str = (roto.get('published', '') or roto.get('date', '')) if isinstance(roto, dict) else ''
            age_days = _parse_rotowire_age_days(pub_str)
            is_fresh_3d = (age_days is not None and age_days <= 3.0)

            # Only keep headline/story if it is from this week's slate (<= 4.3 days old for TNF stat recaps,
            # and <= 3.0 days old if it is an injury report rather than a game stat recap).
            has_inj_word = any(kw in raw_headline.lower() for kw in INJURY_KEYWORDS)
            is_stat_recap = any(w in raw_headline.lower() for w in ["caught", "completed", "rushed", "carried", "made all", "went ", "converted", "brought in", "secured", "finished", "tallied"])
            keep_blurb = False
            if age_days is not None:
                if age_days <= 3.0:
                    keep_blurb = True
                elif age_days <= 4.3 and is_stat_recap and not has_inj_word:
                    # Allow Thursday Night Football box-score stat recaps (4.0 days old on Monday night)
                    keep_blurb = True

            headline = raw_headline if keep_blurb else ''
            story = raw_story if keep_blurb else ''
            
            spin_str = ""
            if headline and story:
                spin_str = f"{headline} Spin: {story}{sentiment}"
            
            res = {
                'headline': headline,
                'story': story,
                'date': pub_str,
                'age_days': age_days,
                'is_fresh_3d': is_fresh_3d,
                'sentiment': sentiment,
                'spin': spin_str,
                'trend_3gm': trend_3gm,
            }
    except Exception:
        pass
    rotowire_cache[pid] = res
    return res

INJURY_KEYWORDS = [
    'injury', 'injured', 'concussion', 'hamstring', 'groin', 'ankle', 'knee',
    'exited', 'carted', 'ruled out', 'did not return',
    'downgraded to out', 'sprain', 'strain', 'dislocated', 'shoulder',
    'forced out', 'knocked out', 'broken', 'fracture', 'fractured', 'torn', 'tear',
    'pectoral', 'achilles', 'clavicle', 'ribs', 'quadriceps', 'calf', ' wrist',
    'finger', 'neck', 'elbow', 'hip', 'back', 'toe', 'tendon', 'surgery'
]

IN_GAME_EXIT_SIGNALS = [
    'early exit', 'exited', 'exiting', 'before exiting', 'carted', 'did not return', 'forced out',
    'knocked out', 'downgraded to out', 'left the game', 'ruled out for the remainder',
    'left sunday', 'left thursday', 'left monday',
    'sustained a', 'suffered a', 'evaluated for a', 'taken to the locker room',
    'headed to the locker room', 'went to the locker room', 'briefly exited',
    'undergo surgery', 'undergo imaging', 'out indefinitely', 'ir is a possibility',
    'headed to injured reserve', 'out for the season', 'fractured'
]

def detect_in_game_injury(player: dict, player_context: dict = None) -> dict:
    """
    Evaluates whether THIS specific player genuinely suffered an in-game injury during the week
    that curtailed their fantasy production (< 8.0 pts).
    Strictly avoids false positives where a Rotowire story mentions a teammate's injury or a normal 'in Sunday's win' phrase.
    """
    pts = player.get('pts', 0.0)
    proj = player.get('proj', 0.0)
    pid = player.get('id', 0)

    # If they scored 8+ points, an early exit didn't sink their fantasy day (handled in Moving Forward analysis instead)
    if pts >= 8.0:
        return None

    # Check ESPN official injury status if available
    espn_status = 'ACTIVE'
    if player_context and pid in player_context:
        espn_status = player_context[pid].get('injury', 'ACTIVE')

    details = fetch_rotowire_details(pid)
    if not details.get('is_fresh_3d'):
        return None
    headline_lower = details['headline'].lower()
    story_lower = details['story'].lower()
    full_text = headline_lower + ' ' + story_lower

    # Exclude pre-game activation headlines (e.g. "activated from injured reserve", "removed his questionable designation")
    activation_signals = [
        "activated from injured reserve", "removed his questionable designation",
        "cleared to play", "expected to play", "active for sunday", "active for monday", "active for thursday",
        "shook off", "doesn't have a designation"
    ]
    if any(act in headline_lower for act in activation_signals):
        return None

    headline_has_inj = any(kw in headline_lower for kw in INJURY_KEYWORDS)
    has_exit_signal = any(sig in headline_lower for sig in IN_GAME_EXIT_SIGNALS) or (
        espn_status not in ('ACTIVE', 'NORMAL', '') and any(sig in full_text for sig in IN_GAME_EXIT_SIGNALS)
    )

    if headline_has_inj and has_exit_signal:
        ctx = (player_context or {}).get(pid, {})
        return {
            'player': player.get('name', 'Unknown'),
            'pts': round(pts, 2),
            'proj': round(proj, 2),
            'pos_name': ctx.get('pos_name', player.get('pos_name', 'FLEX')),
            'pos_rank': ctx.get('pos_rank', 999),
            'season_avg': ctx.get('season_avg', 0.0),
            'expected_rem_pts': ctx.get('expected_rem_pts', 0.0),
            'headline': details['headline'],
            'story': details['story']
        }
    return None

def format_nfl_statline(stats):
    if not stats: return ""
    parts = []
    # Passing
    p_yd, p_td, ints = stats.get('3', 0.0), stats.get('4', 0.0), stats.get('20', 0.0)
    if p_yd > 0:
        parts.append(f"{int(p_yd)} Pass Yds, {int(p_td)} Pass TDs")
        if ints > 0: parts.append(f"{int(ints)} INTs")
    # Rushing
    r_yd, r_td = stats.get('24', 0.0), stats.get('25', 0.0)
    if r_yd > 0: parts.append(f"{int(r_yd)} Rush Yds")
    if r_td > 0: parts.append(f"{int(r_td)} Rush TDs")
    # Receiving
    rec, rec_yd, rec_td = stats.get('53', 0.0), stats.get('42', 0.0), stats.get('43', 0.0)
    if rec > 0 or rec_yd > 0: parts.append(f"{int(rec)} rec for {int(rec_yd)} Yds")
    if rec_td > 0: parts.append(f"{int(rec_td)} Rec TDs")
    
    if not parts: return ""
    return " | " + ", ".join(parts)

athlete_tenure_cache = {}
_tenure_cache_file = Path(__file__).resolve().parent / "athlete_tenure_cache.json"
if _tenure_cache_file.exists():
    try:
        with open(_tenure_cache_file, "r") as tf:
            athlete_tenure_cache = json.load(tf)
    except Exception:
        athlete_tenure_cache = {}

def save_tenure_cache():
    try:
        with open(_tenure_cache_file, "w") as tf:
            json.dump(athlete_tenure_cache, tf)
    except Exception:
        pass

def fetch_athlete_tenure(pid: int) -> str:
    """Fetches official NFL experience and draft year from ESPN Core API."""
    pid_str = str(pid)
    if pid_str in athlete_tenure_cache:
        return athlete_tenure_cache[pid_str]
    url = f"https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/athletes/{pid}"
    try:
        r = requests.get(url, timeout=1.5)
        if r.status_code == 200:
            d = r.json()
            years = d.get('experience', {}).get('years')
            draft_yr = d.get('draft', {}).get('year')
            if years == 1 or draft_yr == 2026:
                s = "Rookie (1st Year, Class of 2026)"
            elif years == 2 or draft_yr == 2025:
                s = "2nd-Year Sophomore (Drafted 2025)"
            elif years == 3 or draft_yr == 2024:
                s = "3rd-Year Player (Drafted 2024)"
            elif years and years > 3:
                s = f"{years}th-Year Veteran" + (f" (Drafted {draft_yr})" if draft_yr else "")
            elif draft_yr:
                s = f"Drafted in {draft_yr}"
            else:
                s = ""
            athlete_tenure_cache[pid_str] = s
            return s
    except Exception:
        pass
    athlete_tenure_cache[pid_str] = ""
    return ""

def fetch_league_draft_context(season: int, cookies: dict) -> dict:
    """
    Fetches our actual BFL draft (`mDraftDetail` + `kona_player_info`) and returns a dict mapping
    `player_id -> {'draft_pick': int, 'draft_round': int, 'pos_draft_rank': int, 'pos_name': str}`.
    Disk-cached per season so draft order is exact and apples-to-apples with current positional rank.
    """
    cache_file = Path(__file__).resolve().parent / "live_state" / f"bfl_draft_{season}.json"
    if cache_file.exists():
        try:
            with open(cache_file, "r") as f:
                raw_cached = json.load(f)
                parsed = {int(k): v for k, v in raw_cached.items()}
                # Auto-refresh older cache files that predate `drafted_by_team_id` provenance tracking
                sample_v = next(iter(parsed.values()), {}) if parsed else {}
                if parsed and "drafted_by_team_id" in sample_v:
                    return parsed
        except Exception:
            pass

    pos_map = {1: "QB", 2: "RB", 3: "WR", 4: "TE", 5: "K", 16: "D/ST"}
    out = {}
    try:
        url = f"https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}/segments/0/leagues/{ESPN_LEAGUE_ID}?view=mDraftDetail"
        r = requests.get(url, cookies=cookies, timeout=8)
        if r.status_code != 200:
            return out
        picks = sorted(r.json().get("draftDetail", {}).get("picks", []), key=lambda x: x.get("overallPickNumber", 9999))
        if not picks:
            return out

        all_pids = [pk.get("playerId") for pk in picks if pk.get("playerId")]
        pos_by_pid = {}
        if all_pids:
            headers = {"x-fantasy-filter": json.dumps({"players": {"filterIds": {"value": all_pids}}})}
            kr = requests.get(
                f"https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}/segments/0/leagues/{ESPN_LEAGUE_ID}?view=kona_player_info",
                cookies=cookies,
                headers=headers,
                timeout=8,
            )
            if kr.status_code == 200:
                for p_entry in kr.json().get("players", []):
                    pl = p_entry.get("player", {})
                    if pl.get("id"):
                        pos_by_pid[pl["id"]] = pos_map.get(pl.get("defaultPositionId", 0), "FLEX")

        pos_counters = {}
        for pk in picks:
            pid = pk.get("playerId")
            ovr = pk.get("overallPickNumber")
            rnd = pk.get("roundId")
            if not pid or not ovr:
                continue
            pname = pos_by_pid.get(pid, "FLEX")
            pos_counters[pname] = pos_counters.get(pname, 0) + 1
            out[int(pid)] = {
                "draft_pick": int(ovr),
                "draft_round": int(rnd or 0),
                "pos_draft_rank": int(pos_counters[pname]),
                "pos_name": pname,
                "drafted_by_team_id": int(pk.get("teamId") or 0),
            }

        if out:
            cache_file.parent.mkdir(exist_ok=True)
            with open(cache_file, "w") as f:
                json.dump({str(k): v for k, v in out.items()}, f, indent=2)
    except Exception:
        pass
    return out


def _format_acquisition_provenance(ctx: dict, pos_name: str) -> str:
    """
    Returns an explicit, accurate acquisition string so hosts NEVER falsely credit a manager
    for drafting a player they actually acquired via Trade or Waivers/FA!
    """
    acq_type = str(ctx.get('acquisition_type') or '').upper()
    owner_nm = ctx.get('owner_name') or ''
    drafter_nm = ctx.get('drafted_by_owner') or ''
    owner_tid = ctx.get('owner_team_id')
    drafter_tid = ctx.get('drafted_by_team_id')
    tr_wk = ctx.get('acquired_via_trade_week')
    tr_from = ctx.get('acquired_from_owner')

    draft_pick = ctx.get('draft_pick')
    draft_round = ctx.get('draft_round', '?')
    pdr = ctx.get('pos_draft_rank')
    pdr_str = f", {pos_name}{pdr} drafted" if pdr else ""
    orig_draft = f"BFL Pick #{draft_pick} (Rd {draft_round}{pdr_str})" if draft_pick else ""
    orig_by = f" by {drafter_nm}" if drafter_nm else ""

    if tr_wk and tr_from:
        if orig_draft:
            return f"Acquired via Wk {tr_wk} TRADE from {tr_from} (originally {orig_draft}{orig_by})"
        return f"Acquired via Wk {tr_wk} TRADE from {tr_from} (originally undrafted)"
    if acq_type == "TRADE":
        if orig_draft:
            return f"Acquired via TRADE (originally {orig_draft}{orig_by})"
        return "Acquired via TRADE (originally undrafted)"
    if acq_type == "ADD" or (drafter_tid and owner_tid and int(drafter_tid) != int(owner_tid)):
        if orig_draft:
            return f"Waiver/FA Pickup (originally {orig_draft}{orig_by} — NOT drafted by {owner_nm or 'current owner'})"
        return f"Undrafted Waiver/FA Pickup by {owner_nm}" if owner_nm else "Undrafted Waiver/FA Pickup"
    if orig_draft:
        by_lbl = f"Drafted by {owner_nm} at " if owner_nm else "Drafted at "
        return f"{by_lbl}{orig_draft}"
    if ctx.get('has_bfl_draft'):
        return "Undrafted in BFL"
    return f"ADP {ctx.get('adp', 200.0)}" if float(ctx.get('adp', 200.0)) < 180 else "Undrafted Flyer"


def format_player_string(p, player_context):
    """
    Formats a player's Week box-score line WITHOUT post-game ESPN injury tags ([OUT]/[DOUBTFUL])
    so hosts never mistake a Monday post-game injury designation for a pre-game inactive starter.
    Includes exact acquisition provenance (Drafted vs. Trade vs. Waiver/FA) & current positional ranking.
    """
    ctx = player_context.get(p['id'], {'injury': 'ACTIVE', 'outlook': '', 'adp': 200.0, 'season_avg': 0.0, 'tenure': '', 'pos_name': 'FLEX', 'pos_rank': 999})
    pos_name = ctx.get('pos_name', p.get('pos_name', 'FLEX'))
    draft_str = _format_acquisition_provenance(ctx, pos_name)
    avg_str = f", Avg {ctx['season_avg']} pts/gm" if ctx['season_avg'] > 0 else ""
    tenure_str = f" [{ctx['tenure']}]" if ctx.get('tenure') else ""
    pos_rank = ctx.get('pos_rank', 999)
    rank_str = f" [{pos_name}{pos_rank} Overall]" if 1 <= pos_rank <= 100 and pos_name in ('QB', 'RB', 'WR', 'TE') else ""
    stats_str = format_nfl_statline(p.get('stats_dict', {}))
    
    team_abbr = NFL_TEAMS.get(p.get('pro_team_id', 0), 'FA')
    team_str = f" ({team_abbr})" if team_abbr != 'FA' else ""
    
    pts_clean = round(float(p.get('pts', 0.0)), 2)
    proj_clean = round(float(p.get('proj', 0.0)), 2)
    return f"{p['name']}{team_str}{tenure_str}{rank_str} (Scored: {pts_clean}, Proj: {proj_clean}, {draft_str}{avg_str}{stats_str})"


def build_player_intelligence_tidbit(p: dict, player_context: dict, roto: dict = None, week_num: int = None) -> str:
    """
    Generates apples-to-apples analytical context on a player's Preseason Draft Slot vs. Actual Season Reality
    (comparing BFL Positional Draft Rank vs. Current Positional Rank, plus Preseason Proj PPG vs. Actual PPG)
    and their Last 3 Games NFL usage & fantasy scoring trend.
    """
    ctx = player_context.get(p['id'], {})
    pos_name = ctx.get('pos_name', p.get('pos_name', 'FLEX'))
    if pos_name not in ('QB', 'RB', 'WR', 'TE'):
        return ""

    pos_rank = ctx.get('pos_rank', 999)
    total_rank = ctx.get('total_rank', 999)
    adp = round(float(ctx.get('adp', 200.0)), 1)
    draft_pick = ctx.get('draft_pick')
    draft_round = ctx.get('draft_round')
    pos_draft_rank = ctx.get('pos_draft_rank')
    has_bfl_draft = ctx.get('has_bfl_draft', False)
    pre_avg = ctx.get('preseason_proj_avg', 0.0)
    season_avg = ctx.get('season_avg', 0.0)
    wk_prev = ctx.get('wk_prev_pts', 0.0)
    wk_curr = round(float(p.get('pts', 0.0)), 2)

    parts = []
    if season_avg > 0 and 1 <= pos_rank <= 100:
        ppg_diff = round(season_avg - pre_avg, 1) if pre_avg > 0 else 0.0

        # Apples-to-apples comparisons only:
        # 1) Positional Draft Rank vs Current Positional Rank (e.g. TE14 drafted -> TE2 Overall = +12 TE spots)
        # 2) BFL Overall Pick vs Current Overall Rank (e.g. Pick #124 -> #44 Overall = +80 overall spots)
        pos_leap = (pos_draft_rank - pos_rank) if (pos_draft_rank and pos_rank <= 100) else 0
        ovr_leap = (draft_pick - total_rank) if (draft_pick and total_rank < 350) else 0

        if draft_pick:
            draft_lbl = f"BFL Pick #{draft_pick} (Rd {draft_round}, {pos_name}{pos_draft_rank} drafted)"
        elif has_bfl_draft:
            draft_lbl = "Undrafted in the BFL Draft"
        else:
            draft_lbl = f"ADP {adp}" if adp < 170 else "Undrafted/Late-Round Flyer (ADP 170+)"

        pre_proj_lbl = f", `{pre_avg} PPG` preseason projection" if pre_avg > 0 else ""

        is_outperformer = (
            ppg_diff >= 2.5
            or pos_leap >= 8
            or ovr_leap >= 35
            or (has_bfl_draft and not draft_pick and pos_rank <= 24 and season_avg >= 10.0)
        )
        is_elite_anchor = (
            ((draft_pick and draft_pick <= 32) or (not has_bfl_draft and adp <= 28))
            and pos_rank <= 8
        )
        is_underperformer = (
            ((draft_pick and draft_pick <= 64) or (not has_bfl_draft and adp <= 55))
            and (ppg_diff <= -2.5 or (pos_leap <= -10 if pos_draft_rank else pos_rank >= 24))
        )

        prov_lbl = _format_acquisition_provenance(ctx, pos_name)
        is_non_draft_acq = prov_lbl.startswith(("Acquired via", "Waiver/FA", "Undrafted Waiver/FA"))
        draft_verb = f"`{prov_lbl}`"

        if is_outperformer:
            leap_clauses = []
            if pos_leap >= 5:
                leap_clauses.append(f"`+{pos_leap}` {pos_name} spots above draft slot")
            if ovr_leap >= 20:
                leap_clauses.append(f"`+{ovr_leap}` overall spots (`Pick #{draft_pick}` ➡️ `#{total_rank} Overall`)")
            leap_str = f" — {', '.join(leap_clauses)}" if leap_clauses else ""
            diff_str = f"`{ppg_diff:+.1f} PPG` over preseason projection" if pre_avg > 0 else ""
            detail_bits = [b for b in [diff_str] if b]
            detail_paren = f" ({', '.join(detail_bits)})" if detail_bits else ""
            val_tag = "ACQUISITION STEAL / OUTPERFORMER" if is_non_draft_acq else "DRAFT STEAL / OUTPERFORMER"
            parts.append(
                f"🚀 **Value vs. Reality ({val_tag}):** {draft_verb}{pre_proj_lbl}, "
                f"{p['name']} is outperforming expectations as **`{pos_name}{pos_rank} Overall` (`#{total_rank} Overall`, `{season_avg} PPG`)**{detail_paren}{leap_str}!"
            )
        elif is_elite_anchor:
            parts.append(
                f"👑 **Value vs. Reality (ELITE ANCHOR):** {draft_verb}{pre_proj_lbl}, "
                f"{p['name']} is delivering as **`{pos_name}{pos_rank} Overall` (`#{total_rank} Overall`, `{season_avg} PPG`)**."
            )
        elif is_underperformer:
            diff_str = f" (`{ppg_diff:+.1f} PPG` vs. `{pre_avg} PPG` preseason projection)" if pre_avg > 0 else ""
            pos_drop_str = f" (`{pos_leap}` {pos_name} spots vs. draft slot)" if pos_leap <= -8 else ""
            parts.append(
                f"📉 **Value vs. Reality (UNDERPERFORMING):** {draft_verb}, "
                f"{p['name']} sits at **`{pos_name}{pos_rank} Overall` (`{season_avg} PPG`)**{diff_str}{pos_drop_str}."
            )

    trend_3gm = (roto or {}).get('trend_3gm', '')
    if trend_3gm:
        if week_num and week_num >= 2 and wk_prev > 0:
            pts_note = f" [Recent Fantasy Scores: Wk {week_num - 1} `{wk_prev}` pts ➡️ Wk {week_num} `{wk_curr}` pts]"
        else:
            pts_note = ""
        parts.append(f"📈 **Recent Multi-Week Trend:** {trend_3gm}{pts_note}")

    if not parts:
        return ""
    return "  *📊 Player Expectation vs. Reality & Multi-Week Trend:* " + " | ".join(parts) + "\n"

def calculate_season_trajectories(raw_data: dict, current_week: int, teams: dict):
    """Calculates division records, overall records, streaks, and trajectories for all 16 teams."""
    records = {tid: {
        'overall_w': 0, 'overall_l': 0,
        'div_w': 0, 'div_l': 0,
        'points_for': 0.0, 'points_against': 0.0,
        'results': [],
        'scores': []
    } for tid in teams}

    for g in sorted(raw_data.get('schedule', []), key=lambda x: x.get('matchupPeriodId', 0)):
        wk = g.get('matchupPeriodId')
        if wk <= current_week:
            a_id = g.get('away', {}).get('teamId')
            h_id = g.get('home', {}).get('teamId')
            a_pts = float(g.get('away', {}).get('totalPoints', 0.0) or g.get('away', {}).get('totalPointsLive', 0.0) or 0.0)
            h_pts = float(g.get('home', {}).get('totalPoints', 0.0) or g.get('home', {}).get('totalPointsLive', 0.0) or 0.0)
            if not a_id or not h_id: continue
            
            a_div = teams[a_id].get('division')
            h_div = teams[h_id].get('division')
            is_div = (a_div == h_div)
            
            records[a_id]['points_for'] += a_pts
            records[a_id]['points_against'] += h_pts
            records[h_id]['points_for'] += h_pts
            records[h_id]['points_against'] += a_pts
            
            records[a_id]['scores'].append(a_pts)
            records[h_id]['scores'].append(h_pts)
            
            if a_pts > h_pts:
                records[a_id]['overall_w'] += 1
                records[h_id]['overall_l'] += 1
                records[a_id]['results'].append(('W', wk, teams[h_id]['owner'], a_pts, h_pts, is_div))
                records[h_id]['results'].append(('L', wk, teams[a_id]['owner'], h_pts, a_pts, is_div))
                if is_div:
                    records[a_id]['div_w'] += 1
                    records[h_id]['div_l'] += 1
            else:
                records[h_id]['overall_w'] += 1
                records[a_id]['overall_l'] += 1
                records[h_id]['results'].append(('W', wk, teams[a_id]['owner'], h_pts, a_pts, is_div))
                records[a_id]['results'].append(('L', wk, teams[h_id]['owner'], a_pts, h_pts, is_div))
                if is_div:
                    records[h_id]['div_w'] += 1
                    records[a_id]['div_l'] += 1

    # Calculate league-wide ranks for Points For (PF) and Points Against (PA)
    by_pf = sorted(records.items(), key=lambda x: x[1]['points_for'], reverse=True)
    for rank, (tid, r) in enumerate(by_pf, 1):
        r['pf_rank'] = rank
        
    by_pa = sorted(records.items(), key=lambda x: x[1]['points_against'], reverse=True)
    for rank, (tid, r) in enumerate(by_pa, 1):
        r['pa_rank'] = rank

    # Streaks and narrative status
    for tid, r in records.items():
        res_letters = [x[0] for x in r['results']]
        if res_letters:
            streak_type = res_letters[-1]
            streak_cnt = 0
            for x in reversed(res_letters):
                if x == streak_type:
                    streak_cnt += 1
                else:
                    break
            r['streak_str'] = f"{streak_type}{streak_cnt}"
            r['streak_type'] = streak_type
            r['streak_cnt'] = streak_cnt
        else:
            r['streak_str'] = "N/A"
            r['streak_type'] = ""
            r['streak_cnt'] = 0

        # Trajectory & Luck classification
        if r['overall_l'] == 0:
            r['status_tag'] = f"🔥 UNDEFEATED JUGGERNAUT ({r['overall_w']}-0)"
        elif r['overall_w'] == 0:
            r['status_tag'] = f"💔 WINLESS & SNAKEBITTEN (0-{r['overall_l']}, Faced Rank #{r['pa_rank']} Gauntlet)"
        elif r['overall_w'] < r['overall_l'] and r['pf_rank'] <= 5:
            r['status_tag'] = f"⚡ UNLUCKY POWERHOUSE (Rank #{r['pf_rank']} Scoring, but {r['overall_w']}-{r['overall_l']})"
        elif r['overall_w'] > r['overall_l'] and r['pf_rank'] >= 12:
            r['status_tag'] = f"🍀 LUCKY CHARM / PAPER TIGER (Rank #{r['pf_rank']} Scoring, yet {r['overall_w']}-{r['overall_l']})"
        elif r['streak_type'] == 'W' and r['streak_cnt'] >= 3:
            r['status_tag'] = f"🚀 SURGING (Red-Hot {r['streak_cnt']}-Game Win Streak)"
        elif r['streak_type'] == 'L' and r['streak_cnt'] >= 3:
            r['status_tag'] = f"🧊 IN FREEFALL (Cold {r['streak_cnt']}-Game Losing Skid)"
        else:
            r['status_tag'] = "⚖️ CONTENDER IN THE PACK"

    return records

_PRO_TEAM_SCHEDULE_CACHE: dict = {}


def fetch_pro_team_schedule_metadata(season: int) -> dict:
    """
    Fetches NFL team bye weeks and weekly game-window boundaries from ESPN's
    `proTeamSchedules_wl` endpoint (cached in memory per season).
    Returns:
      {
        'bye_week_by_pro_team': {pro_team_id: bye_week_int},
        'week_end_ms': {scoring_period_int: last_game_plus_4h_ms},
      }
    """
    if season in _PRO_TEAM_SCHEDULE_CACHE:
        return _PRO_TEAM_SCHEDULE_CACHE[season]

    meta = {'bye_week_by_pro_team': {}, 'week_end_ms': {}}
    try:
        url = f"https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}?view=proTeamSchedules_wl"
        r = requests.get(url, timeout=10)
        if r.status_code == 200:
            pro_teams = r.json().get('settings', {}).get('proTeams', [])
            sp_max: dict = {}
            for pt in pro_teams:
                ptid = pt.get('id')
                bw = pt.get('byeWeek')
                if ptid is not None and bw:
                    meta['bye_week_by_pro_team'][int(ptid)] = int(bw)
                for sp_str, games in (pt.get('proGamesByScoringPeriod') or {}).items():
                    try:
                        sp = int(sp_str)
                    except Exception:
                        continue
                    for g in games:
                        gd = g.get('date')
                        if gd:
                            sp_max[sp] = max(sp_max.get(sp, 0), int(gd))
            # A fantasy week closes ~4 hours after its final NFL kickoff (MNF)
            for sp, mx in sp_max.items():
                meta['week_end_ms'][sp] = mx + (4 * 3600 * 1000)
    except Exception:
        pass

    _PRO_TEAM_SCHEDULE_CACHE[season] = meta
    return meta


def map_trade_timestamp_to_week(ts_ms: int, week_end_ms: dict, fallback_week: int) -> int:
    """Maps an ESPN trade execution epoch (ms) to its exact fantasy week (scoring period)."""
    if not ts_ms or not week_end_ms:
        return int(fallback_week)
    for sp in sorted(week_end_ms.keys()):
        if ts_ms <= week_end_ms[sp]:
            return int(sp)
    return int(fallback_week)


def _format_ct_timestamp(ts_ms: int) -> str:
    """Formats an epoch timestamp (ms) into human-readable Central Time (e.g., 'Tue Dec 1, 4:35 PM CT')."""
    if not ts_ms:
        return ""
    try:
        from zoneinfo import ZoneInfo
        dt = datetime.datetime.fromtimestamp(ts_ms / 1000.0, tz=ZoneInfo("America/Chicago"))
        hour12 = dt.strftime("%I").lstrip("0") or "12"
        return f"{dt.strftime('%a %b')} {dt.day}, {hour12}:{dt.strftime('%M %p')} CT"
    except Exception:
        dt = datetime.datetime.fromtimestamp(ts_ms / 1000.0)
        return dt.strftime("%a %b %d, %I:%M %p")


def fetch_espn_activity_trade_topics(league_id: str, season: int, cookies: dict, limit: int = 250) -> list:
    """
    Fetches authoritative executed trades from ESPN's `kona_league_communication`
    activity feed (`ACTIVITY_TRANSACTIONS`, `messageTypeId == 244` = Trade Processed).
    Returns the raw list of topic dicts across all 16 teams (never stripped by team visibility).
    """
    if not league_id:
        return []
    url = (
        f"https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}"
        f"/segments/0/leagues/{league_id}/communication/?view=kona_league_communication"
    )
    topics: list = []
    offset = 0
    page_size = min(200, max(50, int(limit)))
    try:
        while offset < limit:
            flt = {
                "topics": {
                    "filterType": {"value": ["ACTIVITY_TRANSACTIONS"]},
                    "limit": page_size,
                    "limitPerMessageSet": {"value": 25},
                    "offset": offset,
                    "sortMessageDate": {"sortPriority": 1, "sortAsc": False},
                    "sortFor": {"sortPriority": 2, "sortAsc": False},
                    "filterIncludeMessageTypeIds": {"value": [244]},
                }
            }
            r = requests.get(
                url,
                cookies=cookies or {},
                headers={"x-fantasy-filter": json.dumps(flt)},
                timeout=12,
            )
            if r.status_code != 200:
                break
            batch = r.json().get("topics") or []
            if not batch:
                break
            topics.extend(batch)
            if len(batch) < page_size:
                break
            offset += len(batch)
    except Exception:
        pass
    return topics


def resolve_point_in_time_player_status(
    *,
    on_bye: bool,
    wk_proj: float | None,
    wk_pts: float | None,
    raw_injury: str,
    prev_slot: int | None = None,
) -> str:
    """
    Computes a player's accurate POINT-IN-TIME status for the specific trade week `w`.
    Priority:
      1. `ON_BYE` if their NFL team had its bye in Week `w` (ESPN keeps `injuryStatus == 'ACTIVE'` on byes).
      2. `ACTIVE` if they had positive Week `w` projected points (`wk_proj > 0`) or scored/played (`wk_pts > 0`) —
         this guarantees healthy/returning stars (e.g. Josh Allen or Josh Jacobs coming off prior-week IR)
         are NEVER mislabeled as injured because of stale/later status fields.
      3. Explicit sidelined status (`IR`, `OUT`, `DOUBTFUL`, `SUSPENSION`) when `wk_proj` is 0/absent.
      4. `OUT/INACTIVE` if `QUESTIONABLE` with `0.0` Week `w` projection (ruled inactive).
      5. Fallback `ACTIVE`.
    """
    if on_bye:
        return "ON_BYE"
    if (wk_proj is not None and wk_proj > 0.0) or (wk_pts is not None and wk_pts > 0.0):
        return "ACTIVE"
    inj_u = str(raw_injury or "ACTIVE").upper().strip()
    if inj_u in ("INJURY_RESERVE", "IR") or (prev_slot == 21 and (wk_proj is None or wk_proj <= 0.0)):
        return "IR"
    if inj_u in ("OUT", "DOUBTFUL", "SUSPENSION"):
        return inj_u
    if inj_u == "QUESTIONABLE" and wk_proj is not None and wk_proj <= 0.0:
        return "OUT/INACTIVE"
    if (wk_proj is not None and wk_proj <= 0.0) and (wk_pts is None or wk_pts <= 0.0):
        return "INACTIVE/BYE"
    return "ACTIVE"


def parse_espn_activity_trades(
    topics: list,
    teams: dict,
    week_end_ms: dict = None,
    fallback_week: int = 1,
) -> list:
    """
    Parses authoritative executed trades from ESPN's `kona_league_communication`
    (`ACTIVITY_TRANSACTIONS`, `messageTypeId == 244` = Trade Processed).
    Preserves exact atomic trades, chronological timestamps, and multi-hop chains
    without any roster-diffing hallucinations.
    """
    parsed = []
    seen_topics = set()
    for tp in topics or []:
        if tp.get('isDeleted'):
            continue
        tid_key = tp.get('id')
        if tid_key and tid_key in seen_topics:
            continue

        trade_msgs = [
            m for m in (tp.get('messages') or [])
            if m.get('messageTypeId') == 244
            and not m.get('isDeleted')
            and m.get('from') is not None
            and m.get('to') is not None
            and int(m.get('from')) > 0
            and int(m.get('to')) > 0
            and int(m.get('from')) != int(m.get('to'))
            and m.get('targetId') is not None
        ]
        if not trade_msgs:
            continue

        team_ids = sorted({int(m['from']) for m in trade_msgs} | {int(m['to']) for m in trade_msgs})
        if len(team_ids) != 2:
            continue

        ta, tb = team_ids[0], team_ids[1]
        a_pids = []
        b_pids = []
        seen_moves = set()
        for m in trade_msgs:
            fr = int(m['from'])
            to = int(m['to'])
            pid = int(m['targetId'])
            mv_key = (fr, to, pid)
            if mv_key in seen_moves:
                continue
            seen_moves.add(mv_key)
            if fr == ta and to == tb:
                a_pids.append(pid)
            elif fr == tb and to == ta:
                b_pids.append(pid)

        if not a_pids or not b_pids:
            continue

        ts_ms = int(tp.get('date') or 0)
        wk = map_trade_timestamp_to_week(ts_ms, week_end_ms or {}, fallback_week)
        owner_a = teams.get(ta, {}).get('owner', f"Team {ta}")
        owner_b = teams.get(tb, {}).get('owner', f"Team {tb}")
        if tid_key:
            seen_topics.add(tid_key)

        parsed.append({
            'topic_id': tid_key or f"trade_{wk}_{ta}_{tb}_{ts_ms}",
            'week': wk,
            'timestamp_ms': ts_ms,
            'timestamp_ct': _format_ct_timestamp(ts_ms),
            'team_a_id': ta,
            'team_b_id': tb,
            'owner_a': owner_a,
            'owner_b': owner_b,
            'a_sends': [{'id': pid} for pid in a_pids],
            'b_sends': [{'id': pid} for pid in b_pids],
            'source': 'espn_activity_244',
        })

    parsed.sort(key=lambda x: (int(x.get('week') or 0), int(x.get('timestamp_ms') or 0), str(x.get('topic_id') or '')))
    return parsed


def annotate_same_week_multi_hop_chains(trades: list) -> None:
    """
    Detects players flipped across 2+ trades in the same fantasy week and annotates
    downstream trades with exact multi-hop lineage (e.g., Samran -> Lukose -> Blake -> Nitesh).
    """
    by_week: dict = {}
    for tr in trades:
        by_week.setdefault(int(tr.get('week') or 0), []).append(tr)

    for wk, wk_trades in by_week.items():
        wk_trades.sort(key=lambda x: (int(x.get('timestamp_ms') or 0), str(x.get('topic_id') or '')))
        player_path: dict = {}  # player_key -> list of (owner_name, ts_ct)
        player_display: dict = {}
        for tr in wk_trades:
            notes = []
            oa = tr.get('owner_a', '')
            ob = tr.get('owner_b', '')
            ts_ct = tr.get('timestamp_ct', '')
            moves = [
                (p, oa, ob) for p in tr.get('a_sends', [])
            ] + [
                (p, ob, oa) for p in tr.get('b_sends', [])
            ]
            for p, frm, to in moves:
                if not isinstance(p, dict):
                    continue
                pkey = p.get('id') if p.get('id') is not None else str(p.get('name', '')).lower()
                pnm = p.get('name', str(pkey))
                player_display[pkey] = pnm
                if pkey not in player_path:
                    player_path[pkey] = [frm, to]
                else:
                    if player_path[pkey][-1] == frm:
                        player_path[pkey].append(to)
                    else:
                        player_path[pkey].extend([frm, to])
                    chain_str = " -> ".join(player_path[pkey])
                    hops = len(player_path[pkey]) - 1
                    notes.append(f"{pnm} flipped again ({hops}x in Week {wk}: {chain_str})")
            if notes:
                tr['multi_hop_notes'] = notes
            else:
                tr.pop('multi_hop_notes', None)


def _lookup_owner_playoff_profile(owner: str, entering_playoff_odds: dict) -> dict:
    """Finds `owner`'s entering-week Monte Carlo playoff odds & leverage swing."""
    if not entering_playoff_odds or not owner:
        return {}
    if owner in entering_playoff_odds:
        return entering_playoff_odds[owner]
    std = 'rej hoxha' if owner.lower() == 'rej hoxha' else standardize_name(owner)
    if std in entering_playoff_odds:
        return entering_playoff_odds[std]
    low = owner.lower()
    for k, v in entering_playoff_odds.items():
        if str(k).lower() == low or str(v.get('owner', '')).lower() == low:
            return v
    return {}


def _summarize_pretrade_roster_context(
    owner: str,
    sent_players: list,
    acquired_players: list,
    pre_trade_raw: dict,
    raw_data: dict,
    teams: dict,
    player_context: dict,
    week_num: int,
    bye_week_by_pro_team: dict = None,
    pre_trade_entries: list = None,
) -> dict:
    """
    Inspects `owner`'s POINT-IN-TIME pre-trade roster (`pre_trade_entries` from chronological replay,
    else `pre_trade_raw` Week w-1 before the deal; falls back to `raw_data` if absent) to detect:
      - `qb_surplus_others`: other starting-caliber QBs still on `owner`'s roster when trading a QB
      - `te_surplus_others`: other top TEs still on `owner`'s roster when trading a TE
      - `qb_room_pre`: pre-trade QB room (helpful when acquiring a QB to explain weak/bye QB room)
      - `rb_active_count_pre` / `rb_names_pre`: active pre-trade RB room
      - `need_summary`: concrete positional need / injured or bye incumbents at acquired positions
      - `pos_snapshot`: concise pre-trade depth summary at the traded positions
    """
    result = {
        'qb_surplus_others': [],
        'te_surplus_others': [],
        'qb_room_pre': [],
        'qb_active_count_pre': 0,
        'rb_active_count_pre': 0,
        'rb_names_pre': [],
        'need_summary': '',
        'pos_snapshot': '',
    }
    roster_src = pre_trade_raw or raw_data
    if pre_trade_entries is None and (not roster_src or not teams):
        return result

    pos_map = {1: 'QB', 2: 'RB', 3: 'WR', 4: 'TE', 5: 'K', 16: 'D/ST'}
    bye_map = bye_week_by_pro_team or {}
    target_tid = None
    for tid, t_info in (teams or {}).items():
        if t_info.get('owner') == owner:
            target_tid = tid
            break
    if pre_trade_entries is None and target_tid is None:
        return result

    entries = list(pre_trade_entries) if pre_trade_entries is not None else []
    if pre_trade_entries is None:
        for t in roster_src.get('teams', []):
            if t.get('id') == target_tid:
                entries = t.get('roster', {}).get('entries', [])
                break
    if not entries:
        return result

    sent_names = {(p['name'] if isinstance(p, dict) else str(p)).lower() for p in (sent_players or [])}
    acq_names = {(p['name'] if isinstance(p, dict) else str(p)).lower() for p in (acquired_players or [])}
    sent_positions = {p.get('pos', 'FLEX') for p in (sent_players or []) if isinstance(p, dict)}
    acq_positions = {p.get('pos', 'FLEX') for p in (acquired_players or []) if isinstance(p, dict)}

    # Build week_num projections & actuals from raw_data (trade week!) when available
    wk_proj_by_pid = {}
    wk_pts_by_pid = {}
    inj_by_pid = {}
    if raw_data:
        for t in raw_data.get('teams', []):
            for e in t.get('roster', {}).get('entries', []):
                pl = e.get('playerPoolEntry', {}).get('player', {})
                pid = pl.get('id')
                if not pid:
                    continue
                if pl.get('injuryStatus'):
                    inj_by_pid[pid] = pl.get('injuryStatus')
                for s in pl.get('stats', []):
                    if s.get('scoringPeriodId') == week_num:
                        if s.get('statSourceId') == 1:
                            wk_proj_by_pid[pid] = float(s.get('appliedTotal', 0.0) or 0.0)
                        elif s.get('statSourceId') == 0:
                            wk_pts_by_pid[pid] = float(s.get('appliedTotal', 0.0) or 0.0)

    by_pos: dict = {'QB': [], 'RB': [], 'WR': [], 'TE': []}
    for e in entries:
        pl = e.get('playerPoolEntry', {}).get('player', {})
        pid = pl.get('id')
        pname = pl.get('fullName', '')
        pos = pos_map.get(pl.get('defaultPositionId', 0), 'FLEX')
        if not pname or pos not in by_pos:
            continue
        ctx = (player_context or {}).get(pid, {})
        season_avg = float(ctx.get('season_avg', 0.0) or 0.0)
        pos_rank = int(ctx.get('pos_rank', 999) or 999)
        pro_tid = pl.get('proTeamId')
        on_bye = bool(pro_tid is not None and bye_map.get(int(pro_tid)) == week_num)
        wk_proj = wk_proj_by_pid.get(pid, None)
        wk_pts = wk_pts_by_pid.get(pid, None)
        if wk_proj is None:
            for s in pl.get('stats', []):
                if s.get('scoringPeriodId') == week_num and s.get('statSourceId') == 1:
                    wk_proj = float(s.get('appliedTotal', 0.0) or 0.0)
                elif s.get('scoringPeriodId') == week_num and s.get('statSourceId') == 0:
                    wk_pts = float(s.get('appliedTotal', 0.0) or 0.0)
        slot = e.get('lineupSlotId', 20)
        raw_inj = inj_by_pid.get(pid, ctx.get('injury', pl.get('injuryStatus', 'ACTIVE')))
        pit_status = resolve_point_in_time_player_status(
            on_bye=on_bye,
            wk_proj=wk_proj,
            wk_pts=wk_pts,
            raw_injury=raw_inj,
            prev_slot=slot,
        )
        is_active_wk = (pit_status == 'ACTIVE')
        by_pos[pos].append({
            'id': pid,
            'name': pname,
            'season_avg': season_avg,
            'pos_rank': pos_rank,
            'on_bye': on_bye,
            'pit_status': pit_status,
            'wk_proj': wk_proj if wk_proj is not None else 0.0,
            'is_active_wk': is_active_wk,
            'slot': slot,
        })

    # Detect QB surplus (had 2+ starting-caliber QBs pre-trade and traded one away!)
    if 'QB' in sent_positions:
        for q in sorted(by_pos['QB'], key=lambda x: -max(x['season_avg'], x['wk_proj'])):
            if q['name'].lower() in sent_names or q['name'].lower() in acq_names:
                continue
            if q['is_active_wk'] and (q['season_avg'] >= 12.0 or q['wk_proj'] >= 11.0 or q['pos_rank'] <= 24):
                lbl = f"{q['name']} ({q['season_avg']} PPG)" if q['season_avg'] > 0 else q['name']
                result['qb_surplus_others'].append(lbl)

    # Track pre-trade QB room (before acquiring/sending)
    pre_qbs = sorted(
        [q for q in by_pos['QB'] if q['name'].lower() not in acq_names],
        key=lambda x: -max(x['season_avg'], x['wk_proj']),
    )
    result['qb_active_count_pre'] = sum(1 for q in pre_qbs if q['is_active_wk'])
    for q in pre_qbs[:3]:
        tag = f" [Wk {week_num} BYE]" if q['on_bye'] else (f" [{q['pit_status']}]" if not q['is_active_wk'] else (f" ({q['season_avg']} PPG)" if q['season_avg'] > 0 else ""))
        result['qb_room_pre'].append(f"{q['name']}{tag}")

    # Detect TE surplus
    if 'TE' in sent_positions:
        for te in sorted(by_pos['TE'], key=lambda x: -max(x['season_avg'], x['wk_proj'])):
            if te['name'].lower() in sent_names or te['name'].lower() in acq_names:
                continue
            if te['is_active_wk'] and (te['season_avg'] >= 8.5 or te['pos_rank'] <= 14):
                lbl = f"{te['name']} ({te['season_avg']} PPG)" if te['season_avg'] > 0 else te['name']
                result['te_surplus_others'].append(lbl)

    # Track pre-trade RB room
    active_rbs = [
        r for r in by_pos['RB']
        if r['name'].lower() not in acq_names and r['is_active_wk'] and (r['season_avg'] >= 7.0 or r['wk_proj'] >= 6.0)
    ]
    result['rb_active_count_pre'] = len(active_rbs)
    result['rb_names_pre'] = [r['name'] for r in sorted(active_rbs, key=lambda x: -max(x['season_avg'], x['wk_proj']))[:3]]

    # Build point-in-time positional need summary strictly from the PRE-TRADE roster (no post-trade anachronisms!)
    req_starters = {'QB': 1, 'RB': 2, 'WR': 2, 'TE': 1}
    need_notes = []
    for pos in ('QB', 'RB', 'WR', 'TE'):
        if pos not in acq_positions:
            continue
        other_active = []
        other_sidelined = []
        for pl in by_pos[pos]:
            if pl['name'].lower() in acq_names or pl['name'].lower() in sent_names:
                continue
            if pl['is_active_wk']:
                other_active.append(pl['name'])
            else:
                rsn = (
                    f"Wk {week_num} BYE"
                    if pl['on_bye']
                    else (
                        "IR"
                        if pl['pit_status'] == 'IR'
                        else (
                            "inactive/bye"
                            if pl['pit_status'] == 'INACTIVE/BYE'
                            else pl['pit_status'].title()
                        )
                    )
                )
                other_sidelined.append(f"{pl['name']} ({rsn})")
        req = req_starters.get(pos, 1)
        if other_sidelined and len(other_active) < req:
            s_str = ", ".join(other_sidelined[:3])
            a_str = f"only {len(other_active)} other active {pos} ({', '.join(other_active)})" if other_active else f"0 other active {pos}s"
            need_notes.append(f"with {s_str} unavailable, {owner} had {a_str} pre-trade")
        elif other_sidelined:
            need_notes.append(f"{', '.join(other_sidelined[:2])} unavailable at {pos}")
        elif len(other_active) < req:
            need_notes.append(f"thin {pos} room pre-trade (only {len(other_active)} active {pos})")
    result['need_summary'] = "; ".join(need_notes)

    # Build concise pre-trade roster snapshot for relevant positions
    snap_bits = []
    relevant_pos = [p for p in ('QB', 'RB', 'WR', 'TE') if p in (sent_positions | acq_positions)]
    for pos in relevant_pos[:3]:
        room = sorted(by_pos[pos], key=lambda x: (-max(x['season_avg'], x['wk_proj']), x['name']))[:3]
        if room:
            r_strs = []
            for pl in room:
                tag = f" [Wk {week_num} BYE]" if pl['on_bye'] else (f" [{pl['pit_status']}]" if not pl['is_active_wk'] else "")
                r_strs.append(f"{pl['name']}{tag}")
            snap_bits.append(f"{pos}: {', '.join(r_strs)}")
    result['pos_snapshot'] = " | ".join(snap_bits)
    return result


def _summarize_manager_position_need(
    owner: str,
    acquired_players: list,
    raw_data: dict,
    teams: dict,
    player_context: dict,
    week_num: int,
) -> str:
    """
    Inspects `owner`'s roster in `raw_data` at the position(s) of `acquired_players`
    to surface the REAL reason they made the trade (e.g., incumbent starter on IR /
    Questionable-turned-inactive / bye week leaving 0-1 healthy starters at that position).
    """
    if not raw_data or not teams or not acquired_players:
        return ""
    pos_map = {1: 'QB', 2: 'RB', 3: 'WR', 4: 'TE', 5: 'K', 16: 'D/ST'}
    required_starters = {'QB': 1, 'RB': 2, 'WR': 2, 'TE': 1}

    target_tid = None
    for tid, t_info in teams.items():
        if t_info.get('owner') == owner:
            target_tid = tid
            break
    if target_tid is None:
        return ""

    acquired_names = {
        (p['name'] if isinstance(p, dict) else str(p)).lower()
        for p in acquired_players
    }
    acquired_positions = []
    for p in acquired_players:
        pos = p.get('pos', 'FLEX') if isinstance(p, dict) else 'FLEX'
        if pos in required_starters and pos not in acquired_positions:
            acquired_positions.append(pos)
    if not acquired_positions:
        return ""

    entries = []
    for t in raw_data.get('teams', []):
        if t.get('id') == target_tid:
            entries = t.get('roster', {}).get('entries', [])
            break
    if not entries:
        return ""

    notes = []
    for pos in acquired_positions:
        other_active = []
        other_sidelined = []
        for e in entries:
            pe = e.get('playerPoolEntry', {})
            p = pe.get('player', {})
            pid = p.get('id')
            pname = p.get('fullName', '')
            if not pname or pname.lower() in acquired_names:
                continue
            if pos_map.get(p.get('defaultPositionId', 0)) != pos:
                continue

            slot = e.get('lineupSlotId', 20)
            ctx = (player_context or {}).get(pid, {})
            inj = ctx.get('injury', p.get('injuryStatus', 'ACTIVE'))
            wk_pts, wk_proj = 0.0, 0.0
            for s in p.get('stats', []):
                if s.get('statSourceId') == 0 and s.get('scoringPeriodId') == week_num:
                    wk_pts = float(s.get('appliedTotal', 0.0) or 0.0)
                elif s.get('statSourceId') == 1 and s.get('scoringPeriodId') == week_num:
                    wk_proj = float(s.get('appliedTotal', 0.0) or 0.0)

            is_ir = (slot == 21) or (inj in ('INJURY_RESERVE', 'IR'))
            is_out_or_inactive = (
                is_ir
                or inj in ('OUT', 'DOUBTFUL', 'SUSPENSION')
                or (wk_pts == 0.0 and wk_proj == 0.0)
            )
            if is_out_or_inactive:
                reason = "IR" if is_ir else (inj.title() if inj not in ('ACTIVE', 'NORMAL', '') else "inactive/bye")
                other_sidelined.append(f"{pname} ({reason})")
            else:
                other_active.append(pname)

        req = required_starters.get(pos, 1)
        if other_sidelined and len(other_active) < req:
            sidelined_str = ", ".join(other_sidelined[:3])
            active_str = (
                f"only {len(other_active)} other active {pos} ({', '.join(other_active)})"
                if other_active
                else f"0 other active {pos}s"
            )
            notes.append(f"with {sidelined_str} unavailable, {owner} had {active_str} on the roster")
        elif other_sidelined:
            notes.append(f"{', '.join(other_sidelined[:2])} sidelined at {pos}")
        elif len(other_active) < req:
            notes.append(f"thin {pos} room (only {len(other_active)} other active {pos})")

    return "; ".join(notes)


def analyze_trade_strategic_motives(
    tr: dict,
    teams: dict = None,
    trajectories: dict = None,
    entering_week: int = None,
    raw_data: dict = None,
    player_context: dict = None,
    week_num: int = None,
    entering_playoff_odds: dict = None,
    pre_trade_ctx_a: dict = None,
    pre_trade_ctx_b: dict = None,
    bye_week_by_pro_team: dict = None,
) -> dict:
    """
    Generates calibrated, point-in-time roster-aware & playoff-leverage-aware strategic
    explanations for why each manager made the move.
    """
    a = tr['owner_a']
    b = tr['owner_b']
    a_sends = tr['a_sends']
    b_sends = tr['b_sends']
    eff_wk = int(tr.get('week') or week_num or entering_week or 1)

    a_names = [p['name'] if isinstance(p, dict) else p for p in a_sends]
    b_names = [p['name'] if isinstance(p, dict) else p for p in b_sends]
    all_names_str = ' '.join(a_names + b_names)

    # Index player_context by ID and lowercase full name for caliber calibration
    ctx_by_pid = dict(player_context or {})
    ctx_by_name = {}
    for _pid, _c in ctx_by_pid.items():
        _nm = str(_c.get('name') or '').strip().lower()
        if _nm:
            ctx_by_name[_nm] = _c
    if raw_data and player_context:
        for t in raw_data.get('teams', []):
            for e in t.get('roster', {}).get('entries', []):
                p = e.get('playerPoolEntry', {}).get('player', {})
                pid = p.get('id')
                nm = (p.get('fullName') or '').lower()
                if nm and pid in player_context:
                    ctx_by_name[nm] = player_context[pid]

    def _p_ctx(p) -> dict:
        if not isinstance(p, dict):
            return ctx_by_name.get(str(p).lower(), {})
        pid = p.get('id')
        if pid in ctx_by_pid:
            return ctx_by_pid[pid]
        return ctx_by_name.get(str(p.get('name') or '').lower(), {})

    def _p_status(p) -> str:
        if not isinstance(p, dict):
            return 'ACTIVE'
        st = str(p.get('status_at_trade') or '').upper().strip()
        if st:
            return st
        if p.get('on_bye'):
            return 'ON_BYE'
        inj = str(p.get('injury') or 'ACTIVE').upper().strip()
        if inj in ('INJURY_RESERVE', 'IR'):
            return 'IR'
        if inj in ('OUT', 'DOUBTFUL', 'SUSPENSION', 'OUT/INACTIVE'):
            return inj
        return 'ACTIVE'

    def _p_wk_proj(p) -> float:
        if not isinstance(p, dict):
            return 0.0
        if _p_status(p) in ('ON_BYE', 'IR', 'OUT', 'DOUBTFUL', 'SUSPENSION', 'OUT/INACTIVE'):
            return 0.0
        if p.get('wk_proj') is not None:
            return round(float(p.get('wk_proj') or 0.0), 1)
        c = _p_ctx(p)
        return round(float(c.get('season_avg', 0.0) or 0.0), 1)

    def _fmt_player_with_caliber(p, include_status: bool = True) -> str:
        if not isinstance(p, dict):
            return str(p)
        nm = p['name']
        pos = p.get('pos', 'FLEX')
        c = _p_ctx(p)
        avg = float(c.get('season_avg', 0.0) or 0.0)
        pr = int(c.get('pos_rank', 999) or 999)
        st = _p_status(p)
        proj = p.get('wk_proj')
        if avg > 0 and pr <= 100 and pos in ('QB', 'RB', 'WR', 'TE'):
            base = f"{nm} ({pos}{pr}, {avg} PPG"
        elif avg > 0:
            base = f"{nm} ({pos}, {avg} PPG"
        else:
            base = f"{nm} ({pos}"
        if include_status:
            if st == 'ON_BYE':
                base += f" — ON WK {eff_wk} BYE, 0.0 proj"
            elif st in ('IR', 'OUT', 'DOUBTFUL', 'SUSPENSION', 'OUT/INACTIVE'):
                base += f" — {st}, 0.0 proj"
            else:
                if proj is not None and float(proj) > 0:
                    base += f" — ACTIVE, Wk {eff_wk} Proj: {round(float(proj), 1)}"
                else:
                    base += " — ACTIVE"
        return base + ")"

    a_str = ', '.join([_fmt_player_with_caliber(p) for p in a_sends])
    b_str = ', '.join([_fmt_player_with_caliber(p) for p in b_sends])

    # Specific verified historical early-season narratives (only when matching exact early deals)
    if 'Brenton Strange' in all_names_str and 'Hockenson' in all_names_str:
        return {
            'tier': 'Starter / IR Stash Swap',
            'theme': 'Win-Now Emergency Starter vs. Injured IR Playoff Stash',
            'owner_a_why': f"{a} flipped active TE Brenton Strange to Daniel Kruszewski for T.J. Hockenson. Shawn U had the standings cushion and luxury to stash injured Pro-Bowl TE Hockenson on IR as an elite TE1 lottery ticket for the fantasy playoffs, trading immediate production for championship ceiling.",
            'owner_b_why': f"{b} desperately needed live, healthy starting fantasy points at tight end right now to stop a losing skid and stay afloat in the playoff race. Daniel could not afford an empty roster spot or waiting on Hockenson's return, opting for Brenton Strange as an immediate plug-and-play starter.",
            'debate': "Did Daniel panic-sell an elite weapon too early for a short-term bandaid, or was dumping an injured player the only pragmatic move to keep his season alive? Who wins this deal come playoff time?"
        }
    if 'Caleb Williams' in all_names_str and ('Aaron Rodgers' in all_names_str or 'Colston Loveland' in all_names_str):
        return {
            'tier': 'Blockbuster Trade',
            'theme': 'Blockbuster Franchise Overhaul: Youth & Elite Ceilings vs. Veteran Depth',
            'owner_a_why': f"{a} went all-in on dynamic youth and explosive ceiling! Shipped out veteran QB Aaron Rodgers, RB depth piece Justice Hill, and WR Keon Coleman to acquire 3rd-year franchise QB Caleb Williams and 2nd-year athletic phenom TE Colston Loveland, locking in two high-ceiling positional centerpieces.",
            'owner_b_why': f"{b} prioritized multi-position depth and starting stability. Nitesh absorbed veteran QB Aaron Rodgers to stabilize his signal-caller floor while adding Justice Hill (immediate backfield touches) and Keon Coleman to patch multiple lineup holes and cover upcoming bye weeks.",
            'debate': "Blockbuster of the year! Did Abe pull off a masterclass securing two young high-ceiling cornerstones, or did Nitesh fleece him by turning two players into a balanced haul of starting depth?"
        }
    if 'Tyler Warren' in all_names_str and ('Rachaad White' in all_names_str or 'Dallas Goedert' in all_names_str):
        return {
            'tier': 'Starter-Level Trade',
            'theme': '2-for-1 Elite TE Consolidation vs. Multi-Position Roster Refuel',
            'owner_a_why': f"{a} executed a textbook 2-for-1 consolidation! Shawn packaged starting RB2 Rachaad White and veteran TE Dallas Goedert to land breakout sophomore TE Tyler Warren, securing an every-week mismatch at tight end while trimming excess depth.",
            'owner_b_why': f"{b} was bleeding in the standings and desperately needed to turn a single star into multiple starting pieces. rej received starting RB Rachaad White and proven veteran TE Dallas Goedert to instantly raise his weekly scoring floor and fill two starting vacancies.",
            'debate': "Did rej sell his brightest young star out of desperation, or did the 2-for-1 haul give him the balanced starting lineup he desperately needed to stop his slide?"
        }
    if 'Ladd McConkey' in all_names_str and 'Marvin Harrison' in all_names_str:
        return {
            'tier': 'Blockbuster Trade',
            'theme': 'The 3-for-1 Mega-Consolidation Blockbuster',
            'owner_a_why': f"{a} targeted Ladd McConkey aggressively, paying a massive depth toll (Marvin Harrison Jr., Emmett Johnson, and MarShawn Lloyd) to consolidate his roster and secure McConkey as his preferred WR anchor.",
            'owner_b_why': f"{b} capitalized on an aggressive buyer to restock his entire roster with three high-upside weapons, adding massive insulation across multiple positions.",
            'debate': "A colossal 3-for-1! Did Nick overpay for McConkey, or did Shawn Lukose win the trade on sheer asset value and depth?"
        }
    if 'Jakobi Meyers' in all_names_str and 'Matthew Golden' in all_names_str:
        return {
            'tier': 'Depth / Role-Player Swap',
            'theme': 'Youth / Upside Flyer for Proven Veteran Floor',
            'owner_a_why': f"{a} acquired young talent to take a flyer on upside.",
            'owner_b_why': f"{b} acquired proven veteran Jakobi Meyers to provide reliable weekly PPR targets.",
            'debate': "Who gets more value: the steady veteran floor or the youthful upside flyer?"
        }
    if 'James Cook' in all_names_str and 'Achane' in all_names_str:
        return {
            'tier': 'Blockbuster Trade',
            'theme': 'RB Bellcow Consolidation vs. Explosive 2-for-1 Upside',
            'owner_a_why': f"{a} traded De'Von Achane and Jadarian Price to secure James Cook III as a true workhorse RB1.",
            'owner_b_why': f"{b} took on two explosive backs in Achane and Price to diversify his backfield depth and upside.",
            'debate': "Workhorse stability versus explosive multi-back depth: who won the backfield swap?"
        }

    # Dynamic Heuristic Engine for automated analysis
    a_len = len(a_sends)
    b_len = len(b_sends)

    # Calibrate Trade Magnitude Tier from actual player production & positional rank
    all_traded_ctx = [_p_ctx(p) for p in (a_sends + b_sends)]
    max_ppg = max((float(c.get('season_avg', 0.0) or 0.0) for c in all_traded_ctx), default=0.0)
    best_rank = min((int(c.get('pos_rank', 999) or 999) for c in all_traded_ctx), default=999)
    has_caliber_data = any(bool(c) for c in all_traded_ctx)
    if has_caliber_data:
        if (best_rank <= 8 and max_ppg >= 12.0) or max_ppg >= 14.5 or (a_len + b_len >= 4 and max_ppg >= 11.0):
            trade_tier = "Blockbuster Trade"
        elif max_ppg >= 9.5:
            trade_tier = "Starter-Level Trade"
        else:
            trade_tier = "Depth / Role-Player Swap (NOT a blockbuster — pragmatic spot-start / injury coverage deal)"
    else:
        trade_tier = "Starter-Level Trade" if (a_len + b_len) >= 3 else "Depth / Role-Player Swap"

    # Lookup ENTERING-THE-WEEK records, scoring profiles, AND Monte Carlo Playoff Odds / Leverage!
    a_po = _lookup_owner_playoff_profile(a, entering_playoff_odds or {})
    b_po = _lookup_owner_playoff_profile(b, entering_playoff_odds or {})

    def _fmt_entering_profile(owner_nm: str, po: dict) -> str:
        bits = []
        wk_prefix = f"entering Week {entering_week} at " if entering_week else "entering at "
        if teams and trajectories:
            for tid, t_info in teams.items():
                if t_info.get('owner') == owner_nm and tid in trajectories:
                    tr_o = trajectories[tid]
                    bits.append(f"{wk_prefix}{tr_o['overall_w']}-{tr_o['overall_l']}, #{tr_o['pf_rank']} scoring")
                    break
        if po:
            po_pct = float(po.get('playoff_pct', 0.0) or 0.0)
            swing = float(po.get('leverage_swing', 0.0) or 0.0)
            win_p = float(po.get('win_po_pct', po_pct) or po_pct)
            loss_p = float(po.get('loss_po_pct', po_pct) or po_pct)
            if po_pct >= 99.5:
                bits.append(f"{po_pct:.1f}% PO odds — ALREADY CLINCHED / ±0.0% cushion")
            elif po_pct <= 0.1 and swing <= 0.5:
                bits.append("0.0% PO odds — Loser's Bracket / draft-priority mode")
            elif swing >= 15.0:
                bits.append(f"{po_pct:.1f}% PO odds — HIGH-LEVERAGE MUST-WIN (Win: {win_p:.1f}% / Loss: {loss_p:.1f}%, ±{swing:.1f}% swing)")
            else:
                bits.append(f"{po_pct:.1f}% PO odds (±{swing:.1f}% swing)")
        return f" ({'; '.join(bits)})" if bits else ""

    a_rec_str = _fmt_entering_profile(a, a_po)
    b_rec_str = _fmt_entering_profile(b, b_po)

    # Point-in-time pre-trade roster context (from chronological replay if provided)
    ctx_a = pre_trade_ctx_a or _summarize_pretrade_roster_context(
        a, a_sends, b_sends, None, raw_data, teams, player_context, eff_wk, bye_week_by_pro_team
    )
    ctx_b = pre_trade_ctx_b or _summarize_pretrade_roster_context(
        b, b_sends, a_sends, None, raw_data, teams, player_context, eff_wk, bye_week_by_pro_team
    )
    a_need = ctx_a.get('need_summary', '')
    b_need = ctx_b.get('need_summary', '')

    # Per-player status classification (STRICTLY separating ACTIVE stars from BYE players & IR throw-ins!)
    def _classify_side(players: list) -> dict:
        active_p, bye_p, inj_headline, inj_throwin = [], [], [], []
        # Identify max PPG among active/non-DST players on this side to distinguish headliners vs throw-ins
        side_ppgs = [float(_p_ctx(p).get('season_avg', 0.0) or 0.0) for p in players]
        side_max_ppg = max(side_ppgs, default=0.0)
        wk_proj_sum = 0.0
        for p in players:
            st = _p_status(p)
            c = _p_ctx(p)
            avg = float(c.get('season_avg', 0.0) or 0.0)
            pr = int(c.get('pos_rank', 999) or 999)
            proj = _p_wk_proj(p)
            wk_proj_sum += proj
            if st == 'ON_BYE':
                bye_p.append(p)
            elif st in ('IR', 'OUT', 'DOUBTFUL', 'SUSPENSION', 'OUT/INACTIVE'):
                is_headline = (
                    len(players) == 1
                    or (avg >= 10.0 and avg >= side_max_ppg * 0.65)
                    or (pr <= 18 and side_max_ppg < 16.0)
                )
                if is_headline:
                    inj_headline.append(p)
                else:
                    inj_throwin.append(p)
            else:
                active_p.append(p)
        return {
            'active': active_p,
            'bye': bye_p,
            'inj_headline': inj_headline,
            'inj_throwin': inj_throwin,
            'wk_proj_sum': round(wk_proj_sum, 1),
            'positions': {p.get('pos', 'FLEX') for p in players if isinstance(p, dict)},
        }

    sa = _classify_side(a_sends)
    sb = _classify_side(b_sends)
    a_wk_delta = round(sb['wk_proj_sum'] - sa['wk_proj_sum'], 1)
    b_wk_delta = round(sa['wk_proj_sum'] - sb['wk_proj_sum'], 1)

    a_po_pct = float(a_po.get('playoff_pct', 50.0) or 50.0) if a_po else 50.0
    b_po_pct = float(b_po.get('playoff_pct', 50.0) or 50.0) if b_po else 50.0
    a_swing = float(a_po.get('leverage_swing', 0.0) or 0.0) if a_po else 0.0
    b_swing = float(b_po.get('leverage_swing', 0.0) or 0.0) if b_po else 0.0

    # Helper for throw-in IR clarification so hosts NEVER smear a depth IR tag onto healthy stars!
    def _throwin_clarity(side_cls: dict, sender: str) -> str:
        if not side_cls['inj_throwin'] or not side_cls['active']:
            return ""
        act_nms = ", ".join(p['name'] for p in side_cls['active'] if isinstance(p, dict))
        ir_nms = ", ".join(f"{p['name']} ({_p_status(p)})" for p in side_cls['inj_throwin'] if isinstance(p, dict))
        return f" [STATUS FACT-CHECK: {act_nms} was 100% HEALTHY/ACTIVE at trade time — ONLY depth throw-in {ir_nms} was sidelined!]"

    # PRIORITY 1: High-Leverage / Bubble Win-Now Week-of Bye Offload vs. Playoff Cushion Bye Absorption
    a_sheds_bye_for_wk = bool(sa['bye']) and a_wk_delta >= 4.0 and (a_swing >= 8.0 or (0.5 < a_po_pct < 85.0))
    b_sheds_bye_for_wk = bool(sb['bye']) and b_wk_delta >= 4.0 and (b_swing >= 8.0 or (0.5 < b_po_pct < 85.0))

    # PRIORITY 2: Positional Surplus Cash-In (e.g., trading healthy QB from a 2-3 QB surplus to upgrade scarce RB/WR!)
    a_qb_surplus_to_skill = (
        'QB' in sa['positions']
        and 'QB' not in sb['positions']
        and bool(ctx_a.get('qb_surplus_others'))
        and any(p.get('pos') == 'QB' and _p_status(p) == 'ACTIVE' for p in a_sends if isinstance(p, dict))
        and bool(sb['positions'] & {'RB', 'WR', 'TE'})
    )
    b_qb_surplus_to_skill = (
        'QB' in sb['positions']
        and 'QB' not in sa['positions']
        and bool(ctx_b.get('qb_surplus_others'))
        and any(p.get('pos') == 'QB' and _p_status(p) == 'ACTIVE' for p in b_sends if isinstance(p, dict))
        and bool(sa['positions'] & {'RB', 'WR', 'TE'})
    )

    if a_sheds_bye_for_wk and not b_sheds_bye_for_wk:
        bye_nms = ", ".join(p['name'] for p in sa['bye'] if isinstance(p, dict))
        b_is_cushioned = (b_po_pct >= 85.0)
        theme = (
            f"High-Leverage Week {eff_wk} Win-Now Push vs. Playoff-Cushion Bye Absorption"
            if b_is_cushioned
            else f"High-Leverage Week {eff_wk} Win-Now Push vs. Rest-of-Season Bye-Week Stash"
        )
        a_why = (
            f"{a}{a_rec_str} sold out for immediate Week {eff_wk} upside (+{a_wk_delta} net Week {eff_wk} projected pts)! "
            f"Couldn't afford {bye_nms} sitting on a Week {eff_wk} BYE (0.0 proj) in a pivotal week, so moved {a_str} to land active Week {eff_wk} firepower ({b_str})"
            + (f" — {a_need}." if a_need else ".")
            + _throwin_clarity(sa, a)
        )
        if b_is_cushioned:
            b_why = (
                f"{b}{b_rec_str} was already sitting comfortably in the playoffs ({b_po_pct:.1f}% PO odds, ±{b_swing:.1f}% swing), "
                f"giving them the luxury to absorb {bye_nms}'s Week {eff_wk} bye (giving up {abs(b_wk_delta)} immediate Week {eff_wk} proj pts) "
                f"to stockpile superior rest-of-season / playoff firepower ({a_str})!"
            )
            debate = (
                f"Classic deadline leverage play: did {a} make the exact right win-now gamble shedding {bye_nms}'s Week {eff_wk} bye to save their season, "
                f"or did {b} exploit their playoff cushion to build a December juggernaut?"
            )
        else:
            b_why = (
                f"{b}{b_rec_str} gambled on superior rest-of-season talent ({a_str}), willing to eat {bye_nms}'s Week {eff_wk} bye "
                f"(sacrificing {abs(b_wk_delta)} immediate Week {eff_wk} proj pts) to buy low on upside for the final stretch."
            )
            debate = (
                f"Classic deadline clash of timelines: did {a} make the smart survival call offloading {bye_nms}'s Week {eff_wk} bye for immediate points, "
                f"or did {b} steal the higher-ceiling talent for the stretch run?"
            )
    elif b_sheds_bye_for_wk and not a_sheds_bye_for_wk:
        bye_nms = ", ".join(p['name'] for p in sb['bye'] if isinstance(p, dict))
        a_is_cushioned = (a_po_pct >= 85.0)
        theme = (
            f"Playoff-Cushion Bye Absorption vs. High-Leverage Week {eff_wk} Win-Now Push"
            if a_is_cushioned
            else f"Rest-of-Season Bye-Week Stash vs. High-Leverage Week {eff_wk} Win-Now Push"
        )
        if a_is_cushioned:
            a_why = (
                f"{a}{a_rec_str} was already sitting comfortably in the playoffs ({a_po_pct:.1f}% PO odds, ±{a_swing:.1f}% swing), "
                f"giving them the luxury to absorb {bye_nms}'s Week {eff_wk} bye (sacrificing {abs(a_wk_delta)} Week {eff_wk} proj pts) "
                f"to land elite rest-of-season / playoff firepower ({b_str})!"
            )
            debate = (
                f"Classic deadline leverage play: did {b} make the pragmatic survival call offloading {bye_nms}'s Week {eff_wk} bye for immediate points, "
                f"or did {a} weaponize their playoff cushion to fleece a desperate contender?"
            )
        else:
            a_why = (
                f"{a}{a_rec_str} gambled on superior rest-of-season talent ({b_str}), willing to absorb {bye_nms}'s Week {eff_wk} bye "
                f"(sacrificing {abs(a_wk_delta)} immediate Week {eff_wk} proj pts) to buy low on upside for the stretch run."
            )
            debate = (
                f"Classic deadline clash of timelines: did {b} make the pragmatic survival call offloading {bye_nms}'s Week {eff_wk} bye for immediate points, "
                f"or did {a} steal the higher-ceiling talent for the final stretch?"
            )
        b_why = (
            f"{b}{b_rec_str} sold out for immediate Week {eff_wk} upside (+{b_wk_delta} net Week {eff_wk} projected pts)! "
            f"Couldn't survive {bye_nms} sitting on a Week {eff_wk} BYE (0.0 proj) in a must-win spot, so shipped {b_str} for active Week {eff_wk} starters ({a_str})"
            + (f" — {b_need}." if b_need else ".")
            + _throwin_clarity(sb, b)
        )
    elif a_qb_surplus_to_skill and not b_qb_surplus_to_skill:
        surp_qbs = ", ".join(ctx_a['qb_surplus_others'])
        acq_pos_lbl = "RB (a massive-premium scarce position in a 16-team league)" if 'RB' in sb['positions'] else "skill-position firepower"
        b_qb_pre = ", ".join(ctx_b.get('qb_room_pre') or [])
        theme = "1-QB Surplus Cash-In for Premium Positional Upgrade"
        a_why = (
            f"{a}{a_rec_str} dealt from a clear 1-QB surplus — already rostering {surp_qbs} alongside their traded QB — "
            f"cashing in excess QB value ({a_str}) to upgrade {acq_pos_lbl} with {b_str}"
            + (f" ({a_need})." if a_need else ".")
            + _throwin_clarity(sa, a)
        )
        b_why = (
            f"{b}{b_rec_str} paid up from {b_str} to land an immediate healthy QB upgrade ({a_str})"
            + (f" — upgrading a pre-trade QB room of {b_qb_pre}" if b_qb_pre else "")
            + (" to fuel a high-leverage playoff push." if b_swing >= 15.0 else " to stabilize the quarterback slot.")
            + _throwin_clarity(sa, a)
        )
        debate = (
            f"In a 16-team 1-QB league, did {a} make the savvy move converting surplus QB depth ({surp_qbs} still rostered) into {acq_pos_lbl}, "
            f"or did {b} steal the franchise QB that tilts the playoff bracket?"
        )
    elif b_qb_surplus_to_skill and not a_qb_surplus_to_skill:
        surp_qbs = ", ".join(ctx_b['qb_surplus_others'])
        acq_pos_lbl = "RB (a massive-premium scarce position in a 16-team league)" if 'RB' in sa['positions'] else "skill-position firepower"
        a_qb_pre = ", ".join(ctx_a.get('qb_room_pre') or [])
        theme = "Premium Positional Upgrade vs. 1-QB Surplus Cash-In"
        a_why = (
            f"{a}{a_rec_str} traded {a_str} to land an immediate healthy QB upgrade ({b_str})"
            + (f" — upgrading a pre-trade QB room of {a_qb_pre}" if a_qb_pre else "")
            + (f" ({a_need})." if a_need else ".")
            + _throwin_clarity(sb, b)
        )
        b_why = (
            f"{b}{b_rec_str} dealt from a clear 1-QB surplus — already rostering {surp_qbs} alongside their traded QB — "
            f"converting spare QB value ({b_str}) into {acq_pos_lbl} ({a_str})"
            + (f" ({b_need})." if b_need else ".")
            + _throwin_clarity(sb, b)
        )
        debate = (
            f"Did {b} play the 16-team positional scarcity game right by turning surplus QB depth ({surp_qbs} still rostered) into {acq_pos_lbl}, "
            f"or did {a} win the deal landing the stronger quarterback?"
        )
    elif sa['inj_headline'] and not sb['inj_headline']:
        inj_nms = ", ".join(f"{p['name']} ({_p_status(p)})" for p in sa['inj_headline'] if isinstance(p, dict))
        theme = "Win-Now Healthy Starter Acquisition vs. Injured Playoff Stash"
        a_why = f"{a}{a_rec_str} moved sidelined {inj_nms} (package: {a_str}) to acquire healthy, active Week {eff_wk} talent ({b_str})" + (f" — {a_need}." if a_need else " to score immediate points.")
        b_why = f"{b}{b_rec_str} took on sidelined {inj_nms} at a discount as an IR playoff stash, sacrificing immediate Week {eff_wk} production for December upside."
        debate = f"Can {a} capitalize with {b_str}, or will {b}'s injured stash ({inj_nms}) pay off in the playoffs?"
    elif sb['inj_headline'] and not sa['inj_headline']:
        inj_nms = ", ".join(f"{p['name']} ({_p_status(p)})" for p in sb['inj_headline'] if isinstance(p, dict))
        theme = "Injured Playoff Stash vs. Win-Now Healthy Starter Acquisition"
        a_why = f"{a}{a_rec_str} took on sidelined {inj_nms} to stash for the playoff stretch, using roster cushion to absorb the downtime."
        b_why = f"{b}{b_rec_str} moved sidelined {inj_nms} (package: {b_str}) to land healthy, immediate starting points ({a_str})" + (f" — {b_need}." if b_need else " to plug lineup holes.")
        debate = f"Did {b} sell {inj_nms} too cheaply for immediate points, or did they have no choice?"
    elif a_len > b_len:
        theme = f"Consolidation Trade ({a_len}-for-{b_len} Upgrade)"
        a_why = f"{a}{a_rec_str} bundled multiple pieces ({a_str}) to consolidate into {b_str}" + (f" ({a_need})." if a_need else " to boost starting lineup firepower.") + _throwin_clarity(sa, a)
        b_why = f"{b}{b_rec_str} parted with {b_str} to restock depth and patch lineup holes with {a_str}" + (f" ({b_need})." if b_need else ".") + _throwin_clarity(sb, b)
        debate = f"Did {a} sacrifice too much depth, or did {b} give up the best player in the deal?"
    elif b_len > a_len:
        theme = f"Depth Replenishment ({b_len}-for-{a_len} Multi-Asset Haul)"
        a_why = f"{a}{a_rec_str} traded {a_str} to acquire multiple pieces ({b_str})" + (f" — {a_need}." if a_need else " to patch lineup holes and cover weekly matchups.") + _throwin_clarity(sa, a)
        b_why = f"{b}{b_rec_str} packaged multiple pieces ({b_str}) to target {a_str}" + (f" ({b_need})." if b_need else ".") + _throwin_clarity(sb, b)
        debate = f"Did {b} consolidate successfully, or does {a}'s multi-piece haul provide better weekly floor?"
    else:
        is_depth_deal = trade_tier.startswith("Depth / Role-Player")
        theme = "Mutual Emergency Depth & Spot-Start Swap" if (is_depth_deal and (a_need or b_need)) else (
            "Role-Player Depth Swap" if is_depth_deal else "Positional Need & Lineup Realignment"
        )
        a_why = f"{a}{a_rec_str} acquired {b_str}" + (f" to address roster need: {a_need}." if a_need else " to rebalance positional depth and weekly matchups.") + _throwin_clarity(sa, a)
        b_why = f"{b}{b_rec_str} acquired {a_str}" + (f" to address roster need: {b_need}." if b_need else " to rebalance positional depth and cover weekly matchups.") + _throwin_clarity(sb, b)
        debate = (
            "Pragmatic role-player swap driven by real roster crunches—who got the better immediate fill-in without overpaying?"
            if is_depth_deal
            else "A classic positional swap: which manager got the bigger upgrade for their roster situation?"
        )

    wk_impact = ""
    if abs(a_wk_delta) >= 2.0 or sa['bye'] or sb['bye']:
        wk_impact = (
            f"{a}: {'+' if a_wk_delta >= 0 else ''}{a_wk_delta} net Wk {eff_wk} Proj ({sb['wk_proj_sum']} in vs {sa['wk_proj_sum']} out) | "
            f"{b}: {'+' if b_wk_delta >= 0 else ''}{b_wk_delta} net Wk {eff_wk} Proj ({sa['wk_proj_sum']} in vs {sb['wk_proj_sum']} out)"
        )

    return {
        'tier': trade_tier,
        'theme': theme,
        'owner_a_why': a_why,
        'owner_b_why': b_why,
        'debate': debate,
        'wk_proj_impact': wk_impact,
        'pre_trade_a_snap': ctx_a.get('pos_snapshot', ''),
        'pre_trade_b_snap': ctx_b.get('pos_snapshot', ''),
        'a_entering_profile': a_rec_str.strip(' ()'),
        'b_entering_profile': b_rec_str.strip(' ()'),
    }


def format_in_depth_trade(tr: dict) -> str:
    """Formats an individual trade into an analytical, point-in-time accurate segment for Act 1."""
    a = tr['owner_a']
    b = tr['owner_b']
    wk = tr.get('week', '?')
    ts_ct = tr.get('timestamp_ct', '')
    ts_lbl = f", {ts_ct}" if ts_ct else ""

    def _fmt_item(p) -> str:
        if not isinstance(p, dict):
            return str(p)
        nm = p.get('name', '?')
        pos = p.get('pos', 'FLEX')
        st = str(p.get('status_at_trade') or '').upper().strip()
        proj = p.get('wk_proj')
        if st == 'ON_BYE':
            st_lbl = f"ON WK {wk} BYE, 0.0 proj"
        elif st in ('IR', 'OUT', 'DOUBTFUL', 'SUSPENSION', 'OUT/INACTIVE'):
            st_lbl = f"{st}, 0.0 proj"
        elif proj is not None and float(proj) > 0:
            st_lbl = f"ACTIVE, Wk {wk} Proj: {round(float(proj), 1)}"
        else:
            st_lbl = "ACTIVE"
        return f"{nm} ({pos} — {st_lbl})"

    a_str = ', '.join([_fmt_item(p) for p in tr['a_sends']])
    b_str = ', '.join([_fmt_item(p) for p in tr['b_sends']])
    an = tr.get('analysis', {})
    tier = an.get('tier', 'Positional Swap')

    out = f"#### 🔄 Trade (Week {wk}{ts_lbl}): {a} <---> {b} [{an.get('theme', 'Positional Swap')}]\n"
    out += f"- **Trade Magnitude:** {tier}\n"
    out += f"- **{a} acquired:** {b_str} (from {b})\n"
    out += f"- **{b} acquired:** {a_str} (from {a})\n"
    if an.get('wk_proj_impact'):
        out += f"- **Immediate Week {wk} Points Impact:** {an['wk_proj_impact']}\n"
    pre_bits = []
    if an.get('pre_trade_a_snap'):
        pre_bits.append(f"{a} pre-trade: {an['pre_trade_a_snap']}")
    if an.get('pre_trade_b_snap'):
        pre_bits.append(f"{b} pre-trade: {an['pre_trade_b_snap']}")
    if pre_bits:
        out += f"- **Point-in-Time Pre-Trade Rosters:** {' || '.join(pre_bits)}\n"
    if tr.get('multi_hop_notes'):
        out += f"- **Multi-Hop Trade Chain:** {'; '.join(tr['multi_hop_notes'])}\n"
    out += f"- **Why {a} made the move:** {an.get('owner_a_why', 'Addressed positional depth.')}\n"
    out += f"- **Why {b} made the move:** {an.get('owner_b_why', 'Acquired roster depth.')}\n"
    out += f"- **Host Debate & Trade Grade:** {an.get('debate', 'Debate who won!')}\n\n"
    return out


def _lookup_missing_espn_players(season: int, player_ids: list, cookies: dict) -> dict:
    """Fallback lookup via ESPN `kona_player_info` for traded players dropped before week-end snapshots."""
    out = {}
    missing = [int(pid) for pid in set(player_ids or []) if pid is not None]
    if not missing:
        return out
    pos_map = {1: 'QB', 2: 'RB', 3: 'WR', 4: 'TE', 5: 'K', 16: 'D/ST'}
    try:
        url = f"https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}/players?view=players_wl"
        hdr = {"x-fantasy-filter": json.dumps({"players": {"filterIds": {"value": missing}, "limit": len(missing) + 5}})}
        r = requests.get(url, cookies=cookies or {}, headers=hdr, timeout=10)
        if r.status_code == 200:
            for pl in r.json() or []:
                pid = pl.get('id')
                if pid is not None:
                    out[int(pid)] = {
                        'id': int(pid),
                        'name': pl.get('fullName', f"Player {pid}"),
                        'pos': pos_map.get(pl.get('defaultPositionId', 0), 'FLEX'),
                        'pro_team_id': pl.get('proTeamId'),
                        'raw_injury': pl.get('injuryStatus', 'ACTIVE'),
                    }
    except Exception:
        pass
    return out


def fetch_league_trades(
    raw_data: dict,
    current_week: int,
    season: int,
    cookies: dict,
    teams: dict,
    trajectories: dict = None,
    entering_week: int = None,
    player_context: dict = None,
    entering_playoff_odds: dict = None,
) -> list:
    """
    Pulls AUTHORITATIVE executed trades from ESPN's `kona_league_communication`
    (`ACTIVITY_TRANSACTIONS`, `messageTypeId == 244`) with point-in-time per-player
    bye/projection/injury resolution, same-week multi-hop lineage tracking, and
    chronological pre-trade roster replay. Falls back to roster-diffing ONLY if the
    activity feed is unreachable.
    """
    cache_path = Path(__file__).resolve().parent / f"trade_history_{season}.json"
    sched_meta = fetch_pro_team_schedule_metadata(season)
    bye_map = sched_meta.get('bye_week_by_pro_team') or {}
    week_end_ms = sched_meta.get('week_end_ms') or {}

    # 1. Primary authoritative source: ESPN kona_league_communication (messageTypeId == 244)
    activity_topics = fetch_espn_activity_trade_topics(str(ESPN_LEAGUE_ID), season, cookies)
    authoritative_trades = parse_espn_activity_trades(
        activity_topics,
        teams,
        week_end_ms=week_end_ms,
        fallback_week=current_week,
    )

    max_target_week = current_week + 1
    all_raw = {current_week: raw_data}

    def _ensure_week_raw(wk: int):
        if wk < 1 or wk in all_raw:
            return
        try:
            all_raw[wk] = fetch_espn_week_data(ESPN_LEAGUE_ID, str(season), wk, ESPN_S2, ESPN_SWID)
        except Exception:
            pass

    def _extract_week_player_index(raw: dict, target_wk: int) -> dict:
        pos_map = {1: 'QB', 2: 'RB', 3: 'WR', 4: 'TE', 5: 'K', 16: 'D/ST'}
        idx = {}
        for t in (raw or {}).get('teams', []):
            for e in t.get('roster', {}).get('entries', []):
                pl = e.get('playerPoolEntry', {}).get('player', {})
                pid = pl.get('id')
                if pid is None:
                    continue
                wk_proj = None
                wk_pts = None
                for s in pl.get('stats', []):
                    if s.get('scoringPeriodId') == target_wk:
                        if s.get('statSourceId') == 1:
                            wk_proj = round(float(s.get('appliedTotal', 0.0) or 0.0), 2)
                        elif s.get('statSourceId') == 0:
                            wk_pts = round(float(s.get('appliedTotal', 0.0) or 0.0), 2)
                idx[int(pid)] = {
                    'id': int(pid),
                    'name': pl.get('fullName', f"Player {pid}"),
                    'pos': pos_map.get(pl.get('defaultPositionId', 0), 'FLEX'),
                    'pro_team_id': pl.get('proTeamId'),
                    'raw_injury': pl.get('injuryStatus', 'ACTIVE'),
                    'slot': e.get('lineupSlotId', 20),
                    'wk_proj': wk_proj,
                    'wk_pts': wk_pts,
                    'entry': e,
                }
        return idx

    cached_trades = []
    if authoritative_trades:
        # Fetch only the weeks touched by trades (plus w-1 pre-trade rosters for recent weeks!)
        needed_weeks = set()
        for tr in authoritative_trades:
            tw = int(tr.get('week') or current_week)
            needed_weeks.add(tw)
            if tw > 1:
                needed_weeks.add(tw - 1)
        for wk in sorted(needed_weeks):
            if wk <= max_target_week:
                _ensure_week_raw(wk)

        week_idx_cache: dict = {}
        global_pmeta: dict = {}
        for wk, raw_w in all_raw.items():
            w_idx = _extract_week_player_index(raw_w, wk)
            week_idx_cache[wk] = w_idx
            for pid, info in w_idx.items():
                if pid not in global_pmeta:
                    global_pmeta[pid] = info

        # Identify any player IDs missing from all fetched weekly rosters (e.g. mid-week drop/add)
        unresolved_pids = []
        for tr in authoritative_trades:
            for side in ('a_sends', 'b_sends'):
                for p in tr.get(side, []):
                    pid = int(p['id'])
                    if pid not in global_pmeta:
                        unresolved_pids.append(pid)
        if unresolved_pids:
            fallback_meta = _lookup_missing_espn_players(season, unresolved_pids, cookies)
            global_pmeta.update(fallback_meta)

        # Enrich every traded player with exact POINT-IN-TIME status for that trade's week!
        for tr in authoritative_trades:
            tw = int(tr.get('week') or current_week)
            idx_curr = week_idx_cache.get(tw) or _extract_week_player_index(all_raw.get(tw), tw)
            idx_prev = week_idx_cache.get(tw - 1) or _extract_week_player_index(all_raw.get(tw - 1), tw)
            for side in ('a_sends', 'b_sends'):
                enriched_side = []
                for p in tr.get(side, []):
                    pid = int(p['id'])
                    mc = idx_curr.get(pid) or {}
                    mp = idx_prev.get(pid) or {}
                    mg = global_pmeta.get(pid) or {}
                    name = mc.get('name') or mp.get('name') or mg.get('name') or f"Player {pid}"
                    pos = mc.get('pos') or mp.get('pos') or mg.get('pos') or 'FLEX'
                    pro_tid = mc.get('pro_team_id') if mc.get('pro_team_id') is not None else (
                        mp.get('pro_team_id') if mp.get('pro_team_id') is not None else mg.get('pro_team_id')
                    )
                    on_bye = bool(pro_tid is not None and bye_map.get(int(pro_tid)) == tw)
                    wk_proj = mc.get('wk_proj')
                    wk_pts = mc.get('wk_pts')
                    raw_inj = mc.get('raw_injury') or mp.get('raw_injury') or mg.get('raw_injury') or 'ACTIVE'
                    prev_slot = mp.get('slot')
                    pit_status = resolve_point_in_time_player_status(
                        on_bye=on_bye,
                        wk_proj=wk_proj,
                        wk_pts=wk_pts,
                        raw_injury=raw_inj,
                        prev_slot=prev_slot,
                    )
                    enriched_side.append({
                        'id': pid,
                        'name': name,
                        'pos': pos,
                        'pro_team_id': pro_tid,
                        'on_bye': on_bye,
                        'wk_proj': wk_proj if wk_proj is not None else (0.0 if on_bye else None),
                        'status_at_trade': pit_status,
                        'injury': pit_status,
                    })
                tr[side] = enriched_side

        annotate_same_week_multi_hop_chains(authoritative_trades)
        cached_trades = authoritative_trades
        try:
            with open(cache_path, 'w') as cf:
                json.dump(
                    {'season': season, 'schema_version': 2, 'source': 'espn_activity_244', 'trades': cached_trades},
                    cf,
                    indent=2,
                )
        except Exception:
            pass
    else:
        # Fallback ONLY if ESPN activity feed failed/returned empty: load cache or roster-diff
        cached_weeks = set()
        if cache_path.exists():
            try:
                with open(cache_path, 'r') as cf:
                    data = json.load(cf)
                    cached_trades = data.get('trades', [])
                    for tr in cached_trades:
                        cached_weeks.add(tr.get('week', 0))
            except Exception:
                cached_trades = []
                cached_weeks = set()

        needs_scan = any(w not in cached_weeks for w in range(2, max_target_week + 1))
        if needs_scan or not cached_trades:
            for w in range(1, max_target_week + 1):
                _ensure_week_raw(w)

            def get_roster_dict(raw):
                rosters = {}
                player_info = {}
                for t in (raw or {}).get('teams', []):
                    tid = t['id']
                    rosters[tid] = {}
                    for e in t.get('roster', {}).get('entries', []):
                        p = e.get('playerPoolEntry', {}).get('player', {})
                        pid = p.get('id')
                        pos_id = p.get('defaultPositionId', 0)
                        pos_name = {1: 'QB', 2: 'RB', 3: 'WR', 4: 'TE', 5: 'K', 16: 'D/ST'}.get(pos_id, 'FLEX')
                        name = p.get('fullName', f"Player {pid}")
                        injury = p.get('injuryStatus', 'ACTIVE')
                        rosters[tid][pid] = name
                        player_info[pid] = {'id': pid, 'name': name, 'pos': pos_name, 'injury': injury}
                return rosters, player_info

            discovered_trades = []
            for w in range(2, max(all_raw.keys()) + 1):
                if w not in all_raw or (w - 1) not in all_raw:
                    continue
                r_prev, info_prev = get_roster_dict(all_raw[w - 1])
                r_curr, _ = get_roster_dict(all_raw[w])
                all_tids = list(r_curr.keys())
                for i in range(len(all_tids)):
                    for j in range(i + 1, len(all_tids)):
                        t1, t2 = all_tids[i], all_tids[j]
                        t1_sends = [info_prev.get(pid, {'name': name, 'pos': 'FLEX', 'injury': 'ACTIVE'}) for pid, name in r_prev[t1].items() if pid in r_curr[t2]]
                        t2_sends = [info_prev.get(pid, {'name': name, 'pos': 'FLEX', 'injury': 'ACTIVE'}) for pid, name in r_prev[t2].items() if pid in r_curr[t1]]
                        if t1_sends and t2_sends:
                            discovered_trades.append({
                                'week': w,
                                'team_a_id': t1,
                                'team_b_id': t2,
                                'owner_a': teams.get(t1, {}).get('owner', f"Team {t1}"),
                                'owner_b': teams.get(t2, {}).get('owner', f"Team {t2}"),
                                'a_sends': t1_sends,
                                'b_sends': t2_sends,
                                'source': 'roster_diff_fallback',
                            })
            if discovered_trades:
                cached_trades = discovered_trades

    # 2. Chronological Pre-Trade Roster Replay per week + Strategic Motive Analysis!
    trades_by_wk: dict = {}
    for tr in cached_trades:
        trades_by_wk.setdefault(int(tr.get('week') or current_week), []).append(tr)

    # Index global entry templates by player_id so mid-week traded players can move cleanly in replay
    entry_by_pid: dict = {}
    for _rw in all_raw.values():
        for t in (_rw or {}).get('teams', []):
            for e in t.get('roster', {}).get('entries', []):
                pid = e.get('playerPoolEntry', {}).get('player', {}).get('id')
                if pid is not None and int(pid) not in entry_by_pid:
                    entry_by_pid[int(pid)] = e

    for wk, wk_trades in sorted(trades_by_wk.items()):
        wk_trades.sort(key=lambda x: (int(x.get('timestamp_ms') or 0), str(x.get('topic_id') or '')))
        pre_raw = all_raw.get(wk - 1) if wk > 1 else None
        curr_raw = all_raw.get(wk) or raw_data

        # Build mutable per-team roster map (`tid -> {pid: entry}`) seeded from end of Week w-1
        sim_rosters: dict = {}
        if pre_raw:
            for t in pre_raw.get('teams', []):
                tid = int(t['id'])
                sim_rosters[tid] = {}
                for e in t.get('roster', {}).get('entries', []):
                    pid = e.get('playerPoolEntry', {}).get('player', {}).get('id')
                    if pid is not None:
                        sim_rosters[tid][int(pid)] = e

        for tr in wk_trades:
            ta = tr.get('team_a_id')
            tb = tr.get('team_b_id')
            if ta is None or tb is None:
                for tid, t_info in (teams or {}).items():
                    if ta is None and t_info.get('owner') == tr.get('owner_a'):
                        ta = tid
                    if tb is None and t_info.get('owner') == tr.get('owner_b'):
                        tb = tid

            pre_entries_a = list(sim_rosters[int(ta)].values()) if (ta is not None and int(ta) in sim_rosters) else None
            pre_entries_b = list(sim_rosters[int(tb)].values()) if (tb is not None and int(tb) in sim_rosters) else None

            pre_ctx_a = _summarize_pretrade_roster_context(
                tr['owner_a'], tr['a_sends'], tr['b_sends'],
                pre_raw, curr_raw, teams, player_context, wk,
                bye_week_by_pro_team=bye_map,
                pre_trade_entries=pre_entries_a,
            )
            pre_ctx_b = _summarize_pretrade_roster_context(
                tr['owner_b'], tr['b_sends'], tr['a_sends'],
                pre_raw, curr_raw, teams, player_context, wk,
                bye_week_by_pro_team=bye_map,
                pre_trade_entries=pre_entries_b,
            )

            tr['analysis'] = analyze_trade_strategic_motives(
                tr,
                teams,
                trajectories,
                entering_week=entering_week,
                raw_data=curr_raw,
                player_context=player_context,
                week_num=wk,
                entering_playoff_odds=entering_playoff_odds if wk in (current_week, current_week + 1) else None,
                pre_trade_ctx_a=pre_ctx_a,
                pre_trade_ctx_b=pre_ctx_b,
                bye_week_by_pro_team=bye_map,
            )

            # Advance sequential simulated rosters so subsequent same-week trades see exact updated rosters!
            if ta is not None and tb is not None and int(ta) in sim_rosters and int(tb) in sim_rosters:
                ita, itb = int(ta), int(tb)
                for p in tr.get('a_sends', []):
                    pid = p.get('id') if isinstance(p, dict) else None
                    if pid is not None:
                        ent = sim_rosters[ita].pop(int(pid), None) or entry_by_pid.get(int(pid))
                        if ent is not None:
                            sim_rosters[itb][int(pid)] = ent
                for p in tr.get('b_sends', []):
                    pid = p.get('id') if isinstance(p, dict) else None
                    if pid is not None:
                        ent = sim_rosters[itb].pop(int(pid), None) or entry_by_pid.get(int(pid))
                        if ent is not None:
                            sim_rosters[ita][int(pid)] = ent

    return cached_trades

def fetch_recent_roster_moves(raw_data: dict, current_week: int, season: int, cookies: dict, teams: dict) -> list:
    """Fetches notable recent waiver and free agent moves for skill positions, strictly filtering out kickers, D/ST, and minor churn."""
    tx_url = f'https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}/segments/0/leagues/{ESPN_LEAGUE_ID}?view=mTransactions2'
    moves = []
    try:
        r = requests.get(tx_url, cookies=cookies, timeout=5)
        if r.status_code != 200:
            return []
        data = r.json()
        
        pinfo = {}
        for t in raw_data.get('teams', []):
            for entry in t.get('roster', {}).get('entries', []):
                pl = entry.get('playerPoolEntry', {}).get('player', {})
                pid = pl.get('id')
                if pid:
                    pos_id = pl.get('defaultPositionId', 0)
                    pos_name = {1: 'QB', 2: 'RB', 3: 'WR', 4: 'TE', 5: 'K', 16: 'D/ST'}.get(pos_id, 'FLEX')
                    pinfo[pid] = {
                        'name': pl.get('fullName', f"Player {pid}"),
                        'pos': pos_name,
                        'pos_id': pos_id
                    }

        for t in data.get('transactions', []):
            status = t.get('status')
            if status != 'EXECUTED':
                continue  # STRICT RULE: Never process pending waiver bids or unexecuted moves!
            for it in t.get('items', []):
                it_type = it.get('type')
                pid = it.get('playerId')
                info = pinfo.get(pid)
                if not info:
                    try:
                        ar = requests.get(f"https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/athletes/{pid}", timeout=1).json()
                        pos_abbr = ar.get('position', {}).get('abbreviation', 'FLEX')
                        info = {'name': ar.get('fullName', f"Player {pid}"), 'pos': pos_abbr, 'pos_id': 0}
                        pinfo[pid] = info
                    except Exception:
                        info = {'name': f"Player {pid}", 'pos': 'FLEX', 'pos_id': 0}
                
                pname = info['name']
                pos = info['pos']
                pos_id = info['pos_id']
                
                # STRICT FILTER: Exclude Kickers, D/ST, and minor special teams churn
                if pos in ['PK', 'K', 'DEF', 'DST', 'D/ST'] or pos_id in [5, 16] or 'D/ST' in pname or pid < 0:
                    continue
                    
                from_id = it.get('fromTeamId')
                to_id = it.get('toTeamId')
                
                if it_type == 'DROP' and from_id in teams:
                    owner = teams[from_id]['owner']
                    move_str = f"✂️ **{owner}** cut **{pname}** ({pos})"
                    if move_str not in moves:
                        moves.append(move_str)
                elif it_type == 'ADD' and to_id in teams:
                    owner = teams[to_id]['owner']
                    move_str = f"⚡ **{owner}** signed **{pname}** ({pos})"
                    if move_str not in moves:
                        moves.append(move_str)
    except Exception:
        pass
    return moves

def build_previous_weeks_chronicle(raw_data: dict, current_week: int, teams: dict) -> str:
    """Builds a rich, concise narrative digest of all completed previous weeks."""
    weeks_data = {}
    for g in sorted(raw_data.get('schedule', []), key=lambda x: x.get('matchupPeriodId', 0)):
        wk = g.get('matchupPeriodId')
        if wk < current_week:
            if wk not in weeks_data: weeks_data[wk] = []
            a_id = g.get('away', {}).get('teamId')
            h_id = g.get('home', {}).get('teamId')
            a_pts = float(g.get('away', {}).get('totalPoints', 0.0) or g.get('away', {}).get('totalPointsLive', 0.0) or 0.0)
            h_pts = float(g.get('home', {}).get('totalPoints', 0.0) or g.get('home', {}).get('totalPointsLive', 0.0) or 0.0)
            if a_id and h_id:
                a_owner = teams.get(a_id, {}).get('owner', 'Unknown')
                h_owner = teams.get(h_id, {}).get('owner', 'Unknown')
                w_owner = a_owner if a_pts > h_pts else h_owner
                l_owner = h_owner if a_pts > h_pts else a_owner
                w_pts = max(a_pts, h_pts)
                l_pts = min(a_pts, h_pts)
                weeks_data[wk].append({
                    'winner': w_owner, 'loser': l_owner,
                    'w_pts': w_pts, 'l_pts': l_pts,
                    'margin': round(w_pts - l_pts, 2)
                })

    week_themes = {
        1: "Week 1: Opening Blitz & Overreactions. Shawn Lukose dropped 153.8 to lead the league; Saagar survived Abe in a 126-120 barnburner.",
        2: "Week 2: Blowouts & Beatdowns. Tommy Ehrlich exploded for 143.8 to crush Nael; Dino Davros edged Daniel by 0.54 points (79.1 to 78.5) to send Daniel to 0-2.",
        3: "Week 3: Turning Tides. Sydney Miller stunned Shawn Lukose (129.8 to 113.5); Daniel got off the schneid with a 1.0-point escape over Abe (84.8 to 83.8).",
        4: "Week 4: The Separation & Injury Shocks. Saagar and Samran both improved to 4-0; Saquon Barkley (hamstring) and Rashee Rice (knee) suffered brutal in-game injuries; Nael and Daniel both won their second straight.",
        5: "Week 5: Mid-Quarter Reckoning & Blockbuster Trades. Samran remained the sole undefeated at 5-0; Daniel upset previously unbeaten Saagar (93.2 to 69.5); Shawn U blew out Blake (125.7 to 57.0); rej dropped 125.1 but lost an agonizing 3.9-pt duel to Samran; blockbuster trades reshaped rosters."
    }

    md = f"## 📜 SEASON CHRONICLE & PREVIOUS WEEKS DIGEST (WEEKS 1 TO {current_week - 1})\n"
    md += "*Use this background context to maintain ongoing storyline continuity. Reference past games naturally rather than reciting long history bios.*\n\n"
    
    for wk, games in weeks_data.items():
        if wk in week_themes:
            theme = week_themes[wk]
        elif games:
            top_g = max(games, key=lambda x: x['w_pts'])
            closest_g = min(games, key=lambda x: x['margin'])
            blowout_g = max(games, key=lambda x: x['margin'])
            theme = (
                f"Week {wk}: {top_g['winner']} led the league with {top_g['w_pts']:.1f} pts; "
                f"{closest_g['winner']} edged {closest_g['loser']} by {closest_g['margin']:.2f} pts ({closest_g['w_pts']:.1f}-{closest_g['l_pts']:.1f}); "
                f"{blowout_g['winner']} routed {blowout_g['loser']} by {blowout_g['margin']:.1f} pts."
            )
        else:
            theme = f"Week {wk} Action"
        md += f"### 🏈 WEEK {wk} RECAP ({theme})\n"
        for g in games:
            md += f"- **{g['winner']}** defeated **{g['loser']}** ({g['w_pts']:.1f} to {g['l_pts']:.1f}, Margin: {g['margin']:.2f})\n"
        md += "\n"
        
    return md

def build_completed_matchup_h2h_tidbit(w_owner: str, l_owner: str, h2h_through_week: dict, current_season: int, current_week: int) -> str:
    """Builds a punchy historical H2H & rivalry tidbit for a just-completed matchup in Act 2."""
    w_std = standardize_name(w_owner)
    l_std = standardize_name(l_owner)
    pair = tuple(sorted([w_std, l_std]))
    history = sorted(h2h_through_week.get(pair, []), key=lambda x: (x['year'], x['week']))
    if not history:
        return f"**📜 All-Time Series Tidbit:** First-ever BFL meeting between {w_std} and {l_std} ({w_std} now leads 1-0)."

    w_wins = sum(1 for g in history if g['winner'] == w_std)
    l_wins = sum(1 for g in history if g['winner'] == l_std)
    total = len(history)
    champ_playoffs = [g for g in history if g.get('is_champ_playoff')]

    # Calculate active winning streak (including this week's game)
    streak_winner = None
    streak_len = 0
    for g in reversed(history):
        if streak_winner is None:
            streak_winner = g['winner']
            streak_len = 1
        elif g['winner'] == streak_winner:
            streak_len += 1
        else:
            break

    first_yr = min(g['year'] for g in history)
    since_lbl = f"first met in {first_yr}" if first_yr == current_season else f"since {first_yr}"
    if w_wins > l_wins:
        series_str = f"{w_std} now leads the all-time series **{w_wins}-{l_wins}** ({total} meetings, {since_lbl})"
    elif l_wins > w_wins:
        series_str = f"{l_std} still leads the all-time series **{l_wins}-{w_wins}** despite {w_std}'s win ({total} meetings, {since_lbl})"
    else:
        series_str = f"{w_std}'s victory knots their all-time series at **{w_wins}-{l_wins}** ({total} meetings, {since_lbl})"

    notes = []
    # Check Super Bowl history
    sb_list = [sb for sb in BFL_CHAMPIONSHIPS if {sb['champ'], sb['runner_up']} == {w_std, l_std}]
    if sb_list:
        sb = sb_list[-1]
        notes.append(f"🏆 **Super Bowl History:** Previously met in the {sb['year']} BFL Championship (won by {sb['champ']}, {sb['score']})")

    # Check if they played earlier this same season
    earlier_this_yr = [g for g in history if g['year'] == current_season and g['week'] < current_week]
    if earlier_this_yr:
        eg = earlier_this_yr[-1]
        if eg['winner'] == w_std:
            notes.append(f"🧹 **Season Sweep!** {w_std} also won their Week {eg['week']} clash (+{eg['margin']:.2f} pts) to complete the {current_season} regular-season sweep")
        else:
            notes.append(f"🔁 **Season Split:** {w_std} avenges their Week {eg['week']} loss to {l_std} (+{eg['margin']:.2f} pts), splitting the {current_season} season series 1-1")
    elif len(history) >= 2:
        prev_g = history[-2]
        prev_hi = max(prev_g['score_a'], prev_g['score_b'])
        prev_lo = min(prev_g['score_a'], prev_g['score_b'])
        prev_stage = " in the Championship Playoffs" if prev_g.get('is_champ_playoff') else ""
        notes.append(f"Previous meeting: {prev_g['winner']} won in {prev_g['year']} Week {prev_g['week']}{prev_stage} ({prev_hi:.1f}-{prev_lo:.1f})")

    if streak_len >= 3:
        notes.append(f"🔥 {streak_winner} has now won **{streak_len} straight** in this head-to-head rivalry")
    elif champ_playoffs:
        w_pw = sum(1 for g in champ_playoffs if g['winner'] == w_std)
        l_pw = sum(1 for g in champ_playoffs if g['winner'] == l_std)
        notes.append(f"Playoff H2H: {w_std} {w_pw}-{l_pw} {l_std}")

    notes_str = " | " + " | ".join(notes) if notes else ""
    return f"**📜 All-Time Rivalry Context:** {series_str}{notes_str}."

def build_upcoming_matchup_h2h_tidbit(a_owner: str, h_owner: str, h2h_through_week: dict, current_season: int) -> str:
    """Builds a concise historical H2H & rematch note for an upcoming Act 3 preview matchup."""
    a_std = standardize_name(a_owner)
    h_std = standardize_name(h_owner)
    pair = tuple(sorted([a_std, h_std]))
    history = sorted(h2h_through_week.get(pair, []), key=lambda x: (x['year'], x['week']))
    if not history:
        return "First-ever meeting in BFL history (0-0)"

    a_wins = sum(1 for g in history if g['winner'] == a_std)
    h_wins = sum(1 for g in history if g['winner'] == h_std)
    total = len(history)
    last_g = history[-1]
    lg_hi = max(last_g['score_a'], last_g['score_b'])
    lg_lo = min(last_g['score_a'], last_g['score_b'])
    lg_stage = " Playoff" if last_g.get('is_champ_playoff') else ""

    if a_wins > h_wins:
        rec_str = f"{a_std} leads {a_wins}-{h_wins}"
    elif h_wins > a_wins:
        rec_str = f"{h_std} leads {h_wins}-{a_wins}"
    else:
        rec_str = f"Series tied {a_wins}-{h_wins}"

    # Check if in-season rematch
    in_season = [g for g in history if g['year'] == current_season]
    sb_list = [sb for sb in BFL_CHAMPIONSHIPS if {sb['champ'], sb['runner_up']} == {a_std, h_std}]

    if in_season:
        ig = in_season[-1]
        rev = h_std if ig['winner'] == a_std else a_std
        hook = f"🔁 **In-Season Rematch** ({ig['winner']} won Week {ig['week']} `{max(ig['score_a'], ig['score_b']):.1f}-{min(ig['score_a'], ig['score_b']):.1f}`; {rev} seeks revenge)"
    elif sb_list:
        sb = sb_list[-1]
        hook = f"🏆 **{sb['year']} Super Bowl Rematch** ({sb['champ']} won title {sb['score']}; last met {last_g['year']} Wk {last_g['week']}{lg_stage}: {last_g['winner']} +{last_g['margin']:.2f})"
    else:
        hook = f"Last met {last_g['year']} Wk {last_g['week']}{lg_stage}: {last_g['winner']} won `{lg_hi:.1f}-{lg_lo:.1f}` (+{last_g['margin']:.2f} pts)"

    return f"**18-Yr H2H:** {rec_str} ({total} games) — {hook}"


def extract_live_desk_by_matchup(season: int, week_num: int, matchups: list) -> tuple:
    """
    Returns (per_matchup_dict, full_markdown_section) where per_matchup_dict maps
    tuple(sorted([owner_a, owner_b])) -> list of bullet strings for that matchup.
    """
    state_dir = Path(__file__).resolve().parent / "live_state"
    state_file = state_dir / f"state_{season}_week_{week_num}.json"
    log_file = state_dir / f"alerts_log_{season}_week_{week_num}.jsonl"

    per_matchup = {}
    bullets = []

    if not state_file.exists() and not log_file.exists():
        return per_matchup, ""

    if state_file.exists():
        try:
            with open(state_file, "r") as sf:
                live_st = json.load(sf)

            final_by_pair = {}
            for m in matchups:
                a_own = m['away']['owner']
                h_own = m['home']['owner']
                final_by_pair[(a_own, h_own)] = m

            for mid, st_m in live_st.items():
                a_own = st_m.get('away_owner', '')
                h_own = st_m.get('home_owner', '')
                fin = final_by_pair.get((a_own, h_own))
                if not fin or not isinstance(fin.get('winner'), dict):
                    continue

                pair_key = tuple(sorted([a_own, h_own]))
                per_matchup.setdefault(pair_key, [])

                fin_winner = fin['winner']['owner']
                fin_loser = fin['loser']['owner']
                fin_w_pts = max(fin['away_score'], fin['home_score'])
                fin_l_pts = min(fin['away_score'], fin['home_score'])
                fin_margin = fin['margin']

                snf_a_score = float(st_m.get('away_score', 0.0))
                snf_h_score = float(st_m.get('home_score', 0.0))
                snf_a_prob = float(st_m.get('away_prob', 0.5))
                snf_h_prob = float(st_m.get('home_prob', 0.5))

                snf_leader = a_own if snf_a_score > snf_h_score else (h_own if snf_h_score > snf_a_score else 'TIED')
                win_was_away = (fin_winner == a_own)
                winner_snf_score = snf_a_score if win_was_away else snf_h_score
                loser_snf_score = snf_h_score if win_was_away else snf_a_score
                winner_snf_prob = (snf_a_prob if win_was_away else snf_h_prob) * 100.0

                w_side_key = 'away_starters' if win_was_away else 'home_starters'
                mnf_heroes = [
                    s['name'] for s in st_m.get(w_side_key, [])
                    if s.get('game_status') == 'PRE' or float(s.get('pct_remaining', 0.0)) >= 0.9
                ]
                mnf_hero_str = f" behind MNF heroics from **{', '.join(mnf_heroes)}**" if mnf_heroes else " on Monday Night Football"

                if snf_leader != 'TIED' and snf_leader != fin_winner and loser_snf_score > winner_snf_score:
                    deficit = round(loser_snf_score - winner_snf_score, 2)
                    mnf_pts_added = round(fin_w_pts - winner_snf_score, 2)
                    if winner_snf_prob <= 15.0:
                        b_str = f"- 🚨 **MONDAY NIGHT MIRACLE ON `#live-game-desk`:** **{fin_winner}** entered Monday Night Football trailing **{fin_loser}** `{winner_snf_score:.2f}` to `{loser_snf_score:.2f}` (a `{deficit:.2f}`-point deficit with just a **`{winner_snf_prob:.1f}%` win probability** on the Sunday Night Miracle Board!). {fin_winner} erupted for **`+{mnf_pts_added:.2f}` points**{mnf_hero_str} to pull off a stunning `{fin_w_pts:.2f}` to `{fin_l_pts:.2f}` comeback victory (Margin: `{fin_margin:.2f}` pts)!"
                    else:
                        b_str = f"- 🔄 **MONDAY NIGHT OVERTHROW ON `#live-game-desk`:** **{fin_winner}** trailed **{fin_loser}** `{winner_snf_score:.2f}` to `{loser_snf_score:.2f}` entering MNF (`{winner_snf_prob:.1f}%` MNF win odds), then poured in `+{mnf_pts_added:.2f}` pts{mnf_hero_str} to overtake {fin_loser} `{fin_w_pts:.2f}` to `{fin_l_pts:.2f}`!"
                    bullets.append(b_str)
                    per_matchup[pair_key].append(b_str)
                elif fin_margin <= 2.5 and st_m.get('last_alert_time', 0) > 0:
                    b_str = f"- ⚡ **LATE-GAME NAIL-BITER & LEAD CHANGE (`#live-game-desk`):** **{fin_winner}** pulled off a jaw-dropping late rally to edge **{fin_loser}** `{fin_w_pts:.2f}` to `{fin_l_pts:.2f}` (Margin: **`{fin_margin:.2f}` pts**), capped by a late probability shockwave and lead overtake on the Live Game Desk!"
                    bullets.append(b_str)
                    per_matchup[pair_key].append(b_str)

                for nuc_name in st_m.get('nuclear_alerted', []):
                    b_str = f"- ☢️ **LIVE DESK NUCLEAR ERUPTION:** **{nuc_name}** triggered the `#live-game-desk` Nuclear Player Siren during `{a_own} vs {h_own}`!"
                    bullets.append(b_str)
                    per_matchup[pair_key].append(b_str)
        except Exception:
            pass

    if log_file.exists():
        try:
            match_id_to_pair = {}
            if state_file.exists():
                with open(state_file, "r") as sf:
                    st_map = json.load(sf)
                    for mid, st_m in st_map.items():
                        ao = st_m.get("away_owner", "")
                        ho = st_m.get("home_owner", "")
                        if ao and ho:
                            match_id_to_pair[str(mid)] = tuple(sorted([ao, ho]))

            with open(log_file, "r") as lf:
                for line in lf:
                    if not line.strip():
                        continue
                    ev = json.loads(line)
                    if ev.get("status") == "FIRED" and ev.get("event_type") in ["SHOCKWAVE", "LEAD_CHANGE"]:
                        cat = ev.get("catalyst", "")
                        # Filter out legacy false D/ST +10.0 kickoff bonus alerts so the podcast never hypes kickoff points
                        if "D/ST" in cat and "+10.0 pts" in cat and "now at `10.0`" in cat:
                            continue
                        ts_raw = ev.get("timestamp", "")
                        ts_label = ts_raw
                        try:
                            from datetime import datetime
                            dt_ev = datetime.fromisoformat(ts_raw)
                            ts_label = dt_ev.strftime("%a %m/%d %I:%M %p CT")
                        except Exception:
                            pass
                        cat = ev.get("catalyst", "")
                        flip_tag = " **[LEAD FLIPPED!]**" if ev.get("lead_flipped") else ""
                        if ev.get("event_type") == "SHOCKWAVE":
                            b_str = f"- 📡 **[{ts_label}] LIVE DESK SHOCKWAVE ({ev.get('swing_pct', '')}% Win-Prob Swing):** {ev.get('matchup')} (Score at alert: `{ev.get('away_score')}` to `{ev.get('home_score')}`){flip_tag} — {cat}".strip()
                        else:
                            b_str = f"- 🔄 **[{ts_label}] LIVE DESK LEAD CHANGE:** **{ev.get('new_leader')}** overtook **{ev.get('prev_leader')}** (Margin: `{ev.get('margin')}` pts, Score: `{ev.get('away_score')}` to `{ev.get('home_score')}`) — {cat}".strip()
                        bullets.append(b_str)
                        pk = match_id_to_pair.get(str(ev.get("match_id", "")))
                        if pk:
                            per_matchup.setdefault(pk, []).append(b_str)
        except Exception:
            pass

    if not bullets:
        return per_matchup, ""

    out = "\n## ⚡ LIVE GAME DESK: IN-GAME WIN PROBABILITY SWINGS & MNF MIRACLES\n"
    out += "*These real-time odds swings, 4th-quarter rallies, and Monday Night Football comebacks lit up the `#live-game-desk` channel this week with exact Central Time timestamps. Weave this drama directly into your matchup breakdowns:*\n"
    out += "\n".join(bullets) + "\n"
    return per_matchup, out


def format_contextual_discord_entry(d: dict, w_owner: str = None, l_owner: str = None, w_pts: float = None, l_pts: float = None) -> str:
    """
    Formats a single harvested Discord message with full timestamp, NFL game-slate window,
    channel name, reply chain context, and automatic anti-misinterpretation notes for NotebookLM.
    """
    ts_str = d.get("timestamp_str", "")
    slate = d.get("slate_window", "")
    chan = d.get("channel_name", "#trash-talk")
    speaker = d.get("speaker", "Unknown")
    text = d.get("text", "")
    reply_owner = d.get("reply_to_owner")
    reply_text = d.get("reply_to_text")
    bot_ctx = d.get("bot_context")

    reply_str = ""
    if reply_owner and reply_text:
        reply_str = f" (Replying to {reply_owner}'s message: \"{reply_text}\")"
    elif reply_text:
        reply_str = f" (Replying to: \"{reply_text}\")"

    notes = []
    if bot_ctx:
        notes.append(f"Trigger Context: {bot_ctx}")

    # Temporal guardrails so the podcast NEVER confuses pre-game banter with Sunday in-game reactions
    if any(k in slate for k in ["Tue/Wed", "Thursday Pre-TNF", "Fri/Sat"]):
        notes.append(
            f"📌 Pre-Sunday Timing Note: {speaker} posted this during '{slate}' ({ts_str}) BEFORE Sunday's games kicked off—do NOT describe this as a live Sunday reaction!"
        )
    elif "Thursday Night Football" in slate:
        notes.append(
            f"📌 TNF Timing Note: Posted live during Thursday Night Football ({ts_str}), before Sunday's main slate."
        )

    # Outcome & Reverse-Jinx guardrails when inside a specific matchup
    low_text = text.lower()
    doom_phrases = [
        "season over", "is over", "rest easy", "cooked", "i'm done", "im done",
        "we're done", "i lost", "gonna lose", "good night", "bid you all",
        "white flag", "it was a good run"
    ]
    if w_owner and l_owner and w_pts is not None and l_pts is not None:
        pk = tuple(sorted([w_owner, l_owner]))
        attr_reason = (d.get("attribution_notes") or {}).get(pk, "")
        if attr_reason and not attr_reason.endswith("matchup comment") and not attr_reason.endswith("own matchup"):
            notes.append(f"📌 Context: {attr_reason}")

        if speaker == w_owner and any(p in low_text for p in doom_phrases) and "Post-MNF" not in slate:
            notes.append(
                f"📌 Mid-Game Reverse-Jinx / Plot Twist: {w_owner} posted this at {ts_str} ({slate}) while sweating/trailing mid-matchup—BEFORE rallying to WIN {w_pts} to {l_pts} over {l_owner}!"
            )
        elif speaker == w_owner and "Post-MNF" in slate:
            if any(k in low_text for k in ["wild card", "5-3", "division", "standings", "playoff"]):
                notes.append(
                    f"📌 Post-MNF Standings & Wild Card Reaction: {w_owner} (who defeated {l_owner}, {w_pts} to {l_pts}) reacting to the league-wide playoff and Wild Card standings after MNF."
                )
            else:
                notes.append(
                    f"📌 Post-MNF Reaction ({w_owner} def. {l_owner}, {w_pts} to {l_pts})."
                )
        elif speaker == l_owner and ("Sunday" in slate or "Monday" in slate):
            notes.append(
                f"📌 Matchup Outcome Context: {l_owner} posted this during {slate} ({ts_str}); {l_owner} ultimately LOST this matchup to {w_owner}, {w_pts} to {l_pts}."
            )
        elif speaker not in (w_owner, l_owner):
            notes.append(
                f"📌 Third-Party League Reaction during {slate} ({ts_str}) on the {w_owner} ({w_pts}) vs. {l_owner} ({l_pts}) matchup."
            )
    else:
        t_pairs = d.get("target_pairs") or []
        if t_pairs:
            pair_labels = [f"{p[0]} vs. {p[1]}" for p in t_pairs if p]
            if pair_labels:
                notes.append(f"📌 Matchup Topic: {', '.join(pair_labels)}")

    note_suffix = f"\n  *[{'; '.join(notes)}]*" if notes else ""
    return f"- 💬 **[{ts_str} | {slate} | {chan}] {speaker}{reply_str}:** \"{text}\"{note_suffix}"


def build_live_game_desk_recap_section(season: int, week_num: int, matchups: list) -> str:
    _, out = extract_live_desk_by_matchup(season, week_num, matchups)
    return out


def build_bfl_legacy_stakes_profiles(
    season: int,
    week_num: int,
    playoff_odds: dict,
    seed_map: dict,
    db_path: Path = None,
    hub_data_path: Path = None,
    current_season_stats: dict = None,
    entering_playoff_odds: dict = None,
) -> tuple:
    """
    Mines the 18-year BFL SQLite database (`live_state/bfl_history.db`), `BFL_CHAMPIONSHIPS`,
    and weekly Playoff Odds trend series (`web_hub/hub_data.json`) to build rich, verified
    **Legacy & Emotional Stakes** profiles for every manager and every H2H playoff rivalry:
      - First-ever title chases & exact Super Bowl heartbreak scars (naming who beat them!)
      - History-making ring milestones (tying/breaking Lukose's all-time 4-ring record)
      - First-ever playoff berth watches & multi-year playoff / playoff-win droughts
      - Elusive first-ever Division Title chases (e.g. DTM's 0 division crowns in 16 seasons)
      - Recent 3-season emotional arcs (`season-3` -> `season-1`)
      - In-season playoff-odds rollercoasters (late-season collapse vs. miracle surge)
      - All-time Head-to-Head playoff elimination history between any two opponents
    Returns `(owner_legacy_map, playoff_h2h_map, act3_legacy_markdown)`.
    """
    import sqlite3

    base_dir = Path(__file__).resolve().parent
    eff_db = db_path or (base_dir / "live_state" / "bfl_history.db")
    eff_hub = hub_data_path or (base_dir / "web_hub" / "hub_data.json")
    owner_legacy: dict = {}
    playoff_h2h: dict = {}

    if not eff_db.exists() or eff_db.stat().st_size == 0:
        return owner_legacy, playoff_h2h, ""

    # Pre-index Super Bowl losses from BFL_CHAMPIONSHIPS so every Runner-Up scar names the rival who beat them!
    sb_losses_by_owner: dict = {}
    sb_wins_by_owner: dict = {}
    for sb in BFL_CHAMPIONSHIPS:
        c_own = sb.get("champ", "")
        r_own = sb.get("runner_up", "")
        yr_sb = sb.get("year")
        sc_sb = sb.get("score", "")
        mg_sb = sb.get("margin", "")
        if r_own:
            sb_losses_by_owner.setdefault(r_own, []).append((yr_sb, c_own, sc_sb, mg_sb))
        if c_own:
            sb_wins_by_owner.setdefault(c_own, []).append((yr_sb, r_own, sc_sb, mg_sb))

    # Optional weekly playoff-odds rollercoaster series from hub_data.json
    po_series_by_owner: dict = {}
    if eff_hub.exists():
        try:
            with open(eff_hub, "r", encoding="utf-8") as hf:
                hub_obj = json.load(hf)
            trends_obj = (hub_obj.get("analytics", {}) or {}).get("trends") or hub_obj.get("trends") or {}
            for o_nm, s_obj in (trends_obj.get("series", {}) or {}).items():
                po_vals = s_obj.get("po") or []
                if po_vals:
                    po_series_by_owner[o_nm] = [float(v) for v in po_vals]
        except Exception:
            pass

    try:
        conn = sqlite3.connect(str(eff_db))
        cur = conn.cursor()

        # Max championships record in BFL history
        max_rings = 4
        try:
            mr_row = cur.execute(
                "SELECT MAX(cnt) FROM (SELECT owner, SUM(won_championship) AS cnt FROM team_seasons WHERE season < ? GROUP BY owner)",
                (season,),
            ).fetchone()
            if mr_row and mr_row[0]:
                max_rings = max(max_rings, int(mr_row[0]))
        except Exception:
            pass

        # All-time H2H Playoff meetings + recent H2H game sequences (for active streaks / hex-snaps!)
        po_rows = cur.execute(
            "SELECT season, week, owner, opp_owner, score, opp_score, win FROM games WHERE is_playoffs = 1 AND season < ? ORDER BY season, week",
            (season,),
        ).fetchall()
        for s_yr, wk_p, own, opp, sc, osc, win in po_rows:
            if own < opp:
                k = (own, opp)
                w_nm = own if int(win) == 1 else opp
                l_nm = opp if int(win) == 1 else own
                playoff_h2h.setdefault(k, []).append({
                    "season": int(s_yr),
                    "week": int(wk_p),
                    "winner": w_nm,
                    "loser": l_nm,
                    "hi": round(max(float(sc), float(osc)), 2),
                    "lo": round(min(float(sc), float(osc)), 2),
                })

        # Prior H2H sequences (strictly BEFORE current season's `week_num`) so we can flag
        # active 4+ game H2H winning streaks or snapped 3+ game H2H losing skids!
        h2h_prior_seq: dict = {}
        seq_rows = cur.execute(
            "SELECT season, week, owner, opp_owner, win FROM games "
            "WHERE (season < ?) OR (season = ? AND week < ?) ORDER BY season, week",
            (season, season, week_num),
        ).fetchall()
        for s_yr, wk_g, own, opp, win in seq_rows:
            if own < opp:
                w_nm = own if int(win) == 1 else opp
                h2h_prior_seq.setdefault((own, opp), []).append((int(s_yr), int(wk_g), w_nm))

        # Precompute worst defending-champ follow-up season in BFL history
        worst_def_champ = None
        try:
            def_rows = cur.execute(
                """
                SELECT c.season, c.owner, n.wins, n.losses, n.final_rank
                FROM team_seasons c
                JOIN team_seasons n ON n.owner = c.owner AND n.season = c.season + 1
                WHERE c.won_championship = 1 AND n.season < ?
                ORDER BY n.wins ASC, n.final_rank DESC
                LIMIT 1
                """,
                (season,),
            ).fetchone()
            if def_rows:
                worst_def_champ = {
                    "champ_yr": int(def_rows[0]),
                    "owner": def_rows[1],
                    "next_w": int(def_rows[2]),
                    "next_l": int(def_rows[3]),
                    "next_rk": int(def_rows[4]),
                }
        except Exception:
            pass

        # Precompute league-wide ringless career wins/div-titles leaders (< season)
        ringless_wins_leader = None
        try:
            rl_row = cur.execute(
                """
                SELECT owner, SUM(wins) AS tw, SUM(won_division) AS td, COUNT(*) AS yrs
                FROM team_seasons WHERE season < ?
                GROUP BY owner HAVING SUM(won_championship) = 0
                ORDER BY tw DESC LIMIT 1
                """,
                (season,),
            ).fetchone()
            if rl_row:
                ringless_wins_leader = (rl_row[0], int(rl_row[1]), int(rl_row[2]), int(rl_row[3]))
        except Exception:
            pass

        active_owners = [
            r[0] for r in cur.execute("SELECT DISTINCT owner FROM team_seasons WHERE season = ? ORDER BY owner", (season,)).fetchall()
        ]
        if not active_owners:
            active_owners = list(seed_map.keys())

        cur_stats_map = current_season_stats or {}

        for own in active_owners:
            hist = cur.execute(
                "SELECT season, wins, losses, final_rank, made_playoffs, won_division, won_championship, runner_up, division_rank, points_for "
                "FROM team_seasons WHERE owner = ? AND season < ? ORDER BY season",
                (own, season),
            ).fetchall()
            yrs_prior = len(hist)
            ring_yrs = [int(r[0]) for r in hist if int(r[6] or 0) == 1]
            div_yrs = [int(r[0]) for r in hist if int(r[5] or 0) == 1]
            po_yrs = [int(r[0]) for r in hist if int(r[4] or 0) == 1]
            div4_yrs = [int(r[0]) for r in hist if int(r[8] or 0) >= 4]
            rk16_yrs = [int(r[0]) for r in hist if int(r[3] or 0) >= 16]
            worst_prior_rk = max((int(r[3] or 0) for r in hist), default=0)
            best_prior_w = max((int(r[1] or 0) for r in hist), default=0)
            best_prior_w_yr = max((int(r[0]) for r in hist if int(r[1] or 0) == best_prior_w), default=0) if hist else 0
            best_prior_ppg = max(
                (float(r[9] or 0.0) / max(1, int(r[1] or 0) + int(r[2] or 0)) for r in hist),
                default=0.0,
            )
            total_prior_w = sum(int(r[1] or 0) for r in hist)
            po_w, po_l = cur.execute(
                "SELECT COALESCE(SUM(win),0), COALESCE(SUM(1-win),0) FROM games WHERE owner = ? AND is_playoffs = 1 AND season < ?",
                (own, season),
            ).fetchone()
            po_w, po_l = int(po_w or 0), int(po_l or 0)
            last_po_win_yr = cur.execute(
                "SELECT MAX(season) FROM games WHERE owner = ? AND is_playoffs = 1 AND win = 1 AND season < ?",
                (own, season),
            ).fetchone()[0]

            std_own = "rej hoxha" if own.lower() == "rej hoxha" else standardize_name(own)
            po_now = playoff_odds.get(std_own, {}) or playoff_odds.get(own, {})
            has_live_odds = bool(po_now) and ("playoff_pct" in po_now)
            cur_po_pct = float(po_now.get("playoff_pct", 0.0)) if has_live_odds else 0.0
            cur_div_pct = float(po_now.get("div_title_pct", 0.0)) if has_live_odds else 0.0
            cur_record = str(po_now.get("record", "") or "")
            cur_seed = (seed_map.get(own) or {}).get("seed", 99)

            # Determine REAL live contention status for THIS week so we NEVER hype
            # eliminated or buried teams as active title/record/playoff-drought threats!
            if week_num >= 15:
                is_contender = cur_seed <= 7
                is_longshot = False
                is_eliminated = cur_seed >= 8
            elif has_live_odds:
                is_contender = cur_po_pct >= 15.0
                is_longshot = 1.0 <= cur_po_pct < 15.0
                is_eliminated = cur_po_pct < 1.0
            else:
                is_contender = cur_seed <= 8
                is_longshot = False
                is_eliminated = False

            hooks = []

            # Detect whether an eliminated team was ALREADY eliminated entering Week `week_num`
            # Prefer live entering-week simulation (`entering_playoff_odds`); fall back to hub trends only if absent.
            entering_po = None
            if entering_playoff_odds:
                ent_obj = entering_playoff_odds.get(std_own) or entering_playoff_odds.get(own)
                if isinstance(ent_obj, dict) and "playoff_pct" in ent_obj:
                    entering_po = float(ent_obj["playoff_pct"])
            if entering_po is None:
                po_traj_prior = po_series_by_owner.get(own, [])
                if week_num >= 2 and len(po_traj_prior) >= week_num - 1:
                    entering_po = float(po_traj_prior[week_num - 2])
            was_already_eliminated = (entering_po is not None and entering_po <= 0.05)

            if is_eliminated:
                # Grounded elimination/Loser's Bracket reality — NEVER hype as an active title threat!
                elim_prefix = (
                    f"ALREADY ELIMINATED BEFORE WEEK {week_num} (entered at 0.0% PO odds — DO NOT say 'eliminated this week' or 'fighting for their life'!)"
                    if was_already_eliminated
                    else f"NEWLY ELIMINATED IN WEEK {week_num} ({cur_po_pct:.1f}% PO odds)"
                )
                if len(ring_yrs) == max_rings - 1:
                    def_lbl = "defending " if (ring_yrs and max(ring_yrs) == season - 1) else ""
                    hooks.append(
                        f"{elim_prefix} — {def_lbl}{len(ring_yrs)}x champ's chase to tie the 4-ring record is on ice until {season + 1}; spoiler / Loser's Bracket draft-priority mode"
                    )
                elif len(ring_yrs) >= max_rings:
                    hooks.append(
                        f"{elim_prefix} — {len(ring_yrs)}x champ's throne is up for grabs; spoiler / Loser's Bracket draft-priority mode"
                    )
                elif yrs_prior >= 2 and len(po_yrs) > 0 and (season - max(po_yrs)) >= 3:
                    hooks.append(
                        f"{elim_prefix} — playoff drought since {max(po_yrs)} stretches another year; Loser's Bracket draft-priority mode"
                    )
                else:
                    hooks.append(
                        f"{elim_prefix} — spoiler mode & battling for draft-pick priority in the Loser's Bracket"
                    )
            elif is_longshot:
                # Honest life-support framing (1%–14.9% odds)
                if len(ring_yrs) == max_rings - 1:
                    hooks.append(
                        f"On life support ({cur_po_pct:.1f}% PO odds) — {len(ring_yrs)}x champ's bid to tie the {max_rings}-ring record is hanging by a thread"
                    )
                elif yrs_prior >= 2 and len(po_yrs) > 0 and (season - max(po_yrs)) >= 3:
                    hooks.append(
                        f"On life support ({cur_po_pct:.1f}% PO odds) — needs a miracle to keep hopes of snapping a {season - max(po_yrs)}-yr playoff drought (since {max(po_yrs)}) alive"
                    )
                else:
                    hooks.append(
                        f"Longshot on life support ({cur_po_pct:.1f}% PO odds) — needs to win out and get major help to avoid the Loser's Bracket"
                    )
            else:
                # LIVE CONTENDER — attach rich, active legacy/drought/milestone stakes!
                # 1. Title legacy, Super Bowl scars & history-making milestones
                if yrs_prior == 0:
                    hooks.append(f"Rookie BFL manager in {season} making a real playoff push right out of the gate")
                elif len(ring_yrs) == 0:
                    sb_losses = sb_losses_by_owner.get(own, [])
                    if sb_losses:
                        scar_txt = ", ".join(f"{yr} (lost to {ch})" for yr, ch, _sc, _mg in sb_losses)
                        hooks.append(f"0 Rings in {yrs_prior} seasons — live contender chasing elusive FIRST BFL title after Super Bowl heartbreak in {scar_txt}")
                    else:
                        hooks.append(f"0 Rings in {yrs_prior} seasons — live contender chasing their FIRST EVER BFL title")
                else:
                    last_ring = max(ring_yrs)
                    drought_t = season - last_ring
                    if len(ring_yrs) >= max_rings:
                        hooks.append(f"{len(ring_yrs)}x BFL Champion ({', '.join(map(str, ring_yrs))}) — all-time BFL rings leader defending GOAT status")
                    elif len(ring_yrs) == max_rings - 1:
                        def_note = " (defending Champion)" if last_ring == season - 1 else (f" ({drought_t}-yr title drought since {last_ring})" if drought_t >= 5 else "")
                        hooks.append(f"{len(ring_yrs)}x Champion ({', '.join(map(str, ring_yrs))}){def_note} — ONE ring away from tying the all-time BFL record of {max_rings} titles")
                    else:
                        sb_losses = sb_losses_by_owner.get(own, [])
                        scar_add = ""
                        if sb_losses:
                            recent_scars = [f"{yr} vs {ch}" for yr, ch, _s, _m in sb_losses if yr > last_ring]
                            if recent_scars:
                                scar_add = f" (and suffered Super Bowl runner-up heartbreak in {', '.join(recent_scars)})"
                        d_note = f" ({drought_t}-yr title drought since {last_ring})" if drought_t >= 5 else ""
                        hooks.append(f"{len(ring_yrs)}x Champion ({', '.join(map(str, ring_yrs))}){d_note}{scar_add}")

                # 2. Playoff appearance drought / First-ever playoffs watch (live contenders only!)
                if yrs_prior >= 2:
                    if len(po_yrs) == 0:
                        hooks.append(f"0 career playoff berths in {yrs_prior} seasons — chasing their FIRST EVER BFL playoff appearance")
                    else:
                        last_po = max(po_yrs)
                        po_gap = season - last_po
                        if po_gap >= 3:
                            hooks.append(f"Chasing first playoff berth in {po_gap} years (last qualified in {last_po})")
                        if po_w == 0:
                            hooks.append(f"0-{po_l} all-time in the playoffs — still hunting first-ever BFL playoff win")
                        elif last_po_win_yr and (season - int(last_po_win_yr)) >= 5:
                            hooks.append(f"Hasn't won a playoff game since {last_po_win_yr} ({season - int(last_po_win_yr)}-yr playoff win drought; {po_w}-{po_l} all-time in playoffs)")

                # 3. Elusive first-ever Division Title watch (ONLY when actually in the division race!)
                div_live = (cur_div_pct >= 10.0) if has_live_odds else (cur_seed <= 6)
                if yrs_prior >= 4 and len(div_yrs) == 0 and div_live and week_num <= 14:
                    hooks.append(f"0 career Division Titles in {yrs_prior} seasons — chasing elusive FIRST EVER division crown ({cur_div_pct:.1f}% div odds)")

                # 4. In-season Playoff Odds rollercoaster (strictly sliced up to `week_num`!)
                # When running at Tuesday 4 AM CT before build_league_hub updates hub_data.json,
                # append the freshly-simulated Week `week_num` Playoff Machine odds so week-over-week swings are exact.
                po_traj_all = list(po_series_by_owner.get(own, []))
                if has_live_odds and len(po_traj_all) == week_num - 1:
                    po_traj_all.append(cur_po_pct)
                po_traj = po_traj_all[:week_num] if week_num <= len(po_traj_all) else po_traj_all
                if len(po_traj) >= 6 and week_num <= 14 and has_live_odds:
                    prior_window = po_traj[max(0, len(po_traj) - 6):]
                    hi_wks = sum(1 for v in prior_window if v >= 75.0)
                    peak_po = max(po_traj[3:]) if len(po_traj) > 3 else max(po_traj)
                    trough_po = min(po_traj[3:]) if len(po_traj) > 3 else min(po_traj)
                    prev_wk_po = po_traj[-2] if len(po_traj) >= 2 else cur_po_pct
                    wk_delta = cur_po_pct - prev_wk_po
                    if hi_wks >= 4 and cur_po_pct > 0 and (peak_po - cur_po_pct) >= 18.0 and wk_delta <= -8.0:
                        hooks.append(f"Fighting off a late-season collapse (held 75%+ playoff odds for {hi_wks} of the last 6 weeks; dropped from {prev_wk_po:.1f}% to {cur_po_pct:.1f}% this week)")
                    elif trough_po <= 30.0 and cur_po_pct >= 55.0 and (cur_po_pct - trough_po) >= 35.0 and wk_delta >= 5.0:
                        hooks.append(f"Riding a miracle late-season surge (climbed from {trough_po:.1f}% mid-season odds up to {cur_po_pct:.1f}%)")

            # 5. Obscure 18-Year Historical Tidbits (ONLY surfaced when actually happening/trending RIGHT NOW!)
            tidbits = []
            c_st = cur_stats_map.get(own, {})
            c_wins = c_st.get("wins")
            c_losses = c_st.get("losses")
            c_ppg = c_st.get("ppg")
            c_div_rk = c_st.get("div_rank")
            c_seed_now = c_st.get("seed", cur_seed)
            if yrs_prior >= 4:
                # Division-cellar rarity (e.g. never finished last in a division, or only once in 17–18 yrs!)
                if c_div_rk == 4:
                    if len(div4_yrs) == 0:
                        tidbits.append(f"Has NEVER finished last in a division in {yrs_prior} BFL seasons — currently trending toward a franchise first")
                    elif len(div4_yrs) == 1 and yrs_prior >= 12:
                        tidbits.append(f"Has finished last in a division only ONCE in {yrs_prior} seasons ({div4_yrs[0]}) — flirting with rare cellar territory")
                # Dead-last #16 overall rarity
                if c_seed_now in (15, 16) and len(rk16_yrs) == 0 and yrs_prior >= 8:
                    tidbits.append(f"Has NEVER finished dead last (#16) in {yrs_prior} BFL seasons (previous career worst: #{worst_prior_rk})")
                # Defending champion historic hangover watch
                if ring_yrs and max(ring_yrs) == season - 1 and worst_def_champ and (is_eliminated or (c_wins is not None and c_wins <= 5 and week_num >= 10)):
                    tidbits.append(
                        f"Defending {season - 1} champ threatening one of the roughest title defenses in BFL history "
                        f"(worst ever: {worst_def_champ['champ_yr']} champ {worst_def_champ['owner']} went {worst_def_champ['next_w']}-{worst_def_champ['next_l']}, #{worst_def_champ['next_rk']} in {worst_def_champ['champ_yr'] + 1})"
                    )
                # Career-best win total / scoring pace
                if c_wins is not None and best_prior_w > 0 and week_num >= 9:
                    if c_wins > best_prior_w:
                        tidbits.append(f"Already set a new career-high {c_wins} wins (previous best across {yrs_prior} seasons: {best_prior_w}W in {best_prior_w_yr})")
                    elif c_wins == best_prior_w and week_num <= 13:
                        tidbits.append(f"Already tied their career-high {best_prior_w} wins (set in {best_prior_w_yr}) with {14 - week_num} regular-season week{'s' if (14 - week_num) != 1 else ''} still to play")
                    elif c_wins == best_prior_w - 1 and week_num <= 12 and is_contender:
                        tidbits.append(f"One win shy of tying their all-time career-high {best_prior_w}-win season ({best_prior_w_yr}) across {yrs_prior} years")
                if c_ppg is not None and best_prior_ppg > 0 and week_num >= 9 and (c_ppg - best_prior_ppg) >= 2.5 and is_contender:
                    tidbits.append(f"Averaging {c_ppg:.1f} PPG — on pace for the highest-scoring season of their {yrs_prior}-year BFL career (previous best: {best_prior_ppg:.1f} PPG)")
                # All-time ringless career wins/division-title quirk (live contenders only)
                if is_contender and ringless_wins_leader and own == ringless_wins_leader[0]:
                    tidbits.append(f"Holds the BFL record for most career wins ({ringless_wins_leader[1]}) and division crowns ({ringless_wins_leader[2]}) without a championship ring")

            # 6. Recent 3-season arc (`season-3 .. season-1`)
            recent3 = hist[-3:]
            arc_parts = []
            for r_s, r_w, r_l, r_rk, r_po, _r_div, r_ch, r_ru, _r_dr, _r_pf in recent3:
                tag = "Champ" if r_ch else ("Runner-Up" if r_ru else ("Playoffs" if r_po else f"#{r_rk}"))
                arc_parts.append(f"{r_s}: {r_w}-{r_l} ({tag})")
            arc_str = " → ".join(arc_parts)

            owner_legacy[own] = {
                "years_prior": yrs_prior,
                "rings": ring_yrs,
                "div_titles": len(div_yrs),
                "po_apps": len(po_yrs),
                "last_po_year": max(po_yrs) if po_yrs else None,
                "po_record": f"{po_w}-{po_l}",
                "last_po_win_year": int(last_po_win_yr) if last_po_win_yr else None,
                "recent_3yr_arc": arc_str,
                "is_contender": is_contender,
                "is_longshot": is_longshot,
                "is_eliminated": is_eliminated,
                "cur_po_pct": cur_po_pct,
                "cur_record": cur_record,
                "hooks": hooks,
                "tidbits": tidbits,
            }
        playoff_h2h["__h2h_prior_seq__"] = h2h_prior_seq
        conn.close()
    except Exception as exc:
        print(f"⚠️ Legacy stakes DB lookup skipped: {exc}")
        return owner_legacy, playoff_h2h, ""

    # Build Act 3 League-Wide Legacy & History-Making Storylines spotlight
    # Strictly separate LIVE CONTENDERS from ELIMINATED / LONGSHOTS so hosts NEVER hype dead teams!
    act3_lines = [
        f"## 📜 LIVE CONTENDER LEGACY, DROUGHTS & HISTORY-MAKING STORYLINES ({season} WEEK {week_num})",
        "*Anchor every legacy mention to THIS week's actual results and live odds. ONLY hype active contenders below as title/playoff threats—NEVER treat eliminated teams as live title contenders:*\n",
    ]
    contender_owners = [
        o for o in owner_legacy
        if owner_legacy[o].get("is_contender") and owner_legacy[o].get("hooks")
    ]
    contender_owners.sort(key=lambda o: (-owner_legacy[o].get("cur_po_pct", 0.0), seed_map.get(o, {}).get("seed", 99), o))
    for own in contender_owners:
        prof = owner_legacy[own]
        seed_num = seed_map.get(own, {}).get("seed", "?")
        rec_bit = f"{prof['cur_record']}, " if prof.get("cur_record") else ""
        odds_bit = f" ({rec_bit}{prof['cur_po_pct']:.1f}% PO odds)" if week_num <= 14 and playoff_odds else (f" ({prof['cur_record']})" if prof.get("cur_record") else "")
        arc_note = f" | *Last 3 Seasons:* {prof['recent_3yr_arc']}" if prof["recent_3yr_arc"] else ""
        tidbit_note = f" | *💎 Obscure Tidbit:* {prof['tidbits'][0]}" if prof.get("tidbits") else ""
        act3_lines.append(f"- **#{seed_num} {own}{odds_bit}:** {' • '.join(prof['hooks'])}{tidbit_note}{arc_note}")

    dead_owners = [
        o for o in owner_legacy
        if not owner_legacy[o].get("is_contender") and owner_legacy[o].get("hooks")
    ]
    if dead_owners:
        dead_owners.sort(key=lambda o: (-owner_legacy[o].get("cur_po_pct", 0.0), seed_map.get(o, {}).get("seed", 99), o))
        act3_lines.append("\n### 🚫 Eliminated / Longshots (Spoiler & Loser's Bracket Draft-Pick Context ONLY — DO NOT Hype as Title Threats!)")
        for own in dead_owners:
            prof = owner_legacy[own]
            rec_bit = f"{prof['cur_record']}, " if prof.get("cur_record") else ""
            tidbit_note = f" | *💎 Obscure Tidbit:* {prof['tidbits'][0]}" if prof.get("tidbits") else ""
            act3_lines.append(f"- **{own} ({rec_bit}{prof['cur_po_pct']:.1f}% PO odds):** {' • '.join(prof['hooks'])}{tidbit_note}")

    return owner_legacy, playoff_h2h, "\n".join(act3_lines) + "\n\n"


def format_matchup_legacy_block(
    w_owner: str,
    l_owner: str,
    owner_legacy: dict,
    playoff_h2h: dict,
) -> str:
    """Formats concise, emotionally-charged legacy stakes, obscure 18-year tidbits & past playoff/H2H streak history for a single matchup."""
    lines = []
    for own in (w_owner, l_owner):
        prof = owner_legacy.get(own)
        if not prof or not prof.get("hooks"):
            continue
        arc = f" (Last 3 yrs: {prof['recent_3yr_arc']})" if prof.get("recent_3yr_arc") else ""
        tb = f" | 💎 Obscure Tidbit: {prof['tidbits'][0]}" if prof.get("tidbits") else ""
        lines.append(f"- **{own} Legacy:** {'; '.join(prof['hooks'][:3])}{tb}{arc}")

    pair_k = tuple(sorted([w_owner, l_owner]))
    po_meetings = playoff_h2h.get(pair_k, [])
    if po_meetings:
        summary_bits = [f"{g['season']} Wk {g['week']}: {g['winner']} def. {g['loser']} ({g['hi']:.1f}–{g['lo']:.1f})" for g in po_meetings[-4:]]
        lines.append(f"- **⚔️ Postseason History Between Them ({len(po_meetings)} prior playoff meeting{'s' if len(po_meetings) != 1 else ''}):** {' | '.join(summary_bits)}")

    # Active H2H win/loss streak entering THIS matchup (e.g., snapped a 4-game losing skid or won 5 straight!)
    prior_seq = (playoff_h2h.get("__h2h_prior_seq__") or {}).get(pair_k, [])
    if len(prior_seq) >= 3:
        last_w = prior_seq[-1][2]
        streak = 0
        since_yr = prior_seq[-1][0]
        for s_yr, _wk_g, g_w in reversed(prior_seq):
            if g_w == last_w:
                streak += 1
                since_yr = s_yr
            else:
                break
        if last_w == l_owner and streak >= 3:
            lines.append(f"- **💎 Obscure H2H Hex Snapped:** {w_owner} just snapped a {streak}-game losing streak against {l_owner} (first win over them since before {since_yr}!)")
        elif last_w == w_owner and streak >= 3:
            lines.append(f"- **💎 Obscure H2H Dominance:** {w_owner} has now won {streak + 1} straight head-to-head games over {l_owner} dating back to {since_yr}!")

    if not lines:
        return ""
    return "**📜 Legacy, Droughts & Obscure History (ANCHOR TO THIS WEEK'S STAKES!):**\n" + "\n".join(lines) + "\n\n"


def classify_bfl_clinch_status(
    week_num: int,
    seed_idx: int,
    po_info: dict,
    entering_po_pct: float = None,
) -> str:
    """
    Determines exact clinch / elimination status for Weeks 11–14:
      - Week 14 (Regular Season Finale): locks #1 Bye, Division Champs (#2-#4), Wild Cards (#5-#7),
        and Loser's Bracket (#8-#16 fighting for 1st choice of next year's draft slot).
      - Weeks 11–13: uses Monte Carlo 100.0% / 0.0% bounds from `simulate_league_playoff_odds_from_espn`
        and distinguishes NEWLY eliminated/clinched THIS week vs. ALREADY eliminated/clinched entering the week!
    """
    if week_num >= 14:
        if seed_idx == 1:
            return "CLINCHED #1 SEED & FIRST-ROUND BYE"
        if seed_idx <= 4:
            return "CLINCHED DIVISION & PLAYOFFS"
        if seed_idx <= 7:
            return "CLINCHED PLAYOFF BERTH"
        return "ELIMINATED → LOSER'S BRACKET (NEXT YEAR'S DRAFT PICK CHOICE)"
    if week_num < 11 or not po_info:
        return ""
    if float(po_info.get("bye_pct", 0.0)) >= 99.95:
        return "CLINCHED #1 SEED & FIRST-ROUND BYE"
    if float(po_info.get("div_title_pct", 0.0)) >= 99.95:
        return "CLINCHED DIVISION & PLAYOFFS"
    if float(po_info.get("playoff_pct", 0.0)) >= 99.95:
        if entering_po_pct is not None:
            if float(entering_po_pct) >= 99.95:
                return "ALREADY CLINCHED PLAYOFF BERTH (entered week at 100%)"
            return "CLINCHED PLAYOFF BERTH (NEW THIS WEEK!)"
        return "CLINCHED PLAYOFF BERTH"
    if float(po_info.get("playoff_pct", 100.0)) <= 0.05:
        if entering_po_pct is not None:
            if float(entering_po_pct) <= 0.05:
                return "ALREADY ELIMINATED (entered week at 0.0% — NOT newly eliminated this week!) → LOSER'S BRACKET"
            return "NEWLY ELIMINATED THIS WEEK → LOSER'S BRACKET (NEXT YEAR'S DRAFT PICK CHOICE)"
        return "ELIMINATED → LOSER'S BRACKET (NEXT YEAR'S DRAFT PICK CHOICE)"
    return ""


def classify_bfl_playoff_matchup(
    matchup: dict,
    week_num: int,
    seed_map: dict,
    raw_schedule: list,
    teams: dict,
) -> dict:
    """
    Classifies any Week 15–17 BFL game into its exact bracket tier, headline badge, and stakes:
      - `WINNERS_BRACKET`: Quarterfinals (Wk 15), Re-Seeded Semifinals (Wk 16), Super Bowl Championship (Wk 17)
      - `LOSERS_CONSOLATION_LADDER`: 9-team Loser's Bracket where the winner gets 1st choice of next year's
        draft pick (usually #1 overall), 2nd gets 2nd choice, and down the ladder!
      - `WINNERS_CONSOLATION_LADDER`: 3rd-Place Cash Payout Game (between Week 16 Semifinal losers) or 5th-Place game
    """
    tier = str(matchup.get("playoff_tier", "NONE") or "NONE")
    if week_num < 15:
        return {"category": "regular", "badge": "", "stakes": ""}

    if tier == "WINNERS_BRACKET" or matchup.get("is_winners_bracket"):
        if week_num == 15:
            return {
                "category": "winners_bracket",
                "badge": "🏆 PLAYOFF QUARTERFINAL (WIN-OR-GO-HOME)",
                "stakes": "Winner advances to the Week 16 Semifinals (Dynamic Re-Seeding: lowest surviving seed faces the #1 Seed coming off its Bye). Loser is eliminated from Jabroni Trophy contention.",
            }
        if week_num == 16:
            return {
                "category": "winners_bracket",
                "badge": "🏆 PLAYOFF SEMIFINAL (BFL SUPER BOWL BERTH AT STAKE)",
                "stakes": "Winner advances to the Week 17 BFL Super Bowl Championship and locks in a Top-2 payout. Loser drops to the Week 17 3rd-Place Cash Payout Game.",
            }
        return {
            "category": "winners_bracket",
            "badge": "👑 BFL SUPER BOWL CHAMPIONSHIP (FOR THE JABRONI TROPHY!)",
            "stakes": "THE CHAMPIONSHIP GAME! Winner hoists The Jabroni Trophy and takes 1st-place payout; loser finishes as BFL Runner-Up.",
        }

    if "LOSER" in tier or matchup.get("is_losers_bracket"):
        if week_num == 15:
            return {
                "category": "losers_bracket",
                "badge": "🎯 LOSER'S BRACKET RD 1 (NEXT YEAR'S #1 DRAFT PICK CHOICE)",
                "stakes": "BFL Draft Seeding Stakes: Winner of the Loser's Bracket gets 1st choice of what draft pick they want next season (almost always #1 overall), 2nd gets 2nd choice, and so on down the bracket!",
            }
        if week_num == 16:
            return {
                "category": "losers_bracket",
                "badge": "🎯 LOSER'S BRACKET SEMIS / DRAFT-SLOT LADDER",
                "stakes": "BFL Draft Seeding Stakes: Fighting to reach the Loser's Bracket Championship for 1st choice of next year's draft pick (usually #1 overall) and optimal draft-slot order!",
            }
        return {
            "category": "losers_bracket",
            "badge": "🎯 LOSER'S BRACKET FINALS (NEXT YEAR'S DRAFT PICK ORDER)",
            "stakes": "BFL Draft Seeding Finale: The Loser's Bracket Champion earns 1st choice of next year's draft pick (usually #1 overall), runner-up gets 2nd choice, and it follows that exact pattern down the bracket!",
        }

    # WINNERS_CONSOLATION_LADDER (5th/6th/7th in Wk 16; 3rd Place Payout Game vs 5th Place in Wk 17)
    if week_num == 17:
        wk16_wb_losers = set()
        for g in (raw_schedule or []):
            if g.get("matchupPeriodId") == 16 and str(g.get("playoffTierType", "")) == "WINNERS_BRACKET":
                a_id = (g.get("away") or {}).get("teamId")
                h_id = (g.get("home") or {}).get("teamId")
                a_pts = float((g.get("away") or {}).get("totalPoints") or 0.0)
                h_pts = float((g.get("home") or {}).get("totalPoints") or 0.0)
                if a_id and h_id and (a_pts > 0 or h_pts > 0):
                    wk16_wb_losers.add(a_id if a_pts < h_pts else h_id)
        w_id = matchup["winner"]["id"] if isinstance(matchup.get("winner"), dict) else None
        l_id = matchup["loser"]["id"] if isinstance(matchup.get("loser"), dict) else None
        if w_id in wk16_wb_losers and l_id in wk16_wb_losers:
            return {
                "category": "winners_consolation",
                "badge": "🥉 3RD PLACE CASH PAYOUT GAME",
                "stakes": "Two Week 16 Semifinal losers battling for the 3rd-place bronze cash payout!",
            }
        return {
            "category": "winners_consolation",
            "badge": "📊 PLAYOFF CONSOLATION (5TH PLACE GAME)",
            "stakes": "Quarterfinal losers playing out final playoff-tier seeding (5th/6th place).",
        }
    return {
        "category": "winners_consolation",
        "badge": "📊 PLAYOFF CONSOLATION (5TH–7TH PLACE SEEDING)",
        "stakes": "Eliminated Quarterfinalists playing for final playoff-tier placement.",
    }


def build_bfl_playoff_bracket_summary(
    raw_data: dict,
    week_num: int,
    teams: dict,
    seed_map: dict,
    matchups: list,
) -> str:
    """
    Builds a crisp, structured Playoff & Loser's Bracket Summary for Weeks 14–17:
      - Identifies First-Round Bye teams (#1 Seed Championship Bye & #8 Seed Loser's Bracket Bye)
      - Summarizes Winners Bracket results, advancing teams, and Dynamic Re-Seeding matchups
      - Summarizes the Loser's Bracket Draft-Slot Choice Ladder (winner picks draft slot 1st next year!)
    """
    if week_num < 14:
        return ""

    schedule = raw_data.get("schedule", []) or []
    ordered_by_seed = sorted(seed_map.items(), key=lambda kv: kv[1].get("seed", 99))
    seed1_own = ordered_by_seed[0][0] if ordered_by_seed else ""
    seed8_own = ordered_by_seed[7][0] if len(ordered_by_seed) >= 8 else ""

    lines = []
    if week_num == 14:
        lines.append("### 🏟️ LOCKED WEEK 15 PLAYOFF BRACKET & LOSER'S BRACKET STAKES")
        lines.append(f"- 🌟 **#1 Seed First-Round Bye (Awaits Lowest Surviving Quarterfinal Winner in Week 16 Semis):** **{seed1_own}**")
        if len(ordered_by_seed) >= 7:
            lines.append(f"- 🏆 **Week 15 Quarterfinals (Win-or-Go-Home):** Seed #2 **{ordered_by_seed[1][0]}** vs Seed #7 **{ordered_by_seed[6][0]}** | Seed #3 **{ordered_by_seed[2][0]}** vs Seed #6 **{ordered_by_seed[5][0]}** | Seed #4 **{ordered_by_seed[3][0]}** vs Seed #5 **{ordered_by_seed[4][0]}**")
        lines.append(f"- 🎯 **Loser's Bracket (9 Non-Playoff Teams, Seeds #8–#16 — Next Year's Draft Pick Choice):** Winner of the Loser's Bracket earns **1st choice of what draft pick they want next season (almost always #1 overall)**, 2nd place gets 2nd choice, and it follows that pattern down the bracket! Seed #8 (**{seed8_own}**) earns the Loser's Bracket First-Round Bye.")
        return "\n".join(lines) + "\n\n"

    # Weeks 15, 16, 17: Identify who played this week vs who had a Bye
    played_ids = set()
    wb_games, lb_games, wc_games = [], [], []
    for m in matchups:
        if isinstance(m.get("winner"), dict):
            played_ids.add(m["winner"]["id"])
        if isinstance(m.get("loser"), dict):
            played_ids.add(m["loser"]["id"])
        cls = classify_bfl_playoff_matchup(m, week_num, seed_map, schedule, teams)
        if cls["category"] == "winners_bracket":
            wb_games.append((m, cls))
        elif cls["category"] == "losers_bracket":
            lb_games.append((m, cls))
        else:
            wc_games.append((m, cls))

    bye_owners = [teams[tid]["owner"] for tid in teams if tid not in played_ids]
    lines.append(f"### 🏆 WEEK {week_num} PLAYOFF BRACKET & LOSER'S BRACKET SCOREBOARD")
    if week_num == 15 and bye_owners:
        champ_bye = [o for o in bye_owners if seed_map.get(o, {}).get("seed", 99) <= 7]
        loser_bye = [o for o in bye_owners if seed_map.get(o, {}).get("seed", 99) >= 8]
        if champ_bye:
            lines.append(f"- 🌟 **Championship #1 Seed First-Round Bye:** **{', '.join(champ_bye)}** (rested in Week 15 — enters Week 16 Semifinals against the **lowest surviving seed** via NFL Dynamic Re-Seeding!)")
        if loser_bye:
            lines.append(f"- 🎯 **Loser's Bracket First-Round Bye:** **{', '.join(loser_bye)}** (rested in Week 15 — enters Week 16 Loser's Bracket chasing 1st choice of next year's draft pick!)")

    if wb_games:
        lines.append(f"- **Championship Winners Bracket ({len(wb_games)} game{'s' if len(wb_games) != 1 else ''}):**")
        for m, cls in wb_games:
            w, l = m["winner"], m["loser"]
            ws = seed_map.get(w["owner"], {}).get("seed", "?")
            ls = seed_map.get(l["owner"], {}).get("seed", "?")
            lines.append(f"  - [{cls['badge']}] **#{ws} {w['owner']}** def. **#{ls} {l['owner']}** ({max(m['away_score'], m['home_score']):.2f}–{min(m['away_score'], m['home_score']):.2f})")

    if wc_games:
        lines.append(f"- **Playoff Consolation / 3rd & 5th Place ({len(wc_games)} game{'s' if len(wc_games) != 1 else ''}):**")
        for m, cls in wc_games:
            w, l = m["winner"], m["loser"]
            lines.append(f"  - [{cls['badge']}] **{w['owner']}** def. **{l['owner']}** ({max(m['away_score'], m['home_score']):.2f}–{min(m['away_score'], m['home_score']):.2f})")

    if lb_games:
        lines.append(f"- **🎯 Loser's Bracket — Next Year's Draft Pick Choice Ladder ({len(lb_games)} games; Winner of Loser's Bracket gets 1st choice of next year's draft slot, usually #1 overall, and it follows that pattern down!):**")
        for m, cls in lb_games:
            w, l = m["winner"], m["loser"]
            ws = seed_map.get(w["owner"], {}).get("seed", "?")
            ls = seed_map.get(l["owner"], {}).get("seed", "?")
            lines.append(f"  - **#{ws} {w['owner']}** def. **#{ls} {l['owner']}** ({max(m['away_score'], m['home_score']):.2f}–{min(m['away_score'], m['home_score']):.2f})")

    return "\n".join(lines) + "\n\n"


def compute_live_playoff_picture(
    raw_data: dict,
    week_num: int,
    teams: dict,
    trajectories: dict,
    playoff_odds: dict,
    entering_playoff_odds: dict = None,
) -> tuple:
    """
    Computes the live 7-team BFL Playoff Bracket (Seeds #1–#4 Division Leaders,
    Seeds #5–#7 Wild Card Cutline, and #8–#16 Bubble/Chasers) using official BFL
    tiebreaker rules (Overall Record -> Head-to-Head -> Points For), plus rich
    division-by-division tiebreaker & race narratives.
    Returns (seed_map_by_owner, bracket_and_divisions_md).
    """
    owner_to_tid = {}
    records_by_owner = {}
    div_members = {'East': [], 'North': [], 'South': [], 'West': []}

    for tid, t in teams.items():
        own = t['owner']
        owner_to_tid[own] = tid
        tr = trajectories[tid]
        records_by_owner[own] = {
            'wins': tr['overall_w'],
            'losses': tr['overall_l'],
            'pf': tr['points_for'],
            'pa': tr['points_against'],
            'pf_rank': tr['pf_rank'],
            'pa_rank': tr['pa_rank'],
            'div_w': tr['div_w'],
            'div_l': tr['div_l'],
            'streak_str': tr['streak_str'],
            'status_tag': tr['status_tag'],
            'team_name': t['name'],
            'division': t.get('division', 'Unknown'),
        }
        if t.get('division') in div_members:
            div_members[t['division']].append(own)

    # Build in-season H2H matrix and meeting details through week_num
    h2h_matrix = {}
    h2h_games_detail = {}
    for g in raw_data.get('schedule', []):
        wk = g.get('matchupPeriodId', 0)
        if wk < 1 or wk > week_num:
            continue
        aid = g.get('away', {}).get('teamId')
        hid = g.get('home', {}).get('teamId')
        if aid not in teams or hid not in teams:
            continue
        a_side = g.get('away', {})
        h_side = g.get('home', {})
        a_pts = float(
            a_side.get('totalPoints', 0.0)
            or a_side.get('totalPointsLive', 0.0)
            or a_side.get('rosterForCurrentScoringPeriod', {}).get('appliedStatTotal', 0.0)
            or 0.0
        )
        h_pts = float(
            h_side.get('totalPoints', 0.0)
            or h_side.get('totalPointsLive', 0.0)
            or h_side.get('rosterForCurrentScoringPeriod', {}).get('appliedStatTotal', 0.0)
            or 0.0
        )
        if a_pts == 0 and h_pts == 0:
            continue
        a_own = teams[aid]['owner']
        h_own = teams[hid]['owner']
        if a_pts > h_pts:
            h2h_matrix[(a_own, h_own)] = h2h_matrix.get((a_own, h_own), 0) + 1
            h2h_games_detail.setdefault(tuple(sorted([a_own, h_own])), []).append(
                f"Wk {wk}: {a_own} def. {h_own} ({a_pts:.1f}-{h_pts:.1f})"
            )
        elif h_pts > a_pts:
            h2h_matrix[(h_own, a_own)] = h2h_matrix.get((h_own, a_own), 0) + 1
            h2h_games_detail.setdefault(tuple(sorted([a_own, h_own])), []).append(
                f"Wk {wk}: {h_own} def. {a_own} ({h_pts:.1f}-{a_pts:.1f})"
            )

    # 1. Rank each division using official BFL tiebreakers (Overall Wins -> H2H -> PF)
    sorted_divisions = {}
    div_champions = []
    wildcard_pool = []

    for div_name in ['East', 'North', 'South', 'West']:
        mems = div_members.get(div_name, [])
        grouped = {}
        for m in mems:
            grouped.setdefault(records_by_owner[m]['wins'], []).append(m)
        ordered = []
        for w in sorted(grouped.keys(), reverse=True):
            ordered.extend(resolve_division_tiebreakers(grouped[w], records_by_owner, h2h_matrix))
        sorted_divisions[div_name] = ordered
        if ordered:
            div_champions.append(ordered[0])
            wildcard_pool.extend(ordered[1:])

    # 2. Rank the 4 Division Champions for Seeds #1 to #4
    dc_grouped = {}
    for dc in div_champions:
        dc_grouped.setdefault(records_by_owner[dc]['wins'], []).append(dc)
    sorted_champs = []
    for w in sorted(dc_grouped.keys(), reverse=True):
        sorted_champs.extend(resolve_wildcard_tiebreakers(dc_grouped[w], records_by_owner, h2h_matrix))

    # 3. Rank the 12 Non-Division Winners for Seeds #5 to #16 (Wild Card Race)
    wc_grouped = {}
    for wc in wildcard_pool:
        wc_grouped.setdefault(records_by_owner[wc]['wins'], []).append(wc)
    sorted_wc = []
    for w in sorted(wc_grouped.keys(), reverse=True):
        sorted_wc.extend(resolve_wildcard_tiebreakers(wc_grouped[w], records_by_owner, h2h_matrix))

    full_seeding = sorted_champs + sorted_wc
    seed_map = {}

    # Prefer exact entering-week simulation (`entering_playoff_odds`); fall back to hub_data.json trends only if absent
    entering_po_by_owner = {}
    if entering_playoff_odds:
        for o_nm, ent_obj in entering_playoff_odds.items():
            if isinstance(ent_obj, dict) and "playoff_pct" in ent_obj:
                entering_po_by_owner[o_nm] = float(ent_obj["playoff_pct"])
    elif week_num >= 2:
        try:
            hub_path = Path(__file__).resolve().parent / "web_hub" / "hub_data.json"
            if hub_path.exists():
                with open(hub_path, "r", encoding="utf-8") as hf:
                    h_obj = json.load(hf)
                t_ser = ((h_obj.get("analytics") or {}).get("trends") or {}).get("series") or {}
                for o_nm, s_obj in t_ser.items():
                    po_arr = s_obj.get("po") or []
                    if len(po_arr) >= week_num - 1:
                        entering_po_by_owner[o_nm] = float(po_arr[week_num - 2])
        except Exception:
            pass

    weeks_left = max(0, 14 - week_num)
    seed7_own_pre = full_seeding[6] if len(full_seeding) >= 7 else None
    seed8_own_pre = full_seeding[7] if len(full_seeding) >= 8 else None

    for idx, own in enumerate(full_seeding, 1):
        div_name = records_by_owner[own]['division']
        div_order = sorted_divisions.get(div_name, [])
        div_rank = div_order.index(own) + 1 if own in div_order else 1
        std_own = 'rej hoxha' if own.lower() == 'rej hoxha' else standardize_name(own)
        po_info = playoff_odds.get(std_own, {})
        ent_po = entering_po_by_owner.get(std_own)
        if ent_po is None:
            ent_po = entering_po_by_owner.get(own)
        clinch_status = classify_bfl_clinch_status(week_num, idx, po_info, entering_po_pct=ent_po)
        if idx == 1:
            role = f"Seed #1 ({div_name} Leader & First-Round Bye Leader)"
        elif idx <= 4:
            role = f"Seed #{idx} ({div_name} Division Leader)"
        elif idx <= 7:
            role = f"Seed #{idx} (Wild Card #{idx - 4} — Currently IN Playoffs)"
        elif idx <= 13:
            role = f"#{idx} In The Hunt / On The Bubble ({div_rank}{'st' if div_rank==1 else ('nd' if div_rank==2 else ('rd' if div_rank==3 else 'th'))} in {div_name})"
        else:
            role = f"#{idx} Longshot / Spoiler Territory ({div_rank}{'st' if div_rank==1 else ('nd' if div_rank==2 else ('rd' if div_rank==3 else 'th'))} in {div_name})"
        if clinch_status:
            role = f"{role} [{clinch_status}]"

        # Build concise, concrete "WHY are their playoff odds so high/low?" explanation
        # (H2H season sweeps, division lead margin, PF tiebreaker edge, Bye eligibility)
        why_bits = []
        rec_o = records_by_owner[own]
        if idx <= 4 and len(div_order) > 1:
            ru = div_order[1]
            ru_r = records_by_owner[ru]
            w_lead = rec_o['wins'] - ru_r['wins']
            pf_lead = round(rec_o['pf'] - ru_r['pf'], 1)
            h2h_w = h2h_matrix.get((own, ru), 0)
            h2h_l = h2h_matrix.get((ru, own), 0)
            if w_lead >= 1:
                lead_txt = f"leads {div_name} by {w_lead} game{'s' if w_lead != 1 else ''} over {ru} with {weeks_left} wk{'s' if weeks_left != 1 else ''} left"
                if h2h_w >= 2 and h2h_l == 0:
                    lead_txt += f" + holds 2-0 H2H sweep tiebreaker ({ru} must finish {w_lead + 1} games better to pass!)"
                elif h2h_w > h2h_l:
                    lead_txt += f" + holds {h2h_w}-{h2h_l} H2H edge"
                elif pf_lead > 0:
                    lead_txt += f" + {pf_lead:+.1f} PF cushion"
                why_bits.append(lead_txt)
            elif w_lead == 0:
                tb_txt = f"holds {h2h_w}-{h2h_l} H2H edge" if h2h_w > h2h_l else f"holds {pf_lead:+.1f} PF tiebreaker"
                why_bits.append(f"tied atop {div_name} with {ru} ({tb_txt})")
        elif idx >= 5 and div_order and div_order[0] != own:
            div_ldr = div_order[0]
            dl_r = records_by_owner[div_ldr]
            w_back = dl_r['wins'] - rec_o['wins']
            h2h_l_vs_ldr = h2h_matrix.get((div_ldr, own), 0)
            h2h_w_vs_ldr = h2h_matrix.get((own, div_ldr), 0)
            if w_back >= 1 and h2h_l_vs_ldr >= 2 and h2h_w_vs_ldr == 0:
                why_bits.append(f"trails {div_name} leader {div_ldr} by {w_back}g AND lost 0-2 H2H sweep")
            if idx <= 7 and seed8_own_pre and seed8_own_pre != own:
                s8_r = records_by_owner[seed8_own_pre]
                pf_c = round(rec_o['pf'] - s8_r['pf'], 1)
                if rec_o['wins'] == s8_r['wins']:
                    why_bits.append(f"holds Wild Card tiebreaker over #8 {seed8_own_pre} by {pf_c:+.1f} PF")
            elif idx >= 8 and seed7_own_pre and seed7_own_pre != own and float(po_info.get('playoff_pct', 0.0)) > 0.5:
                s7_r = records_by_owner[seed7_own_pre]
                pf_gap = round(rec_o['pf'] - s7_r['pf'], 1)
                if rec_o['wins'] == s7_r['wins']:
                    why_bits.append(f"tied in record with #7 {seed7_own_pre} but trails by {abs(pf_gap):.1f} PF in Wild Card tiebreaker")
                elif s7_r['wins'] - rec_o['wins'] <= 2:
                    why_bits.append(f"{s7_r['wins'] - rec_o['wins']}g behind #7 {seed7_own_pre} ({pf_gap:+.1f} PF diff)")
        if po_info and float(po_info.get('bye_pct', 0.0)) < 5.0 and idx > 1:
            why_bits.append("OUT of #1 Bye race (0%–4% Bye odds — DO NOT mention Bye contention)")

        seed_map[own] = {
            'seed': idx,
            'role': role,
            'div_rank': div_rank,
            'div_name': div_name,
            'clinch_status': clinch_status,
            'entering_po_pct': ent_po,
            'odds_driver': "; ".join(why_bits),
        }

    if week_num >= 15:
        md = f"## 🏆 ACT 3: WEEK {week_num} PLAYOFF BRACKET, CHAMPIONSHIP PATH & LOSER'S BRACKET DRAFT LOTTERY\n"
        md += (
            "*The regular season is finished. Focus Act 3 on the **Winners Bracket Championship chase** (Dynamic Re-Seeding: Seed #1 faces the lowest surviving seed in Week 16 Semis; Week 17 is the BFL Super Bowl for The Jabroni Trophy + Top-3 Cash Payouts) "
            "AND the **Loser's Bracket (9 non-playoff teams)** where the **winner gets 1st choice of next year's draft pick (almost always #1 overall), 2nd place gets 2nd choice, and so on down the bracket!***\n\n"
        )
    elif week_num == 14:
        md = f"## 🏆 ACT 3: FINAL REGULAR SEASON STANDINGS & LOCKED 2026 PLAYOFF / LOSER'S BRACKET SEEDING\n"
        md += (
            "*The 14-week regular season is officially IN THE BOOKS! All 7 playoff seeds and all 9 Loser's Bracket spots are locked. "
            "Celebrate the #1 Seed First-Round Bye winner, the 4 Division Champions, the 3 Wild Cards, and preview BOTH the Week 15 Playoff Quarterfinals AND the Loser's Bracket (where winning earns 1st choice of next year's draft slot—usually #1 overall)!*\n\n"
        )
    else:
        md = f"## 🏆 ACT 3: POST-WEEK {week_num} STANDINGS, PLAYOFF BRACKET & DIVISION RACES ({weeks_left} WEEKS LEFT)\n"
        md += (
            f"*Now that all 8 Week {week_num} matchups are covered, unpack the updated playoff picture with {weeks_left} regular-season weeks remaining: "
            f"the 4 division races, head-to-head and Points-For tiebreakers, who has clinched or been eliminated, who holds the #1 First-Round Bye, Seeds #5–#7 in the Wild Card race, and the bubble teams fighting to get in.*\n\n"
        )

    # Clinched & Eliminated Roll Call (especially high-impact in Weeks 11–14!)
    if 11 <= week_num <= 14:
        clinched_bye = [o for o in full_seeding if 'FIRST-ROUND BYE' in seed_map[o]['clinch_status']]
        clinched_div = [o for o in full_seeding if 'CLINCHED DIVISION' in seed_map[o]['clinch_status']]
        clinched_po = [o for o in full_seeding if 'CLINCHED PLAYOFF BERTH' in seed_map[o]['clinch_status']]
        newly_eliminated = [o for o in full_seeding if 'NEWLY ELIMINATED' in seed_map[o]['clinch_status']]
        already_eliminated = [o for o in full_seeding if 'ALREADY ELIMINATED' in seed_map[o]['clinch_status']]
        other_eliminated = [o for o in full_seeding if 'ELIMINATED' in seed_map[o]['clinch_status'] and o not in newly_eliminated and o not in already_eliminated]
        if clinched_bye or clinched_div or clinched_po or newly_eliminated or already_eliminated or other_eliminated:
            md += f"### 🏅 CLINCHING & ELIMINATION ROLL CALL (THROUGH WEEK {week_num})\n"
            if clinched_bye:
                md += f"- 🌟 **Clinched #1 Seed & First-Round Bye:** {', '.join(f'**{o}**' for o in clinched_bye)}\n"
            if clinched_div:
                md += f"- 👑 **Clinched Division Crown & Playoffs:** {', '.join(f'**{o}**' for o in clinched_div)}\n"
            if clinched_po:
                md += f"- 🎟️ **Clinched Playoff Berth:** {', '.join(f'**{o}**' for o in clinched_po)}\n"
            if newly_eliminated:
                md += (
                    f"- 🆕 **NEWLY Eliminated THIS Week (dropped to 0.0% → Loser's Bracket):** "
                    f"{', '.join(f'**{o}** (#{seed_map[o][chr(115)+chr(101)+chr(101)+chr(100)]})' for o in newly_eliminated)}\n"
                )
            if already_eliminated:
                md += (
                    f"- 💀 **ALREADY Eliminated Entering Week {week_num} (DO NOT say eliminated this week!):** "
                    f"{', '.join(f'**{o}** (#{seed_map[o][chr(115)+chr(101)+chr(101)+chr(100)]})' for o in already_eliminated)}\n"
                )
            if other_eliminated:
                md += (
                    f"- 🎯 **Eliminated → Headed to Loser's Bracket (Fighting for 1st Choice of Next Year's Draft Pick — Usually #1 Overall!):** "
                    f"{', '.join(f'**{o}** (#{seed_map[o][chr(115)+chr(101)+chr(101)+chr(100)]})' for o in other_eliminated)}\n"
                )
            md += "\n"

    md += "### 🎟️ CURRENT 7-TEAM PLAYOFF PICTURE (IF THE REGULAR SEASON ENDED TODAY)\n"
    md += "*BFL Playoff Format: 7 teams make the playoffs in Week 15. **Seeds #1–#4** are the 4 Division Champions (with **Seed #1 earning the First-Round Bye**). **Seeds #5–#7** are the top 3 Wild Card teams across the league regardless of division (tiebreakers: Overall Record ➡️ Head-to-Head ➡️ Total Points For).*\n\n"

    md += "#### 👑 SEEDS #1 TO #4: THE 4 DIVISION LEADERS (AUTOMATIC PLAYOFF BERTHS)\n"
    for s_idx in range(1, min(5, len(full_seeding) + 1)):
        own = full_seeding[s_idx - 1]
        rec = records_by_owner[own]
        std_own = 'rej hoxha' if own.lower() == 'rej hoxha' else standardize_name(own)
        po = playoff_odds.get(std_own, {})
        bye_tag = " 🌟 **[HOLDS #1 SEED FIRST-ROUND BYE!]**" if s_idx == 1 else ""
        div_order = sorted_divisions[rec['division']]
        runner_up = div_order[1] if len(div_order) > 1 else None
        lead_note = ""
        if runner_up:
            ru_rec = records_by_owner[runner_up]
            w_diff = rec['wins'] - ru_rec['wins']
            pf_diff = round(rec['pf'] - ru_rec['pf'], 1)
            pair_meetings = h2h_games_detail.get(tuple(sorted([own, runner_up])), [])
            h2h_str = f"; In-Season H2H: {', '.join(pair_meetings)}" if pair_meetings else ""
            if w_diff == 0:
                lead_note = f" — **TIED at {rec['wins']}-{rec['losses']} with {runner_up}!** Holds 1st place via tiebreaker (`{pf_diff:+.1f}` PF diff{h2h_str})"
            else:
                lead_note = f" — Leads {runner_up} ({ru_rec['wins']}-{ru_rec['losses']}) by **{w_diff} game{'s' if w_diff != 1 else ''}** (`{pf_diff:+.1f}` PF diff{h2h_str})"
        po_str = f" | Monte Carlo: **{po.get('playoff_pct', 0)}% Playoff**, **{po.get('div_title_pct', 0)}% Div Title**, **{po.get('bye_pct', 0)}% #1 Bye**" if po else ""
        md += (
            f"- **Seed #{s_idx} — {own}** ({rec['team_name']} • **{rec['division']} Leader**): "
            f"**{rec['wins']}-{rec['losses']}** (Div: {rec['div_w']}-{rec['div_l']}) | **{rec['pf']:.1f} PF (League Rank #{rec['pf_rank']})**{bye_tag}{lead_note}{po_str}\n"
        )

    md += "\n#### 🔥 SEEDS #5 TO #7: THE 3 WILD CARD SPOTS (IN THE PLAYOFFS TODAY)\n"
    seed7_own = full_seeding[6] if len(full_seeding) >= 7 else None
    seed8_own = full_seeding[7] if len(full_seeding) >= 8 else None
    for s_idx in range(5, min(8, len(full_seeding) + 1)):
        own = full_seeding[s_idx - 1]
        rec = records_by_owner[own]
        std_own = 'rej hoxha' if own.lower() == 'rej hoxha' else standardize_name(own)
        po = playoff_odds.get(std_own, {})
        cutline_note = ""
        if seed8_own:
            s8_rec = records_by_owner[seed8_own]
            w_cushion = rec['wins'] - s8_rec['wins']
            pf_cushion = round(rec['pf'] - s8_rec['pf'], 1)
            if w_cushion == 0:
                cutline_note = f" — **TIED in record ({rec['wins']}-{rec['losses']}) with #8 {seed8_own}**, holding Wild Card spot via **`{pf_cushion:+.1f}` Points-For advantage**!"
            else:
                cutline_note = f" — **{w_cushion} game{'s' if w_cushion != 1 else ''} ahead** of #8 {seed8_own} ({s8_rec['wins']}-{s8_rec['losses']}) (`{pf_cushion:+.1f}` PF advantage)"
        po_str = f" | Monte Carlo: **{po.get('playoff_pct', 0)}% Playoff** ({po.get('div_title_pct', 0)}% Div Title)" if po else ""
        md += (
            f"- **Seed #{s_idx} (Wild Card #{s_idx - 4}) — {own}** ({rec['team_name']} • {rec['division']}): "
            f"**{rec['wins']}-{rec['losses']}** (Div: {rec['div_w']}-{rec['div_l']}) | **{rec['pf']:.1f} PF (League Rank #{rec['pf_rank']})**{cutline_note}{po_str}\n"
        )

    md += "\n#### 🚨 ON THE BUBBLE / IN THE HUNT (#8 TO #13 — CHASING THE WILD CARD CUTLINE & DIVISION LEADS)\n"
    for s_idx in range(8, min(14, len(full_seeding) + 1)):
        own = full_seeding[s_idx - 1]
        rec = records_by_owner[own]
        std_own = 'rej hoxha' if own.lower() == 'rej hoxha' else standardize_name(own)
        po = playoff_odds.get(std_own, {})
        div_leader = sorted_divisions[rec['division']][0]
        dl_rec = records_by_owner[div_leader]
        gb_div = dl_rec['wins'] - rec['wins']
        gb_wc = (records_by_owner[seed7_own]['wins'] - rec['wins']) if seed7_own else 0
        pf_vs_wc7 = round(rec['pf'] - records_by_owner[seed7_own]['pf'], 1) if seed7_own else 0.0
        if gb_wc == 0:
            wc_gap_str = f"**TIED in record with #7 {seed7_own}**, but currently bumped out on tiebreakers (`{pf_vs_wc7:+.1f}` PF vs #7)"
        else:
            wc_gap_str = f"**{gb_wc} game{'s' if gb_wc != 1 else ''} back of #7 Wild Card** ({seed7_own}, `{pf_vs_wc7:+.1f}` PF diff)"
        div_gap_str = (
            f"**TIED for 1st in {rec['division']}** with {div_leader} (trailing on tiebreaker)"
            if gb_div == 0
            else f"**{gb_div} game{'s' if gb_div != 1 else ''} back in {rec['division']}** behind {div_leader}"
        )
        po_str = f" | Monte Carlo: **{po.get('playoff_pct', 0)}% Playoff** ({po.get('div_title_pct', 0)}% Div Title)" if po else ""
        md += (
            f"- **#{s_idx} ({'First Team Out' if s_idx == 8 else 'Bubble Chaser'}) — {own}** ({rec['wins']}-{rec['losses']}, {rec['division']}): "
            f"**{rec['pf']:.1f} PF (Rank #{rec['pf_rank']})** — {wc_gap_str}; {div_gap_str}{po_str}\n"
        )
    md += "\n"

    # 4. Deep Division-by-Division Breakdown
    md += f"### 🧭 DIVISION-BY-DIVISION STANDINGS, TIEBREAKERS & RACE DYNAMICS (THROUGH WEEK {week_num})\n"
    md += "*Discuss all 4 divisions thoroughly! Highlight who controls the division crown, who holds head-to-head and Points-For tiebreakers, and which divisions could send multiple Wild Card teams to the playoffs:*\n\n"

    for div in ['East', 'North', 'South', 'West']:
        ordered_owners = sorted_divisions.get(div, [])
        if not ordered_owners:
            continue
        leader_own = ordered_owners[0]
        leader_w = records_by_owner[leader_own]['wins']
        co_leaders = [o for o in ordered_owners if records_by_owner[o]['wins'] == leader_w]

        md += f"#### 🏈 {div.upper()} DIVISION\n"
        if len(co_leaders) == 1:
            second_own = ordered_owners[1]
            second_w = records_by_owner[second_own]['wins']
            second_l = records_by_owner[second_own]['losses']
            tied_seconds = [o for o in ordered_owners[1:] if records_by_owner[o]['wins'] == second_w]
            gap = leader_w - second_w
            pair_h2h = h2h_games_detail.get(tuple(sorted([leader_own, second_own])), [])
            h2h_note = f" ({'; '.join(pair_h2h)})" if pair_h2h else ""
            if len(tied_seconds) > 1:
                sec_names = ", ".join([f"**{o}** ({records_by_owner[o]['pf']:.1f} PF)" for o in tied_seconds])
                md += (
                    f"- **Division Race Storyline:** **{leader_own}** sits alone atop the {div} at **{leader_w}-{records_by_owner[leader_own]['losses']}** ({records_by_owner[leader_own]['pf']:.1f} PF), "
                    f"holding a **{gap}-game lead** over a **{len(tied_seconds)}-way logjam at {second_w}-{second_l}** between {sec_names}!\n"
                )
            else:
                md += (
                    f"- **Division Race Storyline:** **{leader_own}** sits alone atop the {div} at **{leader_w}-{records_by_owner[leader_own]['losses']}**, "
                    f"holding a **{gap}-game lead** over 2nd-place **{second_own}** ({second_w}-{second_l}){h2h_note}.\n"
                )
        else:
            names = " & ".join([f"**{o}**" for o in co_leaders])
            pair_h2h = h2h_games_detail.get(tuple(sorted(co_leaders[:2])), [])
            h2h_note = f" In-season head-to-head so far: **{'; '.join(pair_h2h)}**." if pair_h2h else ""
            pf_gap = abs(round(records_by_owner[co_leaders[0]]['pf'] - records_by_owner[co_leaders[1]]['pf'], 1))
            md += (
                f"- **Division Race Storyline:** 🚨 **HIGH-STAKES {len(co_leaders)}-WAY DEADLOCK AT {leader_w}-{records_by_owner[leader_own]['losses']}!** "
                f"{names} are deadlocked for 1st place in the {div}! **{co_leaders[0]}** currently holds the #1 division slot via tiebreaker "
                f"(separated by just **`{pf_gap:.1f}` total points** in PF!){h2h_note}\n"
            )

        # Check how many teams from this division are in the 7-team playoff field right now
        in_field = [o for o in ordered_owners if seed_map[o]['seed'] <= 7]
        md += f"- **Playoff & Wild Card Footprint:** Currently **{len(in_field)} team(s)** from the {div} are inside the 7-team playoff cutline ({', '.join([f'{o} (Seed #{seed_map[o][chr(115)+chr(101)+chr(101)+chr(100)]})' for o in in_field])}).\n"

        for rank, own in enumerate(ordered_owners, 1):
            rec = records_by_owner[own]
            std_own = 'rej hoxha' if own.lower() == 'rej hoxha' else standardize_name(own)
            po_info = playoff_odds.get(std_own, {})
            s_info = seed_map[own]
            po_str = (
                f" | **Playoff Odds: {po_info.get('playoff_pct', 0)}%** "
                f"(Div Title: {po_info.get('div_title_pct', 0)}%, #1 Bye: {po_info.get('bye_pct', 0)}%)"
                if po_info else ""
            )
            md += (
                f"  {rank}. **{own}** ({rec['team_name']}) — **{rec['wins']}-{rec['losses']}** (Div: {rec['div_w']}-{rec['div_l']}) | "
                f"**{s_info['role']}** | Streak: `{rec['streak_str']}` | **{rec['pf']:.1f} PF (Rank #{rec['pf_rank']})** | "
                f"PA: {rec['pa']:.1f} (Rank #{rec['pa_rank']} hardest){po_str} | {rec['status_tag']}\n"
            )
        md += "\n"

    return seed_map, md


def build_matchup_moving_forward_intel(
    w_id: int,
    l_id: int,
    teams: dict,
    raw_data: dict,
    player_context: dict,
    week_num: int,
    recent_trades: list = None,
    already_reported_inj_ids: set = None,
) -> str:
    """
    Analyzes both teams in a matchup for post-Week injury fallout, ESPN/Rotowire severity & timeline
    speculation, player caliber (Positional Rank, PPG, Expected Remaining Regular-Season Points),
    and positional roster depth (how many total & healthy players remain at that position).
    Only outputs items when genuinely notable/relevant so hosts never force filler.
    """
    pos_map = {1: 'QB', 2: 'RB', 3: 'WR', 4: 'TE'}
    required_starters = {'QB': 1, 'RB': 2, 'WR': 2, 'TE': 1}
    rem_reg_weeks = max(1, 14 - week_num)

    # Map players traded this week -> (from_owner, to_owner)
    traded_to_map = {}
    if recent_trades:
        for tr in recent_trades:
            oa, ob = tr.get('owner_a', ''), tr.get('owner_b', '')
            for p in tr.get('a_sends', []):
                pname = p['name'] if isinstance(p, dict) else str(p)
                traded_to_map[pname] = (oa, ob)
            for p in tr.get('b_sends', []):
                pname = p['name'] if isinstance(p, dict) else str(p)
                traded_to_map[pname] = (ob, oa)

    team_entries_by_id = {
        t['id']: t.get('roster', {}).get('entries', [])
        for t in raw_data.get('teams', [])
    }

    activation_phrases = [
        "activated from injured reserve", "removed his questionable designation",
        "cleared to play", "expected to play", "active for sunday", "active for monday",
        "active for thursday", "shook off", "doesn't have a designation",
        "returned from a", "returned to the lineup", "returned to action"
    ]
    minor_practice_phrases = [
        "listed as limited on monday's practice estimate",
        "deemed a limited participant on",
        "listed as limited on monday's estimated injury report"
    ]
    severity_phrases = [
        "out for the season", "injured reserve", "ir is a possibility", "ir stint",
        "undergo surgery", "surgery", "fracture", "fractured", "pcl", "mcl", "acl",
        "turf toe", "concussion", "ruled out for the remainder", "miss multiple weeks",
        "short period of time", "knee tendon", "elbow", "strain/sprain", "sprain",
        "strain", "day-to-day", "day to day", "week-to-week", "out indefinitely",
        "back spasms", "pregame", "high-ankle", "placed"
    ]
    return_phrases = [
        "trending toward traveling", "expected to be back", "on track to return",
        "planning for", "plans to return later this season", "early side of his",
        "hopeful that"
    ]
    workload_phrases = [
        "lessen the load", "reduce his workload", "scale back"
    ]

    team_blocks = []

    for tid in [w_id, l_id]:
        owner = teams.get(tid, {}).get('owner', f"Team {tid}")
        entries = team_entries_by_id.get(tid, [])
        pos_groups = {'QB': [], 'RB': [], 'WR': [], 'TE': []}

        for e in entries:
            pe = e.get('playerPoolEntry', {})
            p = pe.get('player', {})
            pid = p.get('id')
            pos_id = p.get('defaultPositionId', 0)
            pos = pos_map.get(pos_id)
            if not pos or not pid:
                continue

            slot = e.get('lineupSlotId', 20)
            is_starter = slot not in [20, 21]
            slot_label = 'IR' if slot == 21 else ('Starter' if is_starter else 'Bench')
            ctx = player_context.get(pid, {})
            inj = ctx.get('injury', p.get('injuryStatus', 'ACTIVE'))
            pos_rank = ctx.get('pos_rank', 999)
            season_avg = ctx.get('season_avg', 0.0)
            ros_avg = ctx.get('ros_avg', season_avg)
            eff_ppg = round(max(season_avg, ros_avg), 1)
            rem_pts = round(eff_ppg * rem_reg_weeks, 1)

            wk_pts = 0.0
            wk_proj = 0.0
            for s in p.get('stats', []):
                if s.get('statSourceId') == 0 and s.get('scoringPeriodId') == week_num:
                    wk_pts = round(s.get('appliedTotal', 0.0), 2)
                elif s.get('statSourceId') == 1 and s.get('scoringPeriodId') == week_num:
                    wk_proj = round(s.get('appliedTotal', 0.0), 2)

            roto = fetch_rotowire_details(pid)
            pos_groups[pos].append({
                'id': pid,
                'name': p.get('fullName', 'Unknown'),
                'pos': pos,
                'pos_rank': pos_rank,
                'season_avg': season_avg,
                'ros_avg': ros_avg,
                'eff_ppg': eff_ppg,
                'rem_pts': rem_pts,
                'wk_pts': wk_pts,
                'wk_proj': wk_proj,
                'is_starter': is_starter,
                'slot_label': slot_label,
                'injury': inj,
                'adp': ctx.get('adp', 200.0),
                'headline': roto.get('headline', '') if roto.get('is_fresh_3d') else '',
                'story': roto.get('story', '') if roto.get('is_fresh_3d') else '',
                'is_fresh_3d': bool(roto.get('is_fresh_3d')),
            })

        # Sort each position group by caliber (eff_ppg desc, pos_rank asc)
        for pos in pos_groups:
            pos_groups[pos].sort(key=lambda x: (-x['eff_ppg'], x['pos_rank']))

        affected_positions = {}  # pos -> list of impacted player dicts
        workload_notes = []
        return_notes = []

        for pos, plist in pos_groups.items():
            for pl in plist:
                if not pl.get('is_fresh_3d') or not pl.get('headline'):
                    continue
                hl_low = pl['headline'].lower()
                st_low = pl['story'].lower()
                full_low = hl_low + " " + st_low

                if any(act in hl_low for act in activation_phrases):
                    continue

                # Check for fresh Week injury / IR / surgery fallout
                played_or_projected_this_wk = (pl['is_starter'] or pl['wk_proj'] >= 5.0 or pl['wk_pts'] > 0.0)
                newly_placed_on_ir = ("placed" in hl_low and "injured reserve" in hl_low and pl['eff_ppg'] >= 7.5)

                is_minor_bench_estimate = (
                    not pl['is_starter']
                    and pl['injury'] == 'QUESTIONABLE'
                    and pl['eff_ppg'] < 9.0
                    and any(mp in hl_low for mp in minor_practice_phrases)
                    and "pregame" not in full_low
                )

                if (
                    not is_minor_bench_estimate
                    and pl['injury'] not in ('ACTIVE', 'NORMAL', '')
                    and (played_or_projected_this_wk or newly_placed_on_ir)
                    and any(sev in full_low for sev in severity_phrases)
                ):
                    # Avoid treating multi-week pre-existing outs (who had 0 proj and weren't just placed on IR) as new injuries
                    if not played_or_projected_this_wk and not newly_placed_on_ir:
                        continue
                    affected_positions.setdefault(pos, []).append(pl)
                elif pl['is_starter'] and pl['pos_rank'] <= 10 and any(wk_p in hl_low for wk_p in workload_phrases):
                    workload_notes.append(pl)
                elif pl['wk_pts'] == 0.0 and pl['injury'] in ('OUT', 'INJURY_RESERVE', 'IR') and any(rp in hl_low for rp in return_phrases):
                    if pl['eff_ppg'] >= 8.0 or pl['pos_rank'] <= 55 or pl['adp'] <= 60.0:
                        return_notes.append(pl)

        if not affected_positions and not workload_notes and not return_notes:
            continue

        owner_lines = []

        def format_caliber(pl):
            pr_str = f"{pl['pos']}{pl['pos_rank']} Overall" if pl['pos_rank'] <= 120 else f"{pl['pos']} Depth"
            if pl['pos_rank'] <= 6 or pl['eff_ppg'] >= 17.5:
                tier = "🌟 ELITE TIER-1 CORNERSTONE"
            elif pl['pos_rank'] <= 15 or pl['eff_ppg'] >= 13.5:
                tier = f"🔥 HIGH-END {pl['pos']}1 STARTER"
            elif pl['pos_rank'] <= 28 or pl['eff_ppg'] >= 10.0:
                tier = f"⚡ CORE {pl['pos']}2 STARTER"
            elif pl['pos_rank'] <= 45 or pl['eff_ppg'] >= 7.5:
                tier = f"🧩 FLEX / DEPTH STARTER"
            else:
                tier = "ROTATIONAL BENCH PIECE"
            return (
                f"**{pl['name']}** (`{pr_str}` • `{pl['season_avg']} PPG` • "
                f"**`~{pl['rem_pts']} Expected Remaining Reg-Season Pts`** over final {rem_reg_weeks} wks • {tier})"
            )

        # 1. Process each position with fresh injury fallout + full positional depth audit
        for pos, hurt_list in affected_positions.items():
            all_at_pos = pos_groups[pos]
            total_cnt = len(all_at_pos)
            hurt_ids = {h['id'] for h in hurt_list}

            healthy_options = [
                x for x in all_at_pos
                if x['id'] not in hurt_ids and x['injury'] in ('ACTIVE', 'NORMAL', '') and x['slot_label'] != 'IR'
            ]
            other_sidelined = [
                x for x in all_at_pos
                if x['id'] not in hurt_ids and (x['injury'] not in ('ACTIVE', 'NORMAL', '') or x['slot_label'] == 'IR')
            ]

            for h in hurt_list:
                trade_tag = ""
                if h['name'] in traded_to_map:
                    from_o, to_o = traded_to_map[h['name']]
                    trade_tag = f" **[🚨 JUST ACQUIRED VIA TRADE FROM {from_o.upper()} THIS WEEK!]**"
                if already_reported_inj_ids and h['id'] in already_reported_inj_ids:
                    owner_lines.append(
                        f"  - 🚑 **Outlook — {format_caliber(h)}{trade_tag}**"
                    )
                else:
                    wk_ctx = (
                        f"Scored `{h['wk_pts']}` pts (Proj `{h['wk_proj']}`) as {owner}'s {h['slot_label']} in Week {week_num}"
                        if h['wk_proj'] > 0 or h['wk_pts'] > 0
                        else f"Placed on IR this week"
                    )
                    story_snip = h['story'].split('. ')[0] + "." if h['story'] else ""
                    owner_lines.append(
                        f"  - 🚑 **Injury & Timeline Report — {format_caliber(h)}{trade_tag}:** {wk_ctx}. "
                        f"*ESPN/Rotowire Intel:* {h['headline']} {story_snip}".strip()
                    )

            # Positional Depth & Vulnerability Audit
            req = required_starters.get(pos, 1)
            healthy_str = (
                ", ".join([f"**{x['name']}** (`{pos}{x['pos_rank']}`, `{x['season_avg']} PPG`)" for x in healthy_options])
                if healthy_options else "**NONE (0 healthy players left at this position!)**"
            )
            sidelined_str = ""
            if other_sidelined:
                s_parts = []
                for ox in other_sidelined:
                    ox_hl = ox['headline']
                    ret_hint = f" — *expected back Week {week_num + 1}!*" if "expected to be back" in ox_hl.lower() or "on track to return" in ox_hl.lower() else ""
                    s_parts.append(f"**{ox['name']}** (`{pos}{ox['pos_rank']}`, `{ox['season_avg']} PPG`, `{ox['injury']}`{ret_hint})")
                sidelined_str = f" | Other Sidelined {pos}s on Roster: {', '.join(s_parts)}"

            is_crisis = (
                len(healthy_options) < req
                or (pos == 'RB' and len(healthy_options) <= 1)
                or (pos == 'WR' and len(healthy_options) <= 2 and len(hurt_list) >= 2)
                or (pos == 'QB' and len(healthy_options) == 0)
            )
            if is_crisis:
                owner_lines.append(
                    f"  - 🚨 **{pos} Depth Alert for {owner} ({total_cnt} {pos}s Rostered, {len(healthy_options)} Healthy):** "
                    f"With {', '.join([h['name'] for h in hurt_list])} sidelined, {owner} is down to just **{len(healthy_options)} healthy {pos}(s)**: {healthy_str}{sidelined_str} — putting real pressure on waivers or trade talks before Week {week_num + 1}."
                )
            else:
                owner_lines.append(
                    f"  - 🛡️ **{pos} Depth Check ({total_cnt} Rostered, {len(healthy_options)} Healthy):** "
                    f"Available healthy {pos}s for {owner}: {healthy_str}{sidelined_str}."
                )

        # 2. Workload / Bye-week crunch notes for elite starters
        for wn in workload_notes:
            all_at_pos = pos_groups[wn['pos']]
            healthy_backups = [
                x for x in all_at_pos
                if x['id'] != wn['id'] and x['injury'] in ('ACTIVE', 'NORMAL', '') and x['slot_label'] != 'IR'
            ]
            other_out = [
                x for x in all_at_pos
                if x['id'] != wn['id'] and (x['injury'] not in ('ACTIVE', 'NORMAL', '') or x['slot_label'] == 'IR')
            ]
            hb_str = ", ".join([f"**{x['name']}** (`{wn['pos']}{x['pos_rank']}`, `{x['season_avg']} PPG`)" for x in healthy_backups]) or "None"
            oo_str = f" (while {', '.join([f'**{x[chr(110)+chr(97)+chr(109)+chr(101)]}** [`{x[chr(105)+chr(110)+chr(106)+chr(117)+chr(114)+chr(121)]}`]' for x in other_out])} remain sidelined)" if other_out else ""
            owner_lines.append(
                f"  - ⚠️ **Moving Forward Workload & Bye Alert — {format_caliber(wn)}:** {wn['headline']} "
                f"With {wn['name']} entering a Week {week_num + 1} bye{oo_str}, {owner}'s remaining healthy {wn['pos']} options are: {hb_str}."
            )

        # 3. Positive Return Rumors on Sidelined Stars
        already_mentioned_ids = {h['id'] for hlist in affected_positions.values() for h in hlist}
        for rn in return_notes:
            if rn['id'] in already_mentioned_ids:
                continue
            owner_lines.append(
                f"  - 📈 **Reinforcement Rumor — {format_caliber(rn)}:** {rn['headline']}"
            )

        if owner_lines:
            team_blocks.append(f"- **{owner} — Moving Forward Roster & Injury Outlook:**\n" + "\n".join(owner_lines))

    if not team_blocks:
        return ""

    out = "**🔮 Looking Ahead (Injury Fallout & Roster Depth):**\n"
    out += "\n".join(team_blocks) + "\n\n"
    return out


def generate_payload(season: int, week_num: int):
    print(f"📡 Fetching live ESPN data for Season {season}, Week {week_num}...")
    raw_data = fetch_espn_week_data(ESPN_LEAGUE_ID, str(season), week_num, ESPN_S2, ESPN_SWID)
    teams = parse_league_members_and_teams(raw_data)
    matchups, perfs, _ = analyze_week(raw_data, week_num)
    verified_quotes = get_verified_manager_quotes(week_num=week_num)
    detailed_chatter = harvest_detailed_discord_chatter(week_num=week_num)
    cookies = {"espn_s2": ESPN_S2, "SWID": ESPN_SWID}

    # Compute BOTH entering-the-week records (for Act 1 trades & Act 2 pre-game setup with ZERO spoilers!)
    # and post-week trajectories (for Act 2 outcomes & Act 3 standings/playoff picture).
    if week_num > 1:
        entering_trajectories = calculate_season_trajectories(raw_data, week_num - 1, teams)
    else:
        entering_trajectories = {
            tid: {
                'overall_w': 0, 'overall_l': 0, 'div_w': 0, 'div_l': 0,
                'points_for': 0.0, 'points_against': 0.0, 'pf_rank': 1, 'pa_rank': 1,
                'streak_str': 'N/A', 'streak_type': '', 'streak_cnt': 0,
                'results': [], 'scores': [], 'status_tag': 'SEASON OPENER',
            }
            for tid in teams
        }
    trajectories = calculate_season_trajectories(raw_data, week_num, teams)
    # Build fast player_context BEFORE trade analysis so Act 1 knows exact player caliber (PPG/pos_rank)
    # and injured/inactive incumbents on each manager's roster!
    pos_map_ctx = {1: 'QB', 2: 'RB', 3: 'WR', 4: 'TE', 5: 'K', 16: 'D/ST'}
    rem_reg_weeks = max(1, 14 - week_num)
    bfl_draft_map = fetch_league_draft_context(season, cookies)
    has_bfl_draft = bool(bfl_draft_map)
    player_context = {}
    for t in raw_data.get('teams', []):
        for entry in t.get('roster', {}).get('entries', []):
            pe = entry.get('playerPoolEntry', {})
            p_data = pe.get('player', {})
            pid = p_data.get('id')
            if pid:
                outlook = p_data.get('seasonOutlook', '')
                pos_id = p_data.get('defaultPositionId', 0)
                pos_name = pos_map_ctx.get(pos_id, 'FLEX')
                rat_0 = pe.get('ratings', {}).get('0', {})
                pos_rank = rat_0.get('positionalRanking', 999)
                total_rank = rat_0.get('totalRanking', 999)
                season_avg = 0.0
                season_pts = 0.0
                ros_avg = 0.0
                preseason_proj_avg = 0.0
                wk_prev_pts = 0.0
                ppr_draft_rank = (p_data.get('draftRanksByRankType') or {}).get('PPR', {}).get('rank', 999)
                for s in p_data.get('stats', []):
                    sid_str = str(s.get('id', ''))
                    if s.get('statSourceId') == 0 and s.get('scoringPeriodId') == 0 and s.get('seasonId') == season:
                        season_avg = round(s.get('appliedAverage', 0.0), 1)
                        season_pts = round(s.get('appliedTotal', 0.0), 1)
                    elif sid_str == f"12{season}" and s.get('statSourceId') == 1 and s.get('scoringPeriodId') == 0:
                        preseason_proj_avg = round(s.get('appliedAverage', 0.0), 1)
                    elif sid_str == f"10{season}" and s.get('statSourceId') == 1 and s.get('scoringPeriodId') == 0:
                        if s.get('appliedAverage', 0.0) > 0:
                            ros_avg = round(s.get('appliedAverage', 0.0), 1)
                    elif s.get('statSourceId') == 0 and s.get('scoringPeriodId') == week_num - 1 and s.get('seasonId') == season:
                        wk_prev_pts = round(s.get('appliedTotal', 0.0), 2)
                eff_avg = max(season_avg, ros_avg)
                d_info = bfl_draft_map.get(int(pid), {})
                drafter_tid = d_info.get('drafted_by_team_id')
                drafter_own = teams.get(drafter_tid, {}).get('owner', '') if drafter_tid else ''
                cur_tid = t.get('id')
                cur_own = teams.get(cur_tid, {}).get('owner', '') if cur_tid else ''
                player_context[pid] = {
                    'injury': p_data.get('injuryStatus', 'ACTIVE'),
                    'outlook': outlook,
                    'adp': p_data.get('ownership', {}).get('averageDraftPosition', 200.0),
                    'ppr_draft_rank': ppr_draft_rank,
                    'has_bfl_draft': has_bfl_draft,
                    'draft_pick': d_info.get('draft_pick'),
                    'draft_round': d_info.get('draft_round'),
                    'pos_draft_rank': d_info.get('pos_draft_rank'),
                    'drafted_by_team_id': drafter_tid,
                    'drafted_by_owner': drafter_own,
                    'owner_team_id': cur_tid,
                    'owner_name': cur_own,
                    'acquisition_type': entry.get('acquisitionType', ''),
                    'preseason_proj_avg': preseason_proj_avg,
                    'wk_prev_pts': wk_prev_pts,
                    'season_avg': season_avg,
                    'season_pts': season_pts,
                    'ros_avg': ros_avg or season_avg,
                    'expected_rem_pts': round(eff_avg * rem_reg_weeks, 1),
                    'pos_name': pos_name,
                    'pos_rank': pos_rank,
                    'total_rank': total_rank,
                    'tenure': ''
                }

    # Compute ENTERING-THE-WEEK Monte Carlo playoff odds BEFORE trade analysis so Act 1
    # knows every manager's exact pre-game Playoff % and Win/Loss leverage swing!
    entering_playoff_odds = (
        simulate_league_playoff_odds_from_espn(
            raw_data,
            week_num - 1,
            n_sims=4000,
            use_optimal_weekly_lineups=False,
            season=season,
        )
        if 2 <= week_num <= 14
        else {}
    )
    trades = fetch_league_trades(
        raw_data, week_num, season, cookies, teams, entering_trajectories,
        entering_week=week_num, player_context=player_context,
        entering_playoff_odds=entering_playoff_odds,
    )
    # Enrich player_context with exact trade provenance (`acquired_via_trade_week`, `acquired_from_owner`)
    # Match by BOTH player ID AND normalized player name, sorted chronologically so multi-hop
    # flips always credit the exact most recent trade partner who sent the player to their current owner!
    pids_by_norm_name = {}
    for _pid_k, _p_ctx in player_context.items():
        _nm_k = str(_p_ctx.get('name') or '').strip().lower()
        if _nm_k:
            pids_by_norm_name.setdefault(_nm_k, []).append(_pid_k)

    def _resolve_trade_pids(p_obj: dict) -> list:
        pid_direct = p_obj.get('id')
        if pid_direct in player_context:
            return [pid_direct]
        nm_key = str(p_obj.get('name') or '').strip().lower()
        return pids_by_norm_name.get(nm_key, [])

    for tr in sorted(trades, key=lambda x: (int(x.get('week') or 0), int(x.get('timestamp_ms') or 0))):
        tr_wk = int(tr.get('week') or 0)
        if tr_wk > week_num + 1:
            continue
        oa, ob = tr.get('owner_a', ''), tr.get('owner_b', '')
        for p_obj in tr.get('a_sends', []):
            for pid_t in _resolve_trade_pids(p_obj):
                if player_context[pid_t].get('owner_name') == ob:
                    player_context[pid_t]['acquired_via_trade_week'] = tr_wk
                    player_context[pid_t]['acquired_from_owner'] = oa
        for p_obj in tr.get('b_sends', []):
            for pid_t in _resolve_trade_pids(p_obj):
                if player_context[pid_t].get('owner_name') == oa:
                    player_context[pid_t]['acquired_via_trade_week'] = tr_wk
                    player_context[pid_t]['acquired_from_owner'] = ob
    playoff_odds = (
        simulate_league_playoff_odds_from_espn(
            raw_data,
            week_num,
            n_sims=10000,
            use_optimal_weekly_lineups=True,
            season=season,
        )
        if week_num <= 14
        else {}
    )
    h2h_through_week, _ = compile_all_time_h2h(ESPN_LEAGUE_ID, ESPN_S2, ESPN_SWID, current_season=season, up_to_week=week_num + 1)

    payload = f"# BFL (Beasts Football League) - Season {season}, Week {week_num} Scoreboard\n\n"
    
    # --- DYNAMIC STAKES INTELLIGENCE ---
    is_championship = (week_num == 17)
    is_playoffs = (week_num >= 15)
    
    if is_championship:
        stakes_header = "🚨 CRITICAL CONTEXT: THIS IS THE WEEK 17 BFL SUPER BOWL CHAMPIONSHIP & DRAFT LOTTERY FINALE! 🚨"
        stakes_desc = (
            "DO NOT talk about regular season standings, wins, or losses. This is Championship Week! "
            "Lead with an epic, headline deep-dive on the **BFL Super Bowl Championship Game** for The Jabroni Trophy and 1st-place payout, "
            "give proper respect to the **3rd Place Cash Payout Game**, AND cover the **Loser's Bracket Finals** with real stakes—remember that in the BFL, "
            "the **winner of the Loser's Bracket gets 1st choice of what draft pick they want next season (usually #1 overall), 2nd gets 2nd choice, and it follows that exact pattern down the bracket!**"
        )
    elif is_playoffs:
        round_lbl = "PLAYOFF QUARTERFINALS & LOSER'S BRACKET ROUND 1" if week_num == 15 else "PLAYOFF SEMIFINALS & LOSER'S BRACKET SEMIS"
        stakes_header = f"🚨 CRITICAL CONTEXT: WEEK {week_num} IS THE BFL {round_lbl}! 🚨"
        stakes_desc = (
            f"The 14-week regular season is over. Lead with the **WINNERS_BRACKET** win-or-go-home Championship games "
            f"(noting BFL's **NFL Dynamic Re-Seeding** where Seed #1 rests on a Week 15 Bye and faces the lowest surviving seed in Week 16 Semis). "
            f"Then dedicate a sharp segment to the **Loser's Bracket (9 non-playoff teams)**—never call it meaningless! In the BFL, the **winner of the Loser's Bracket earns 1st choice of next year's draft slot (usually #1 overall), 2nd gets 2nd choice, and it follows that pattern down the order!**"
        )
    elif week_num == 14:
        stakes_header = "🚨 CRITICAL CONTEXT: WEEK 14 IS THE REGULAR SEASON FINALE! 🚨"
        stakes_desc = (
            "This is the final regular-season week! All 7 playoff spots (#1 Seed Bye, 4 Division Crowns, 3 Wild Cards) and all 9 Loser's Bracket spots are now locked in. "
            "Highlight who clinched, who got eliminated into the Loser's Bracket (fighting for 1st choice of next year's draft pick—usually #1 overall!), and preview next week's Week 15 Quarterfinals!"
        )
    else:
        stakes_header = f"🚨 WEEK {week_num} PLAYOFF PUSH & CLINCHING WATCH 🚨"
        stakes_desc = (
            "Every win and loss now shapes division crowns, the #1 Seed First-Round Bye, and the 7-team playoff cutline. "
            "Explicitly note which teams have **clinched playoffs/divisions/Bye** versus teams mathematically **eliminated into the Loser's Bracket** (where winning earns 1st choice of next year's draft pick, usually #1 overall)."
        )

    payload += "## 🎙️ HOST INSTRUCTIONS & SHOW IDENTITY\n"
    payload += "You are hosting the 'Tuesday Morning Hangover', the premier fantasy football post-game podcast for the Beasts Football League (BFL).\n"
    payload += "Hosts: Chris & Dave. Style: Natural, high-energy, genuinely funny conversational sports-talk banter—like two sharp co-hosts who know this league inside and out hanging out at a sports desk (think Bill Simmons / Dan Le Batard meets SportsCenter).\n\n"
    
    themes = {
        1: "Overreactions and Panic. Everyone is freaking out over Week 1.",
        2: "Adjustments. Who was a one-week wonder and who is actually good?",
        3: "Early Season Identity. Teams are starting to show who they really are.",
        4: "The Quarter Mark. Time to start worrying if you have a losing record.",
        5: "The Mid-Quarter Reckoning: The Sole Undefeated, The 4-Way West Deadlock, and Blockbuster Trades!",
        6: "Separation. Contenders are pulling away from pretenders.",
        7: "Mid-Season Check-In. The playoff picture is taking shape.",
        8: "Trade Deadline Looming. Teams are getting desperate.",
        9: "The Second Half Push. Every win is critical now.",
        10: "Playoff Push. The margin for error is gone.",
        11: "Crunch Time. Heartbreaks and miracles.",
        12: "Thanksgiving Week. Feasting on opponents or starving for wins.",
        13: "The Penultimate Week. The playoff bubble is bursting.",
        14: "The Regular Season Finale. Win and in. Do or die.",
    }
    weekly_theme = themes.get(week_num, "Playoff Survival. Win or go home.")
    if is_championship: weekly_theme = "THE CHAMPIONSHIP. Legacy, pressure, and hoisting The Jabroni."
    
    payload += f"**THIS WEEK'S PODCAST THEME:** {weekly_theme}\n\n"

    # --- SHOW COLD OPEN & CONVERSATIONAL FLOW ---
    payload += "### 📺 OPENING & CONVERSATIONAL FLOW (NO SPOILERS UP FRONT!):\n"
    payload += "- **Clean Broadcast Open (Skip the Hypotheticals):** Open naturally like a real sports radio show—'Welcome to the Week {wk} edition of the Tuesday Morning Hangover, I'm Chris alongside Dave...'—with a quick 2-sentence tease of the week's drama before diving straight in. Skip cliché rhetorical intros ('Imagine scoring...').\n".format(wk=week_num)
    payload += "- **Spoiler-Free Show Order (~20–30 Minutes Total):**\n"
    payload += f"  1. **Intro & Trade Desk:** Clean desk welcome and trade coverage scaled to this week's actual activity (brisk 60–90s if 0–1 minor trades; full multi-minute deep dive with Discord reactions/controversy if multiple trades or deadline drama happened!) without spoiling game results or updated standings.\n"
    payload += f"  2. **All 8 Matchups (~16–22 mins):** Cover all 8 matchups organically before zooming out to the league-wide standings.\n"
    payload += f"  3. **Post-Week {week_num} Standings, Playoff Picture & Week {week_num + 1} Preview (~4–6 mins):** Once all 8 results are in, unpack the 4 division races, H2H/PF tiebreakers, 7-team Wild Card cutline, Monte Carlo playoff odds, and next week's matchups.\n\n"
    payload += "- **Keep Every Matchup Organic (Don't Read Off a Checklist!):**\n"
    payload += "  - **Vary Your Entry Point:** Do NOT walk through every matchup in the exact same robotic sequence. Let the biggest storyline drive each segment—lead with a wild Monday Night swing in one game, an injury heartbreaker in the next, an embarrassing bench call in another, or hilarious Discord trash talk.\n"
    payload += "  - **Natural Roasting vs. Injury Luck (Show, Don't Meta-Explain):** When an owner leaves points on the bench that cost them a close game, gets torched by a bust, or talks smack in Discord before losing, rib them naturally as part of the banter—and when a starter exits mid-game with an injury, react like normal fans ('brutal break losing Drake Maye early'). **NEVER** announce or explain the criteria on air (never say things like 'and we shouldn't roast him because this wasn't a blunder' or 'now here's someone we ARE allowed to roast'). Let the comedy and empathy flow naturally.\n"
    payload += "  - **Weave Details Seamlessly:** Blend the timestamped Discord quotes, Live Desk probability swings, ADP/preseason surprises, 3-game trends, and Looking Ahead injury/depth notes directly into the back-and-forth wherever they fit best.\n\n"

    # --- SHOW FACTS & GUARDRAILS ---
    payload += "### ⚡ FACTUAL GUARDRAILS & BROADCAST NOTES:\n"
    payload += f"1. **Refer to This Document as the 'Scoreboard'** (never 'Data Sheet').\n"
    payload += "2. **Injury Accuracy & 3-Day Recency:** All starters across all 16 teams were active at kickoff this week. Never invent a mid-game injury unless it is noted under `🩹 In-Game Injury`, and stick strictly to fresh injury news from the last 2–3 days (already filtered into this Scoreboard—skip old multi-week IR storylines).\n"
    
    # Dynamic continuity highlights
    undefeated_teams = [t['owner'] for t in teams.values() if trajectories[t['id']]['overall_l'] == 0]
    winless_teams = [t['owner'] for t in teams.values() if trajectories[t['id']]['overall_w'] == 0]
    continuity_snippets = []
    if undefeated_teams:
        continuity_snippets.append(f"{', '.join(undefeated_teams)} remaining undefeated")
    if winless_teams:
        continuity_snippets.append(f"{', '.join(winless_teams)} still searching for win #1")
    continuity_str = f" Focus on the live {season} Week {week_num} storylines rather than repeating static owner bios from scratch (" + (", ".join(continuity_snippets) if continuity_snippets else "the tight playoff and division races taking shape") + ").\n"
    payload += f"3. **Episodic Continuity:**{continuity_str}"
    payload += "4. **Respect Discord Quote Timing:** Each Discord quote carries its `[Day Time CT | Slate Window]` tag—don't treat a Thursday pre-game message as a Sunday reaction, and frame mid-game panic/reverse-jinxes against how the matchup actually ended.\n"
    payload += "5. **Player Tenure (Current Season is 2026):** Check each player's tenure tag (`[2nd-Year Sophomore]`, `[3rd-Year Player]`, etc.)—guys like Luther Burden III, Colston Loveland, Tyler Warren, Jeremiyah Love, and Quinshon Judkins are sophomores, not rookies. Only `[Rookie (1st Year, Class of 2026)]` players are rookies.\n"
    payload += "6. **Central Time Zone:** All times in the Scoreboard are Central Time (CT).\n"
    
    # Dynamic Luck Directive
    pt_callouts = [f"{teams[tid]['owner']} ({tr['overall_w']}-{tr['overall_l']} with {round(tr['points_for'], 1)} PF, #{tr['pf_rank']} scoring)" for tid, tr in trajectories.items() if tr['overall_w'] > tr['overall_l'] and tr['pf_rank'] >= 10]
    unlucky_callouts = [f"{teams[tid]['owner']} ({tr['overall_w']}-{tr['overall_l']} despite {round(tr['points_for'], 1)} PF, #{tr['pf_rank']} scoring)" for tid, tr in trajectories.items() if tr['overall_w'] <= tr['overall_l'] and tr['pf_rank'] <= 6]
    gauntlet_callouts = [f"{teams[tid]['owner']} ({round(tr['points_against'], 1)} PA, #{tr['pa_rank']} schedule)" for tid, tr in trajectories.items() if tr['pa_rank'] <= 2]
    
    payload += "7. **Pronunciations & League Nicknames:**\n"
    payload += "   - **The Jabroni Trophy:** Pronounced *'Jah-BRO-nee'* (the coveted league championship trophy).\n"
    payload += "   - **Saagar Gupta:** Pronounced *'SAH-gar'* (also known as 'King Gupta').\n"
    payload += "   - **rej hoxha:** Pronounced *'Ray'* (first name Rej is spoken like Ray).\n"
    payload += "   - **Shawn Lukose:** Last name pronounced *'Luke-ose'* (4-time BFL GOAT).\n"
    payload += "   - **Shawn Ullenbrauck:** Commonly called by his league nickname **'Thor'** or 'Shawn U'.\n"
    payload += "   - **Nael Ahmed:** Pronounced *'Nile'*.\n"
    payload += "   - **Samran Mirza:** Pronounced *'Sum-rahn'*.\n"
    payload += "   - **Dino Davros:** Pronounced *'Dee-no'*.\n"
    payload += "   - **Daniel Kruszewski:** Last name pronounced *'Cruise-sheff-skee'* (or 'Dan' / 'DTM').\n"
    payload += "   - **Adam Olen:** Often called by his nickname **'AMO'** (pronounced *'Ammo'*).\n"
    payload += "   - **Alex Kite:** Often called by his nickname **'Shooter'**.\n"
    payload += "   - **Mykonos Minotaurs (Nick Christus):** Pronounced *'Mee-ko-nos'*.\n\n"

    # Filter trades strictly to the last week (since last Tuesday morning: week_num or week_num + 1)
    recent_weeks = [week_num, week_num + 1]
    recent_trades = [tr for tr in trades if tr.get('week') in recent_weeks]
    roster_moves = fetch_recent_roster_moves(raw_data, week_num, season, cookies, teams)

    # Pre-build Act 3 Standings, Playoff Bracket, Monte Carlo Odds, Momentum & Scoring Summary
    # so seed_map is available inside each matchup while the full Standings & Playoff Bracket
    # sections are placed AFTER all 8 matchups in Act 3 (preventing any pre-matchup spoilers!).
    seed_map, live_playoff_md = compute_live_playoff_picture(
        raw_data, week_num, teams, trajectories, playoff_odds, entering_playoff_odds=entering_playoff_odds
    )
    # Build live division ranks & current-season pace stats for obscure 18-year tidbits
    _div_groups: dict = {}
    for _tid, _t in teams.items():
        _tr = trajectories.get(_tid, {})
        _div_groups.setdefault(_t.get("division", ""), []).append(
            (_t["owner"], int(_tr.get("overall_w", 0)), int(_tr.get("overall_l", 0)), float(_tr.get("points_for", 0.0)))
        )
    current_season_stats: dict = {}
    for _div_nm, _entries in _div_groups.items():
        _entries.sort(key=lambda x: (-x[1], -x[3]))
        for _drk, (_own_d, _w_d, _l_d, _pf_d) in enumerate(_entries, 1):
            current_season_stats[_own_d] = {
                "wins": _w_d,
                "losses": _l_d,
                "ppg": round(_pf_d / max(1, week_num), 2),
                "div_rank": _drk,
                "seed": (seed_map.get(_own_d) or {}).get("seed", 99),
            }
    owner_legacy, playoff_h2h, act3_legacy_md = build_bfl_legacy_stakes_profiles(
        season,
        week_num,
        playoff_odds,
        seed_map,
        current_season_stats=current_season_stats,
        entering_playoff_odds=entering_playoff_odds,
    )
    playoff_bracket_md = build_bfl_playoff_bracket_summary(raw_data, week_num, teams, seed_map, matchups)

    if playoff_bracket_md and "\n" in live_playoff_md:
        hdr_line, rest_md = live_playoff_md.split("\n", 1)
        act3_standings_md = "\n" + hdr_line + "\n\n" + playoff_bracket_md + rest_md
    else:
        act3_standings_md = "\n" + live_playoff_md + ("\n" + playoff_bracket_md if playoff_bracket_md else "")
    if act3_legacy_md:
        act3_standings_md += "\n" + act3_legacy_md

    if playoff_odds:
        act3_standings_md += f"## 🎲 10,000-SIMULATION PLAYOFF ODDS, BYE RACE & LEVERAGE STAKES (ENTERING WEEK {week_num + 1})\n"
        act3_standings_md += "*Weave these real Monte Carlo percentages into your Act 3 Standings & Playoff Bracket breakdown and your Week " + str(week_num + 1) + " must-win leverage preview:*\n\n"
        sorted_po = sorted(playoff_odds.values(), key=lambda x: (x['playoff_pct'], x['top3_payout_pct'], x['pf']), reverse=True)
        for rank, r in enumerate(sorted_po, 1):
            why_txt = (seed_map.get(r['owner']) or {}).get('odds_driver', '')
            why_bit = f" | *Why:* {why_txt}" if why_txt else ""
            act3_standings_md += (
                f"- **#{rank} {r['owner']} ({r['record']}, {r['division']}):** "
                f"**{r['playoff_pct']}% Playoff Odds** | {r['div_title_pct']}% Div Title | {r['bye_pct']}% #1 Seed Bye | {r['champ_pct']}% Ring | "
                f"Week {week_num + 1} vs {r['next_opp']}: Win ➡️ `{r['win_po_pct']}%` / Loss ➡️ `{r['loss_po_pct']}%` (**±{r['leverage_swing']}% Leverage Swing**) | "
                f"Loser's Bracket #1 Draft Pick Odds: {r['draft_choice_fav_pct']}%{why_bit}\n"
            )
        act3_standings_md += "\n"

    # --- SEASON TRAJECTORIES & MOMENTUM (FOR ACT 3) ---
    act3_standings_md += "## 📈 LEAGUE MOMENTUM & TRAJECTORIES (POST-WEEK " + str(week_num) + ")\n"
    act3_standings_md += "### 🔥 Surging Teams (On Fire):\n"
    surging_items = []
    for tid, tr in sorted(trajectories.items(), key=lambda x: (x[1]['streak_cnt'], x[1]['overall_w']), reverse=True):
        if tr['streak_type'] == 'W' and tr['streak_cnt'] >= 2:
            surging_items.append(f"- **{teams[tid]['owner']} ({tr['overall_w']}-{tr['overall_l']}, {tr['streak_str']}):** Won {tr['streak_cnt']} straight ({round(tr['points_for'], 1)} PF, Rank #{tr['pf_rank']}).")
    if surging_items:
        act3_standings_md += "\n".join(surging_items) + "\n\n"
    else:
        act3_standings_md += "- No teams currently on a 2+ game winning streak.\n\n"
    
    act3_standings_md += "### 🧊 Teams in Freefall (Losing Skids):\n"
    freefall_items = []
    for tid, tr in sorted(trajectories.items(), key=lambda x: (x[1]['streak_cnt'], -x[1]['overall_w']), reverse=True):
        if tr['streak_type'] == 'L' and tr['streak_cnt'] >= 2:
            freefall_items.append(f"- **{teams[tid]['owner']} ({tr['overall_w']}-{tr['overall_l']}, {tr['streak_str']}):** Dropped {tr['streak_cnt']} straight ({round(tr['points_for'], 1)} PF, Rank #{tr['pf_rank']}; {round(tr['points_against'], 1)} PA, Rank #{tr['pa_rank']} hardest).")
    if freefall_items:
        act3_standings_md += "\n".join(freefall_items) + "\n\n"
    else:
        act3_standings_md += "- No teams currently on a 2+ game losing skid.\n\n"

    # --- LEAGUE-WIDE POINTS RANKINGS & SCORING SUMMARY (FOR ACT 3) ---
    act3_standings_md += "## 📊 LEAGUE-WIDE SCORING & POINTS SUMMARY (POST-WEEK " + str(week_num) + ")\n"
    act3_standings_md += "*Analytical reference for Act 3 (after all matchups are covered): Quick data comparison of total points scored (PF) versus points allowed (PA).*\n\n"
    act3_standings_md += "| Rank | Owner | Team | Record | Points For (Avg PPG) | Points Against (Opp PPG) | Scoring Profile |\n"
    act3_standings_md += "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
    
    all_teams_by_pf = sorted(teams.values(), key=lambda t: trajectories[t['id']]['points_for'], reverse=True)
    for rank, t in enumerate(all_teams_by_pf, 1):
        tr = trajectories[t['id']]
        avg_ppg = tr['points_for'] / week_num
        opp_ppg = tr['points_against'] / week_num
        
        if tr['overall_w'] < tr['overall_l'] and rank <= 5:
            diagnosis = "⚡ **HIGH SCORER / UNLUCKY** (Top 5 Scoring, Losing Record)"
        elif tr['overall_w'] > tr['overall_l'] and rank >= 12:
            diagnosis = "🍀 **LOW SCORER / WINNING** (Bottom 5 Scoring, Winning Record)"
        elif tr['pa_rank'] <= 2 and tr['overall_w'] <= 2:
            diagnosis = "💀 **TOUGH SCHEDULE** (Faced Top 2 Most Points in BFL)"
        elif tr['overall_l'] == 0:
            diagnosis = f"👑 **THE UNDEFEATED LEADER** (Rank #{rank} Scoring, {tr['overall_w']}-{tr['overall_l']})"
        else:
            diagnosis = "⚖️ Balanced Matchups"
            
        act3_standings_md += f"| #{rank} | **{t['owner']}** | {t['name']} | **{tr['overall_w']}-{tr['overall_l']}** | {round(tr['points_for'], 1)} ({round(avg_ppg, 1)} PPG) | {round(tr['points_against'], 1)} ({round(opp_ppg, 1)} PPG) | {diagnosis} |\n"
    act3_standings_md += "\n"
    
    act3_standings_md += "### 🗣️ TALKING POINTS ON POINTS & SCORING:\n"
    if pt_callouts:
        act3_standings_md += f"- **Low-Scoring Winning Teams:** {', '.join(pt_callouts)}. Winning with clutch defense and low-scoring dogfights!\n"
    if unlucky_callouts:
        act3_standings_md += f"- **High-Scoring Losing Teams:** {', '.join(unlucky_callouts)}. Scoring big points but running into high opponent totals.\n"
    if gauntlet_callouts:
        act3_standings_md += f"- **Hardest Schedules:** {', '.join(gauntlet_callouts)}. Opponents are putting up big totals against them.\n\n"

    # Separate trade-desk Discord chatter & controversy BEFORE Act 1 so it fuels the Trade Desk debate
    # instead of getting buried or duplicated inside Act 2 matchups!
    trade_desk_chatter, matchup_discord_chatter = (
        extract_trade_desk_discord_chatter(detailed_chatter, recent_trades)
        if detailed_chatter
        else ([], [])
    )

    # --- ACT 1: THIS WEEK'S TRANSACTIONS (DYNAMICALLY SCALED TO TRADE VOLUME & CONTROVERSY!) ---
    if recent_trades or roster_moves:
        n_tr = len(recent_trades)
        if n_tr >= 3 or (n_tr >= 1 and len(trade_desk_chatter) >= 3):
            payload += f"## 🔄 ACT 1: TRADE DEADLINE FRENZY & LEAGUE CONTROVERSY ({n_tr} TRADES THIS WEEK — GIVE THIS REAL AIRTIME!)\n"
            payload += (
                "*BIG TRADE WEEK: Do NOT rush through these trades! Unpack the major deals, explain each manager's real roster/playoff motive using ONLY their entering-Week-"
                f"{week_num} records (no game score spoilers!), and dive directly into the Discord controversy, collusion/fairness complaints, and Trade Commission debate below!*\n\n"
            )
        else:
            payload += "## 🔄 ACT 1: THIS WEEK'S TRANSACTIONS (TIGHT TRADE DESK BEFORE DIVING INTO MATCHUP #1)\n"
            payload += "*Keep this crisp and punchy right after your cold open! Only trades from the last 7 days are listed here. Do NOT spoil any game scores or post-week standings yet—then jump straight into Matchup #1!*\n\n"
        if recent_trades:
            # Explicit per-owner trade tally so hosts NEVER miscount how many trades a manager made!
            _tr_counts: dict = {}
            for _t in recent_trades:
                for _o in (_t.get('owner_a'), _t.get('owner_b')):
                    if _o:
                        _tr_counts[_o] = _tr_counts.get(_o, 0) + 1
            if _tr_counts:
                _tally_str = ", ".join(
                    f"**{o}** ({c} trade{'s' if c != 1 else ''})"
                    for o, c in sorted(_tr_counts.items(), key=lambda kv: (-kv[1], kv[0]))
                )
                payload += f"**📊 Exact Trade Tally This Week ({len(recent_trades)} total):** {_tally_str}\n\n"
            for tr in recent_trades:
                payload += format_in_depth_trade(tr)
        if trade_desk_chatter:
            payload += "### 🔥 DISCORD TRADE DESK CONTROVERSY, COMPLAINTS & LEAGUE REACTIONS:\n"
            payload += "*Real timestamped Discord reactions to this week's trades—quote these directly and debate the fairness/collusion/deadline arguments on air!*\n"
            for td in trade_desk_chatter[-16:]:
                payload += format_contextual_discord_entry(td) + "\n"
            payload += "\n"
        if roster_moves:
            payload += "### 📋 Minor Free Agent Pickups (Quick Passing Mention Only):\n"
            for rm in roster_moves[:4]:
                payload += f"- {rm}\n"
            payload += "\n"

    # Fetch official NFL experience, draft tenure, and Rotowire news in parallel for all active players
    # (core `player_context` dict was already built above for roster-aware Act 1 trade analysis)
    from concurrent.futures import ThreadPoolExecutor
    all_pids = list(player_context.keys())
    with ThreadPoolExecutor(max_workers=12) as executor:
        tenures = list(executor.map(fetch_athlete_tenure, all_pids))
        list(executor.map(fetch_rotowire_details, all_pids))
    for pid, ten in zip(all_pids, tenures):
        player_context[pid]['tenure'] = ten
    save_tenure_cache()

    # Extract per-matchup Live Game Desk swings & map owner quotes with conversation-aware attribution
    per_matchup_live, full_live_desk_md = extract_live_desk_by_matchup(season, week_num, matchups)
    raw_per_matchup_chatter = attribute_discord_chatter_to_matchups(matchup_discord_chatter, matchups, perfs, recent_trades=recent_trades) if matchup_discord_chatter else {}
    # Deduplicate global/multi-matchup Discord quotes so the exact same joke or manifesto
    # is NEVER repeated across 3–4 separate matchup segments!
    per_matchup_chatter = {}
    if raw_per_matchup_chatter:
        msg_candidates: dict = {}
        ordered_pairs = [tuple(sorted([m['winner']['owner'], m['loser']['owner']])) for m in matchups]
        for pk in ordered_pairs:
            for d in raw_per_matchup_chatter.get(pk, []):
                m_key = d.get("id") or (d.get("author", ""), d.get("timestamp_ct", ""), (d.get("text") or "")[:80])
                msg_candidates.setdefault(m_key, []).append((pk, d))
        chosen_pair_for_msg: dict = {}
        for m_key, cands in msg_candidates.items():
            if len(cands) == 1:
                chosen_pair_for_msg[m_key] = cands[0][0]
            else:
                best_pk, best_score = cands[0][0], -1
                for pk, d in cands:
                    sc = 0
                    spk = d.get("author", "")
                    note = ((d.get("attribution_notes") or {}).get(pk, "") or "").lower()
                    if spk in pk:
                        sc += 2
                    if "player" in note or "reply" in note or "direct" in note:
                        sc += 3
                    if sc > best_score:
                        best_score = sc
                        best_pk = pk
                chosen_pair_for_msg[m_key] = best_pk
        for pk in ordered_pairs:
            kept = []
            seen_local = set()
            for d in raw_per_matchup_chatter.get(pk, []):
                m_key = d.get("id") or (d.get("author", ""), d.get("timestamp_ct", ""), (d.get("text") or "")[:80])
                if chosen_pair_for_msg.get(m_key) == pk and m_key not in seen_local:
                    seen_local.add(m_key)
                    kept.append(d)
            per_matchup_chatter[pk] = kept
    quotes_by_owner = {}
    if verified_quotes:
        for q in verified_quotes:
            q_owner = q['header'].rstrip(':').strip()
            quotes_by_owner[q_owner] = q['desc']

    # --- MATCHUPS & BOX SCORES (ACT 2: CORE OF THE EPISODE) ---
    payload += f"## 🏈 ACT 2: WEEK {week_num} MATCHUPS, OWNER CHATTER & BOX SCORES\n"
    payload += "*Lead each matchup with its biggest storyline and let the stats, quotes, injuries, and teasing flow organically in conversation.*\n\n"
    seen_owners = set()
    history_str = "## 📚 LEAGUE LORE & OWNER CONTEXT (MINIMAL RECAP)\n"
    
    memory_file = Path(__file__).resolve().parent / f"podcast_memory_{season}.json"
    if memory_file.exists():
        with open(memory_file, 'r') as mf:
            podcast_memory = json.load(mf)
    else:
        podcast_memory = {"lore_mentioned": []}

    for idx_m, m in enumerate(matchups, 1):
        w = m['winner']
        l = m['loser']
        if isinstance(w, dict):
            w_team = teams.get(w['id'], {})
            l_team = teams.get(l['id'], {})
            w_tr = trajectories.get(w['id'], {})
            l_tr = trajectories.get(l['id'], {})
            
            w_ent = entering_trajectories.get(w['id'], {})
            l_ent = entering_trajectories.get(l['id'], {})
            w_ent_streak = f", Streak: {w_ent.get('streak_str')}" if w_ent.get('streak_str') and w_ent.get('streak_str') != 'N/A' else ""
            l_ent_streak = f", Streak: {l_ent.get('streak_str')}" if l_ent.get('streak_str') and l_ent.get('streak_str') != 'N/A' else ""
            w_ent_rec = f"Entering Week {week_num}: {w_ent.get('overall_w', 0)}-{w_ent.get('overall_l', 0)}{w_ent_streak}"
            l_ent_rec = f"Entering Week {week_num}: {l_ent.get('overall_w', 0)}-{l_ent.get('overall_l', 0)}{l_ent_streak}"
            w_post_rec = f"{w_tr.get('overall_w', 0)}-{w_tr.get('overall_l', 0)}, Streak: {w_tr.get('streak_str', 'N/A')}"
            l_post_rec = f"{l_tr.get('overall_w', 0)}-{l_tr.get('overall_l', 0)}, Streak: {l_tr.get('streak_str', 'N/A')}"
            
            div_tag = " [💥 DIVISIONAL RIVALRY]" if (week_num <= 14 and w_team.get('division') == l_team.get('division')) else ""
            po_cls = classify_bfl_playoff_matchup(m, week_num, seed_map, raw_data.get('schedule', []), teams)
            bracket_tag = f" [{po_cls['badge']}]" if po_cls.get('badge') else ""
            total_m = len(matchups)

            payload += f"### 🏟️ MATCHUP #{idx_m} OF {total_m}: {w['owner']} ({w_ent_rec}) vs {l['owner']} ({l_ent_rec}){bracket_tag}{div_tag}\n"
            if po_cls.get('stakes'):
                payload += f"**Bracket Stakes ({po_cls['category'].upper()}):** {po_cls['stakes']}\n"
            payload += f"**Result:** {w['owner']} ({w['name']}, moves to {w_post_rec}) def. {l['owner']} ({l['name']}, drops to {l_post_rec})\n"
            payload += f"**Final Score:** {max(m['away_score'], m['home_score'])} to {min(m['away_score'], m['home_score'])} (Margin: {m['margin']})\n"
            payload += f"{build_completed_matchup_h2h_tidbit(w['owner'], l['owner'], h2h_through_week, season, week_num)}\n"

            # Playoff Seed, Division Standings & Monte Carlo Odds context for both owners right inside the matchup
            w_std = standardize_name(w['owner'])
            if w_std.lower() == 'rej hoxha': w_std = 'rej hoxha'
            l_std = standardize_name(l['owner'])
            if l_std.lower() == 'rej hoxha': l_std = 'rej hoxha'
            w_po = playoff_odds.get(w_std, {})
            l_po = playoff_odds.get(l_std, {})
            w_s = seed_map.get(w['owner'], {})
            l_s = seed_map.get(l['owner'], {})
            if w_po and l_po and week_num <= 14:
                w_why = f" *(Why: {w_s['odds_driver']})*" if w_s.get('odds_driver') else ""
                l_why = f" *(Why: {l_s['odds_driver']})*" if l_s.get('odds_driver') else ""
                payload += (
                    f"**🏆 Playoff Picture Impact:** "
                    f"**{w['owner']}** moves to **{w_s.get('role', 'Contender')}** (**{w_po['playoff_pct']}% Playoff Odds**, {w_po['div_title_pct']}% {w_team.get('division', '')} Title, {w_po['bye_pct']}% #1 Bye){w_why} | "
                    f"**{l['owner']}** sits at **{l_s.get('role', 'Chaser')}** (**{l_po['playoff_pct']}% Playoff Odds**, {l_po['div_title_pct']}% {l_team.get('division', '')} Title, {l_po['bye_pct']}% #1 Bye){l_why}\n"
                )
            elif week_num >= 15:
                payload += (
                    f"**🏆 Seed Context:** "
                    f"**{w['owner']}** (Reg-Season Seed #{w_s.get('seed', '?')}, {w_s.get('div_name', '')}) vs "
                    f"**{l['owner']}** (Reg-Season Seed #{l_s.get('seed', '?')}, {l_s.get('div_name', '')})\n"
                )
            payload += "\n"

            # Inject 18-Year Legacy, Droughts & Postseason Revenge Context RIGHT AT THE TOP of the matchup!
            legacy_blk = format_matchup_legacy_block(w['owner'], l['owner'], owner_legacy, playoff_h2h)
            if legacy_blk:
                payload += legacy_blk

            # Inject Live Game Desk Swings for THIS matchup directly here!
            pair_key = tuple(sorted([w['owner'], l['owner']]))
            m_live_bullets = per_matchup_live.get(pair_key, [])
            if m_live_bullets:
                payload += "**⚡ Live Game Desk Swings:**\n"
                for lb in m_live_bullets:
                    payload += f"{lb}\n"
                payload += "\n"

            # Inject Owner Quotes & Timestamped Discord Context for THIS matchup directly here!
            w_pts_fin = max(m['away_score'], m['home_score'])
            l_pts_fin = min(m['away_score'], m['home_score'])
            matchup_quote_lines = []
            if per_matchup_chatter:
                for d in per_matchup_chatter.get(pair_key, []):
                    matchup_quote_lines.append(
                        format_contextual_discord_entry(d, w['owner'], l['owner'], w_pts_fin, l_pts_fin)
                    )
            else:
                for m_own in [w['owner'], l['owner']]:
                    if m_own in quotes_by_owner:
                        matchup_quote_lines.append(f"- **💬 {m_own} (in Discord this week):** *{quotes_by_owner[m_own]}*")

            if matchup_quote_lines:
                payload += "**🎤 Discord Chatter & Owner Quotes:**\n"
                payload += "\n".join(matchup_quote_lines) + "\n\n"
            
            w_perf = perfs[w['id']]
            l_perf = perfs[l['id']]
            
            # Identify verified in-game injuries that curtailed a starter's Week score (< 8.0 pts)
            matchup_injuries = []
            for s in w_perf.get('starters', []) + l_perf.get('starters', []):
                inj = detect_in_game_injury(s, player_context)
                if inj:
                    s_owner = w['owner'] if s in w_perf.get('starters', []) else l['owner']
                    matchup_injuries.append((s_owner, s, inj))

            if matchup_injuries:
                payload += "**🩹 In-Game Injury:**\n"
                for s_owner, s, inj in matchup_injuries:
                    pr_lbl = f" (`{inj['pos_name']}{inj['pos_rank']} Overall`, `{inj['season_avg']} PPG`, `~{inj['expected_rem_pts']} Expected Remaining Reg-Season Pts`)" if inj.get('pos_rank', 999) <= 120 else ""
                    payload += f"- **{s['name']}**{pr_lbl} ({s_owner}'s starter — `{inj['pts']}` pts on `{inj['proj']}` proj): Exited early due to injury. {inj['headline']} {inj['story'][:200]}...\n"
                payload += "\n"

            # Inject Moving Forward: Injury Fallout, Player Caliber, Timelines & Positional Depth Analysis (when relevant)
            reported_inj_ids = {s.get('id') for _, s, _ in matchup_injuries if s.get('id')}
            moving_forward_md = build_matchup_moving_forward_intel(
                w['id'], l['id'], teams, raw_data, player_context, week_num,
                recent_trades=recent_trades,
                already_reported_inj_ids=reported_inj_ids,
            )
            if moving_forward_md:
                payload += moving_forward_md

            # Top Performers
            w_starters = sorted(w_perf.get('starters', []), key=lambda x: x['pts'], reverse=True)
            l_starters = sorted(l_perf.get('starters', []), key=lambda x: x['pts'], reverse=True)
            
            payload += "**Winner's Top 3 Starters:**\n"
            for p in w_starters[:3]:
                ctx = player_context.get(p['id'], {'outlook': ''})
                roto = fetch_rotowire_details(p['id'])
                payload += f"- {format_player_string(p, player_context)}\n"
                payload += build_player_intelligence_tidbit(p, player_context, roto, week_num=week_num)
                if ctx['outlook']: payload += f"  *Season Outlook:* {ctx['outlook']}\n"
                if roto.get('spin'): payload += f"  *Recent News & Spin:* {roto['spin']}\n"
            
            payload += "\n**Loser's Top 3 Starters:**\n"
            for p in l_starters[:3]:
                ctx = player_context.get(p['id'], {'outlook': ''})
                roto = fetch_rotowire_details(p['id'])
                payload += f"- {format_player_string(p, player_context)}\n"
                payload += build_player_intelligence_tidbit(p, player_context, roto, week_num=week_num)
                if ctx['outlook']: payload += f"  *Season Outlook:* {ctx['outlook']}\n"
                if roto.get('spin'): payload += f"  *Recent News & Spin:* {roto['spin']}\n"
            
            lineup_notes = []

            # Winner lineup note: only flag a notable healthy skill-position benching (>= 15 pts left on the bench)
            if w_perf.get('blunders') and w_perf['blunders'][0]['diff'] >= 15.0:
                b = w_perf['blunders'][0]
                started_inj = detect_in_game_injury(b['started'], player_context)
                if not started_inj and b['started'].get('pos_id') not in (5, 16):
                    lineup_notes.append(
                        f"- **Left on the Bench (Winner):** {w['owner']} still won, despite leaving `{round(b['diff'], 2)}` pts on the bench by starting {format_player_string(b['started'], player_context)} over {format_player_string(b['benched'], player_context)}."
                    )

            # Loser lineup note: separate genuine costly healthy decisions from injury bad luck, and skip tiny <10 pt noise in blowouts
            if l_perf.get('blunders'):
                b = l_perf['blunders'][0]
                started_inj = detect_in_game_injury(b['started'], player_context)
                if started_inj:
                    if b['diff'] >= 8.0:
                        lineup_notes.append(
                            f"- **Bad Injury Break:** {l['owner']} lost {b['started']['name']} early to injury ({b['started']['pts']} pts), leaving {b['benched']['name']}'s {b['benched']['pts']} pts on the bench."
                        )
                elif b['diff'] >= m['margin'] and b['diff'] >= 4.0:
                    lineup_notes.append(
                        f"- **Costly Start/Sit:** {l['owner']} lost by `{m['margin']}`, and starting {format_player_string(b['started'], player_context)} over benched {format_player_string(b['benched'], player_context)} left `{round(b['diff'], 2)}` points on the table—the exact swing in a game this close."
                    )
                    roto_s = fetch_rotowire_details(b['started']['id'])
                    tid_s = build_player_intelligence_tidbit(b['started'], player_context, roto_s, week_num=week_num)
                    if tid_s: lineup_notes.append(tid_s.rstrip())
                    if roto_s.get('spin'): lineup_notes.append(f"  *Recent News & Spin:* {roto_s['spin']}")
                elif b['diff'] >= 10.0 and b['started'].get('pos_id') not in (5, 16):
                    lineup_notes.append(
                        f"- **Left on the Bench:** {l['owner']} left `{round(b['diff'], 2)}` points on the bench starting {format_player_string(b['started'], player_context)} over {format_player_string(b['benched'], player_context)}."
                    )
            else:
                busts = sorted(l_starters, key=lambda x: x['pts'] - x['proj'])
                if busts and busts[0].get('proj', 0.0) >= 10.0 and (busts[0]['pts'] - busts[0]['proj'] <= -6.0):
                    biggest_bust = busts[0]
                    started_inj = detect_in_game_injury(biggest_bust, player_context)
                    if not started_inj:
                        lineup_notes.append(
                            f"- **Quiet Day from a Key Starter:** {l['owner']} needed more from {format_player_string(biggest_bust, player_context)} in a `{m['margin']}`-point loss."
                        )
                        roto_s = fetch_rotowire_details(biggest_bust['id'])
                        tid_s = build_player_intelligence_tidbit(biggest_bust, player_context, roto_s, week_num=week_num)
                        if tid_s: lineup_notes.append(tid_s.rstrip())
                        if roto_s.get('spin'): lineup_notes.append(f"  *Recent News & Spin:* {roto_s['spin']}")

            if lineup_notes:
                payload += "\n**Lineup Notes & Key Misses:**\n" + "\n".join(lineup_notes) + "\n"
            
            payload += "\n"
            
            for owner in [w['owner'], l['owner']]:
                if owner not in seen_owners:
                    ctx = get_owner_storyline_context(owner)
                    history_str += f"- **{owner}**: {ctx['rings']} Rings. {ctx['tagline']}\n"
                    seen_owners.add(owner)

    # --- ACT 3: POST-WEEK STANDINGS, PLAYOFF BRACKET, WILD CARD CUTLINE, ODDS & MOMENTUM (AFTER ALL 8 GAMES!) ---
    payload += act3_standings_md

    payload += history_str
    
    # Save updated memory
    with open(memory_file, 'w') as mf:
        json.dump(podcast_memory, mf)

    # --- LIVE GAME DESK SWINGS & MNF MIRACLES ---
    payload += full_live_desk_md

    if detailed_chatter:
        payload += "\n## 🎤 CHRONOLOGICAL DISCORD CHAT TIMELINE & CONTEXT (TUE–MON)\n"
        payload += "*Complete chronological log of this week's league banter across `#trash-talk`, `#live-game-desk`, and `#commissioner-desk` with Central Time timestamps, NFL game-slate windows, reply targets, and correlated bot triggers. Use the timestamps so you NEVER confuse Thursday/Saturday pre-game talk with Sunday live-game reactions:*\n"
        current_slate = None
        for d in detailed_chatter:
            sl = d.get("slate_window", "Weekly Banter")
            if sl != current_slate:
                current_slate = sl
                payload += f"\n### 🕒 Slate Window: {current_slate}\n"
            payload += format_contextual_discord_entry(d) + "\n"
    elif verified_quotes:
        payload += "\n## 🎤 ALL MANAGER POST-GAME QUOTES & DISCORD CHATTER (READ & ROAST ON AIR!)\n"
        payload += "*Make sure every single one of these real Discord quotes from `#trash-talk` and `#live-game-desk` gets quoted and reacted to during the show:*\n"
        for q in verified_quotes:
            payload += f"- **{q['header']}** said: '{q['desc']}'\n"
            
    # --- HISTORICAL MATCHUP INTELLIGENCE (SUPER BOWLS) ---
    sb_history_str = ""
    for m in matchups:
        w_owner = m['winner']['owner'] if isinstance(m['winner'], dict) else None
        l_owner = m['loser']['owner'] if isinstance(m['loser'], dict) else None
        if w_owner and l_owner:
            for sb in BFL_CHAMPIONSHIPS:
                if (sb['champ'] == w_owner and sb['runner_up'] == l_owner) or (sb['champ'] == l_owner and sb['runner_up'] == w_owner):
                    sb_history_str += f"- **HISTORIC SUPER BOWL REMATCH:** {w_owner} and {l_owner} previously faced off in the {sb['year']} BFL Championship! {sb['champ']} won the title that year {sb['score']} (Margin: {sb['margin']}).\n"
    
    if sb_history_str:
        payload += "\n## ⚔️ HISTORICAL CHAMPIONSHIP RIVALRIES ACTIVATED THIS WEEK\n"
        payload += sb_history_str

    # --- PREVIOUS WEEKS RECAP ---
    payload += "\n" + build_previous_weeks_chronicle(raw_data, week_num, teams)

    # --- NEXT WEEK PREVIEW (Regular Season + Playoff Weeks 14 -> 15 -> 16 -> 17!) ---
    if week_num < 17:
        next_wk = week_num + 1
        next_week_games = [g for g in raw_data.get('schedule', []) if g.get('matchupPeriodId') == next_wk]
        if next_wk >= 15:
            next_title = (
                "WEEK 15 PLAYOFF QUARTERFINALS & LOSER'S BRACKET ROUND 1" if next_wk == 15
                else ("WEEK 16 PLAYOFF SEMIFINALS (DYNAMIC RE-SEEDING) & LOSER'S BRACKET SEMIS" if next_wk == 16
                      else "WEEK 17 BFL SUPER BOWL CHAMPIONSHIP, 3RD PLACE PAYOUT & LOSER'S BRACKET FINALS")
            )
            payload += f"\n## 🔮 NEXT WEEK'S MATCHUPS ({next_title})\n"
            payload += (
                "*Preview the upcoming Championship Bracket matchups with full win-or-go-home hype, then preview the Loser's Bracket games "
                "(remember: the Loser's Bracket champion earns 1st choice of next year's draft pick, usually #1 overall, and it follows that pattern down!).*\n"
            )
            if next_week_games:
                # Order Winners Bracket first, Loser's Bracket second, Consolation third
                def _nxt_tier_rank(g_obj):
                    t = str(g_obj.get('playoffTierType', 'NONE') or 'NONE')
                    if t == 'WINNERS_BRACKET': return 0
                    if 'LOSER' in t: return 1
                    return 2
                for g in sorted(next_week_games, key=_nxt_tier_rank):
                    away_id = g.get('away', {}).get('teamId')
                    home_id = g.get('home', {}).get('teamId')
                    if away_id and home_id and away_id in teams and home_id in teams:
                        a_name = teams[away_id]['owner']
                        h_name = teams[home_id]['owner']
                        t_raw = str(g.get('playoffTierType', 'NONE') or 'NONE')
                        t_lbl = "🏆 WINNERS BRACKET" if t_raw == "WINNERS_BRACKET" else ("🎯 LOSER'S BRACKET (DRAFT PICK CHOICE)" if "LOSER" in t_raw else "🥉 PLAYOFF CONSOLATION")
                        a_seed = seed_map.get(a_name, {}).get('seed', '?')
                        h_seed = seed_map.get(h_name, {}).get('seed', '?')
                        h2h_note = build_upcoming_matchup_h2h_tidbit(a_name, h_name, h2h_through_week, season)
                        payload += f"- **[{t_lbl}]** Seed #{a_seed} **{a_name}** vs Seed #{h_seed} **{h_name}** — {h2h_note}\n"
            else:
                payload += "- *(ESPN finalizes the exact Week " + str(next_wk) + " bracket pairings after Tuesday stat corrections — preview the advancing seeds above using NFL Dynamic Re-Seeding: Seed #1 faces the lowest surviving Quarterfinal winner in Week 16!)*\n"
        elif next_week_games:
            payload += f"\n## 🔮 NEXT WEEK'S MATCHUPS (WEEK {next_wk} PREVIEW & PLAYOFF LEVERAGE)\n"
            payload += "*Preview these key matchups in Act 3 and highlight the massive Win/Loss Playoff Leverage swings at stake:*\n"
            for g in next_week_games:
                away_id = g.get('away', {}).get('teamId')
                home_id = g.get('home', {}).get('teamId')
                if away_id and home_id and away_id in teams and home_id in teams:
                    a_name = teams[away_id]['owner']
                    h_name = teams[home_id]['owner']
                    a_tr = trajectories.get(away_id, {})
                    h_tr = trajectories.get(home_id, {})
                    is_div = teams[away_id].get('division') == teams[home_id].get('division')
                    div_str = " [💥 DIVISION RIVALRY]" if is_div else ""
                    a_std = standardize_name(a_name)
                    if a_std.lower() == 'rej hoxha': a_std = 'rej hoxha'
                    h_std = standardize_name(h_name)
                    if h_std.lower() == 'rej hoxha': h_std = 'rej hoxha'
                    a_po = playoff_odds.get(a_std, {})
                    h_po = playoff_odds.get(h_std, {})
                    lev_note = ""
                    if a_po and h_po:
                        lev_note = f" | *Playoff Odds & Leverage:* {a_name} ({a_po['playoff_pct']}% PO; Win `{a_po['win_po_pct']}%` / Loss `{a_po['loss_po_pct']}%`) vs {h_name} ({h_po['playoff_pct']}% PO; Win `{h_po['win_po_pct']}%` / Loss `{h_po['loss_po_pct']}%`)"
                    h2h_note = build_upcoming_matchup_h2h_tidbit(a_name, h_name, h2h_through_week, season)
                    payload += f"- **{a_name}** ({a_tr.get('overall_w',0)}-{a_tr.get('overall_l',0)}) vs **{h_name}** ({h_tr.get('overall_w',0)}-{h_tr.get('overall_l',0)}){div_str} — {h2h_note}{lev_note}\n"

    out_dir = Path(__file__).resolve().parent / "output"
    out_dir.mkdir(exist_ok=True)

    # Write primary payload file
    out_file = out_dir / f"notebook_payload_week_{week_num}_{season}.md"
    with open(out_file, 'w') as f:
        f.write(payload)

    # Write companion season chronicle file
    chronicle_content = f"# BFL (Beasts Football League) - {season} Season Chronicle (Weeks 1 to {week_num - 1})\n\n"
    chronicle_content += "This document contains the chronological history and results of the earlier weeks in the season.\n"
    chronicle_content += "Upload this file as a secondary reference source in Google NotebookLM so the hosts maintain perfect continuity without repeating themselves.\n\n"
    chronicle_content += build_previous_weeks_chronicle(raw_data, week_num, teams)
    
    chronicle_file = out_dir / f"season_chronicle_weeks_1_to_{week_num - 1}_{season}.md"
    with open(chronicle_file, 'w') as f:
        f.write(chronicle_content)

    # Write ready-to-paste NotebookLM 'Customize' prompt file
    customize_prompt = (
        f"Host a natural, conversational 20-30 min Week {week_num} BFL podcast as Chris & Dave (sports-talk banter, not a checklist). "
        f"Spoiler-free order: open with a quick desk intro & this week's trade (~60s), then break down all 8 matchups organically (16-22 mins)—leading each game with its best story while weaving in Discord quotes, ADP/trend tidbits, natural teasing on real lineup blunders, and recent injury/depth fallout without ever over-explaining show rules on air. "
        f"After all 8 games, spend 4-6 mins unpacking the Standings, 4 Division Races, Wild Card cutline & Week {week_num + 1} preview."
    )
    customize_file = out_dir / f"notebook_customize_prompt_week_{week_num}_{season}.txt"
    with open(customize_file, 'w') as f:
        f.write(customize_prompt + "\n")

    print(f"🎉 SUCCESS! Payload generated: {out_file}")
    print(f"📚 Companion Chronicle generated: {chronicle_file}")
    print(f"🎛️ NotebookLM Customize Prompt saved: {customize_file}")
    print(f"\n📋 COPY-PASTE THIS INTO NOTEBOOKLM 'CUSTOMIZE' BOX (AND SELECT 'LONGER'):\n{customize_prompt}\n")
    print("👉 Upload ONLY the primary payload file (or both files) to NotebookLM and paste the Customize prompt above!")

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--season", type=int, default=int(CURRENT_YEAR))
    parser.add_argument("--week", type=int, default=6)
    args = parser.parse_args()
    generate_payload(args.season, args.week)
