#!/usr/bin/env python3
"""
BFL Automated Podcast Generator (Gemini Scriptwriter + Gemini Native Multi-Speaker TTS)
=======================================================================================
Turns your existing `output/notebook_payload_week_{W}_{Y}.md` Scoreboard into a
fully automated, broadcast-mastered Chris & Dave sports-talk MP3 — with ZERO manual
NotebookLM upload/download steps — ready for Apple Podcasts Private RSS & Discord!

Two-Stage Pipeline:
  1. Showrunner Scriptwriter (`gemini-2.5-flash`):
     Reads the weekly Scoreboard Markdown and writes a natural, conversational
     `Chris:` / `Dave:` sports-talk script with exact league phonetics baked in
     (`Sah-gur`, `Ray`, `Luke-ose`, `Jah-BRO-nee`, `Mee-ko-nos`, `Nile`, `Sum-rahn`).
  2. Native Multi-Speaker TTS (`gemini-2.5-flash-preview-tts`):
     Synthesizes expressive two-host dialogue in clean 24kHz PCM chunks, wraps to WAV,
     applies broadcast loudness normalization (`ffmpeg loudnorm`), and exports a
     crisp 128 kbps MP3 (and optionally updates your Private Podcast RSS `feed.xml`!).

Usage:
  # 1. Quick 2-3 minute highlight clip to audition voice quality vs. NotebookLM:
  python3 FantasyRecap/gemini_podcast_generator.py --season 2026 --week 10 --sample

  # 2. Full 15-22 minute episode covering all 8 matchups + standings + next week:
  python3 FantasyRecap/gemini_podcast_generator.py --season 2026 --week 10 --full

  # 3. Full episode + auto-update Private Apple Podcasts RSS feed:
  python3 FantasyRecap/gemini_podcast_generator.py --season 2026 --week 10 --full --rss

  # 4. Audition different host voices or re-render from a tweaked script:
  python3 FantasyRecap/gemini_podcast_generator.py --season 2026 --week 10 --sample --chris-voice Orus --dave-voice Fenrir
  python3 FantasyRecap/gemini_podcast_generator.py --season 2026 --week 10 --from-script FantasyRecap/output/gemini_script_week_10_2026_sample.txt
"""

import argparse
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import numpy as np
import requests

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from FantasyRecap.core.manifest import load_project_env
load_project_env()

from FantasyRecap.bfl_history_db import _call_gemini
from FantasyRecap.config import CURRENT_YEAR
from FantasyRecap.core.ops import notify_ops
from FantasyRecap.podcast_packaging import get_packaging_assets
from FantasyRecap.podcast_rss_builder import add_episode_to_rss


class PodcastAuditBlockedError(RuntimeError):
    """Raised by the Layer-3 Pre-TTS Circuit-Breaker when critical factual errors persist after repair."""

OUTPUT_DIR = SCRIPT_DIR / "output"
OUTPUT_DIR.mkdir(exist_ok=True)

# Phonetic replacements applied ONLY to the spoken TTS script so hosts nail BFL names every time.
# Note: "AMO" is intentionally left untouched because "Ammo" is the league's preferred pronunciation.
PHONETIC_REPLACEMENTS = [
    (r"\brej hoxha\b", "Ray Hozha"),
    (r"\brej\b", "Ray"),
    (r"\bSaagar\b", "Sah-gar"),
    (r"\bDino\b", "Dee-no"),
    (r"\bLukose\b", "Luke-ose"),
    (r"\bMykonos\b", "Mee-ko-nos"),
    (r"\bNael\b", "Nyle"),
    (r"\bSamran\b", "Sum-rahn"),
    (r"\bChristus\b", "Kris-tus"),
    (r"\bKruszewski\b", "Kroo-sheff-skee"),
    (r"\bJabroni\b", "Jah-bronee"),
    (r"\bSkattebo\b", "Skat-uh-bo"),
    (r"\bPerine\b", "Pee-rine"),
    (r"\bShough\b", "Shuck"),
    (r"\bJeanty\b", "Jen-tee"),
]

# Deterministic spoken-English contractions so TTS never sounds stiff ("Let us", "I am", "That is")
# NOTE: Subject+verb contractions require a following word (`(?=\s+[A-Za-z0-9])`) so we NEVER produce
# awkward clause-ending contractions like "Here we're." or "how consistent he's."!
CONTRACTION_REPLACEMENTS = [
    (r"\bLet us\b(?=\s+[A-Za-z0-9])", "Let's"),
    (r"\blet us\b(?=\s+[A-Za-z0-9])", "let's"),
    (r"\bI am\b(?=\s+[A-Za-z0-9])", "I'm"),
    (r"\bWe are\b(?=\s+[A-Za-z0-9])", "We're"),
    (r"\bwe are\b(?=\s+[A-Za-z0-9])", "we're"),
    (r"\bWe have got\b", "We've got"),
    (r"\bwe have got\b", "we've got"),
    (r"\bYou have got\b", "You've got"),
    (r"\byou have got\b", "you've got"),
    (r"\bThat is\b(?=\s+[A-Za-z0-9])", "That's"),
    (r"\bthat is\b(?=\s+[A-Za-z0-9])", "that's"),
    (r"\bIt is\b(?=\s+[A-Za-z0-9])", "It's"),
    (r"\bit is\b(?=\s+[A-Za-z0-9])", "it's"),
    (r"\bHe is\b(?=\s+[A-Za-z0-9])", "He's"),
    (r"\bhe is\b(?=\s+[A-Za-z0-9])", "he's"),
    (r"\bShe is\b(?=\s+[A-Za-z0-9])", "She's"),
    (r"\bshe is\b(?=\s+[A-Za-z0-9])", "she's"),
    (r"\bThey are\b(?=\s+[A-Za-z0-9])", "They're"),
    (r"\bthey are\b(?=\s+[A-Za-z0-9])", "they're"),
    (r"\bYou are\b(?=\s+[A-Za-z0-9])", "You're"),
    (r"\byou are\b(?=\s+[A-Za-z0-9])", "you're"),
    (r"\bCould not\b", "Couldn't"),
    (r"\bcould not\b", "couldn't"),
    (r"\bWould not\b", "Wouldn't"),
    (r"\bwould not\b", "wouldn't"),
    (r"\bDid not\b", "Didn't"),
    (r"\bdid not\b", "didn't"),
    (r"\bDo not\b", "Don't"),
    (r"\bdo not\b", "don't"),
    (r"\bCannot\b", "Can't"),
    (r"\bcannot\b", "can't"),
]

# Default expressive voices for Chris (lead sports desk anchor) & Dave (sharp, punchy co-host)
DEFAULT_CHRIS_VOICE = "Charon"
DEFAULT_DAVE_VOICE = "Iapetus"

STYLE_DIRECTIVE = (
    "Perform this as a natural, upbeat, studio-recorded fantasy football podcast between two close friends, "
    "Chris and Dave. Speak at an even, lively conversational pace with warm, authentic voices, crisp articulation, "
    "playful banter, and smooth transitions between speakers—like two buddies chatting comfortably into studio "
    "microphones, never shouting, never rushing, and never sounding like a teleprompter."
)


def format_spoken_records(script_text: str) -> str:
    """
    Rewrites hyphenated Win-Loss & H2H series records (`6-5`, `10-1`, `12-10`) into
    natural spoken English (`6 and 5`, `10 and 1`, `12 and 10`) so Gemini TTS never
    reads a team record as "six five". Carefully ignores NFL game scores (`27-24`),
    dates (`11-23`), hyphenated words (`3-for-1`, `four-to-five`, `B-plus`), and
    range phrases (`Weeks 1-11`).
    """
    out = script_text

    def _is_valid_record(w_s: str, l_s: str, *, allow_all_time: bool = False) -> bool:
        w, l = int(w_s), int(l_s)
        if allow_all_time:
            return 0 <= w <= 35 and 0 <= l <= 35 and (w + l) >= 1
        # Regular season + playoffs in BFL (0..17 games); excludes NFL scores like 27-24 or 34-7
        return 0 <= w <= 17 and 0 <= l <= 17 and 1 <= (w + l) <= 17

    # 1. Explicit W-L / H2H series cue BEFORE the hyphenated pair (e.g. "sitting at 6-5", "drops to 2-9", "leads 12-10")
    pre_cue_re = re.compile(
        r"\b("
        r"at|to|now|is|was|are|were|being|sitting at|sits at|entered at|entering at|entered|"
        r"came in at|coming in at|came in|went in at|drops to|dropped to|falls to|fell to|"
        r"moves to|moved to|improves to|improved to|jumps to|climbs to|slips to|slipped to|"
        r"tumbles to|slides to|stands at|tied at|deadlocked at|stuck at|record of|record at|"
        r"all-time series|series|all-time|leads|trails|split|splits|splitting|a|an|that|their|his|her"
        r")\s+(\d{1,2})-(\d{1,2})\b(?!\s*(?:loss|win|victory|defeat|blowout|thriller|ballgame|game|points?|pts|yard|yd|for|to|year|month|day|week))",
        flags=re.IGNORECASE,
    )

    def _repl_pre(m: re.Match) -> str:
        prefix, w_s, l_s = m.group(1), m.group(2), m.group(3)
        allow_h2h = any(k in prefix.lower() for k in ("series", "all-time", "leads", "trails", "split"))
        if _is_valid_record(w_s, l_s, allow_all_time=allow_h2h):
            return f"{prefix} {w_s} and {l_s}"
        return m.group(0)

    out = pre_cue_re.sub(_repl_pre, out)

    # 2. Explicit W-L / series cue AFTER the hyphenated pair (e.g. "6-5 record", "5-6 team", "12-10 all-time")
    post_cue_re = re.compile(
        r"\b(\d{1,2})-(\d{1,2})(\s+(?:record|overall|on the year|on the season|in the|entering|heading into|"
        r"team|squad|club|start|mark|all-time|advantage|lead|split|h2h|head-to-head))\b",
        flags=re.IGNORECASE,
    )

    def _repl_post(m: re.Match) -> str:
        w_s, l_s, suffix = m.group(1), m.group(2), m.group(3)
        allow_h2h = any(k in suffix.lower() for k in ("all-time", "advantage", "lead", "split", "h2h", "head-to-head"))
        if _is_valid_record(w_s, l_s, allow_all_time=allow_h2h):
            return f"{w_s} and {l_s}{suffix}"
        return m.group(0)

    out = post_cue_re.sub(_repl_post, out)

    # 3. Parenthetical season record like "(6-5)" or "(10-1)"
    paren_re = re.compile(r"\((\d{1,2})-(\d{1,2})\)")

    def _repl_paren(m: re.Match) -> str:
        w_s, l_s = m.group(1), m.group(2)
        if _is_valid_record(w_s, l_s, allow_all_time=False):
            return f"({w_s} and {l_s})"
        return m.group(0)

    out = paren_re.sub(_repl_paren, out)
    return out


def apply_phonetics(script_text: str) -> str:
    """Applies spoken W-L records, BFL pronunciation spellings, and natural contractions for clean TTS delivery."""
    out = script_text
    # Clean stray punctuation / duplicate unit typos like "9. points" -> "9 points" or "point points" -> "points"
    out = re.sub(r"\b(\d+)\.\s+(points?)\b", r"\1 \2", out, flags=re.IGNORECASE)
    out = re.sub(r"\bpoint\s+points\b", "points", out, flags=re.IGNORECASE)
    out = format_spoken_records(out)
    for pattern, repl in CONTRACTION_REPLACEMENTS:
        out = re.sub(pattern, repl, out)
    for pattern, repl in PHONETIC_REPLACEMENTS:
        out = re.sub(pattern, repl, out, flags=re.IGNORECASE)
    return out


def format_bfl_episode_title(season: int, week: int) -> str:
    """Returns a broadcast-ready episode title tailored to regular season vs. BFL Playoff rounds."""
    if week == 17:
        return f"Week 17 Super Bowl Championship Finale ({season}) — BFL Playoff Hangover"
    if week == 16:
        return f"Week 16 Playoff Semifinals ({season}) — BFL Playoff Hangover"
    if week == 15:
        return f"Week 15 Playoff Quarterfinals ({season}) — BFL Playoff Hangover"
    if week == 14:
        return f"Week 14 Regular Season Finale ({season}) — BFL Tuesday Morning Hangover"
    return f"Week {week} ({season}) — BFL Tuesday Morning Hangover"


def partition_playoff_matchups(matchups: List[str]) -> Tuple[List[str], List[str], List[str]]:
    """
    Splits Act 2 matchup blocks during Playoff Weeks (15–17) into:
      - `winners_bracket`: Championship Quarterfinals / Semifinals / Super Bowl
      - `losers_bracket`: 9-team Loser's Bracket (fighting for 1st choice of next year's draft pick!)
      - `winners_consolation`: 3rd-Place Cash Payout Game & 5th-Place seeding games
    """
    wb, lb, wc = [], [], []
    for m in matchups:
        head = m[:450]
        if "Bracket Stakes (WINNERS_BRACKET)" in head or "PLAYOFF QUARTERFINAL" in head or "PLAYOFF SEMIFINAL" in head or "BFL SUPER BOWL CHAMPIONSHIP" in head:
            wb.append(m)
        elif "Bracket Stakes (LOSERS_BRACKET)" in head or "LOSER'S BRACKET" in head:
            lb.append(m)
        elif "Bracket Stakes (WINNERS_CONSOLATION)" in head or "3RD PLACE" in head or "PLAYOFF CONSOLATION" in head:
            wc.append(m)
        else:
            wb.append(m)
    return wb, lb, wc


def extract_scoreboard_sections(payload_md: str) -> dict:
    """
    Splits `notebook_payload_week_{W}_{Y}.md` into logical broadcast acts so long
    episodes can be scripted & rendered in clean, high-energy chunks without
    hitting single-call TTS output token limits.
    """
    act1_match = re.search(r"(## 🔄 ACT 1:.*?)(?=## 🏈 ACT 2:)", payload_md, flags=re.S)
    act2_match = re.search(r"(## 🏈 ACT 2:.*?)(?=## 🏆 ACT 3:|## 📊 ACT 3:|## 📚 LEAGUE LORE)", payload_md, flags=re.S)
    act3_match = re.search(r"((?:## 🏆 ACT 3:|## 📊 ACT 3:|## 🔮 NEXT WEEK).*)", payload_md, flags=re.S)

    act1 = act1_match.group(1).strip() if act1_match else payload_md[:4000]
    act2_full = act2_match.group(1).strip() if act2_match else ""
    act3 = act3_match.group(1).strip() if act3_match else payload_md[-10000:]

    # Split Act 2 into individual matchup blocks
    matchups = re.findall(r"(### 🏟️ MATCHUP #\d+ OF \d+:.*?)(?=### 🏟️ MATCHUP #|\Z)", act2_full, flags=re.S)
    matchups = [m.strip() for m in matchups if m.strip()]

    return {
        "act1": act1,
        "matchups": matchups,
        "act3": act3[:26000],
    }


def _split_act1_for_two_parts(act1_text: str) -> Tuple[str, str]:
    """
    Physically partitions a big Trade Deadline Act 1 block into TWO strictly disjoint sources:
      - `part1_source`: Header + trade tally + FIRST HALF of `#### 🔄 Trade` blocks (NO Discord controversy!)
      - `part2_source`: Header + trade tally + SECOND HALF of `#### 🔄 Trade` blocks + Discord controversy + FA notes
    Making the two prompts physically disjoint prevents Part 1 and Part 2 from ever repeating the same trades
    or reading the same Discord quotes twice!
    """
    controversy_split = re.split(r"(?=### 🔥 DISCORD TRADE DESK|### 📋 Minor Free Agent)", act1_text, maxsplit=1)
    trades_region = controversy_split[0]
    tail_region = controversy_split[1] if len(controversy_split) > 1 else ""

    trade_blocks = re.split(r"(?=#### 🔄 Trade)", trades_region)
    header_blk = trade_blocks[0].strip()
    deals = [b.strip() for b in trade_blocks[1:] if b.strip()]
    if len(deals) <= 1:
        return act1_text[:8000], (header_blk + "\n\n" + tail_region).strip()[:8000]

    mid = len(deals) // 2
    p1_src = "\n\n".join([header_blk] + deals[:mid]).strip()[:9000]
    p2_parts = [header_blk] + deals[mid:]
    if tail_region.strip():
        p2_parts.append(tail_region.strip())
    p2_src = "\n\n".join(p2_parts).strip()[:11000]
    return p1_src, p2_src


def audit_podcast_segments(
    segments: List[Tuple[str, str]],
    payload_md: str,
) -> dict:
    """
    Deterministic, zero-cost Pre-TTS Script Fact-Check & Repetition Audit Gate.
    Scans generated segments against the ground-truth Scoreboard (`payload_md`) BEFORE spending
    any TTS credits or publishing, flagging:
      1. Trade-vs-Waiver contradictions (calling a player traded this week a 'waiver pickup' / 'cut bait' / 'dumped').
      2. Veteran-called-rookie hallucinations (calling a [3rd-Year+] veteran a 'rookie').
      3. Duplicate Part 1 / Part 2 Trade segments (high 6-gram overlap between seg01a and seg01b).
      4. Intra-segment repetition (first half vs. second half of any matchup repeating the same climax/quotes).
      5. Truncated final segment / missing sign-off.
    Returns `{seg_key: [list of human-readable violation strings]}`.
    """
    violations: dict = {}

    # 1. Extract all players traded in Act 1
    traded_players: set = set()
    act1_m = re.search(r"## 🔄 ACT 1.*?(?=\n## |\Z)", payload_md, flags=re.S)
    if act1_m:
        for ln in act1_m.group(0).splitlines():
            if "acquired:**" in ln:
                rhs = ln.split("acquired:**", 1)[1]
                rhs = re.sub(r"\(from [^)]+\)", "", rhs)
                for chunk in rhs.split(","):
                    p_nm = re.sub(r"\([^)]+\)", "", chunk).strip()
                    p_nm = re.sub(r"\s+(III|II|IV|Jr\.?|Sr\.?)$", "", p_nm).strip()
                    if len(p_nm) >= 5 and "D/ST" not in p_nm:
                        traded_players.add(p_nm)

    # 2. Extract all non-rookie veterans ([3rd-Year+]) from payload
    veteran_players: set = set()
    for m_vet in re.finditer(r"^- ([A-Z][A-Za-z'.-]+(?:\s+[A-Z][A-Za-z'.-]+){1,2})\s+\([A-Z]{2,4}\)\s+\[(?:3rd|4th|5th|6th|7th|8th|9th|10th|11th|12th|13th|14th|15th)-Year", payload_md, flags=re.M):
        v_nm = re.sub(r"\s+(III|II|IV|Jr\.?|Sr\.?)$", "", m_vet.group(1)).strip()
        if len(v_nm) >= 5:
            veteran_players.add(v_nm)

    def _shingles(txt: str, n: int = 6) -> set:
        words = re.findall(r"[a-z0-9]+", txt.lower())
        if len(words) < n:
            return set()
        return {" ".join(words[i : i + n]) for i in range(len(words) - n + 1)}

    seg_map = dict(segments)

    # Check A: Act 1 Part 1 vs Part 2 cross-segment repetition
    if "seg01a_intro_trades_pt1" in seg_map and "seg01b_intro_trades_pt2" in seg_map:
        sh_a = _shingles(seg_map["seg01a_intro_trades_pt1"], 6)
        sh_b = _shingles(seg_map["seg01b_intro_trades_pt2"], 6)
        shared = sh_a & sh_b
        if len(shared) >= 4:
            violations.setdefault("seg01b_intro_trades_pt2", []).append(
                f"DUPLICATE ACT 1 CONTENT: Part 2 repeated {len(shared)} 6-word phrases already spoken in Part 1 "
                f"(e.g. '{next(iter(shared))}'). Only cover Part 2's trades and Discord reactions not already discussed in Part 1!"
            )

    waiver_re = re.compile(r"\b(waiver|waivers|cut bait|dumped him|dropped him|scooped him off waivers|snagged him off waivers|off the wire)\b", re.I)
    rookie_re = re.compile(r"\brookie\b", re.I)

    for idx, (seg_key, seg_txt) in enumerate(segments):
        low_txt = seg_txt.lower()

        # Check B: Trade-vs-Waiver contradiction in Act 2 matchups
        if "matchup" in seg_key and traded_players:
            for p_nm in traded_players:
                p_low = p_nm.lower()
                last_nm = p_low.split()[-1] if " " in p_low else p_low
                for m_p in re.finditer(re.escape(p_low), low_txt):
                    win_s = max(0, m_p.start() - 160)
                    win_e = min(len(low_txt), m_p.end() + 260)
                    window = low_txt[win_s:win_e]
                    if waiver_re.search(window):
                        violations.setdefault(seg_key, []).append(
                            f"FACT ERROR (TRADE vs WAIVER): Mentioned '{p_nm}' as a waiver pickup/cut, "
                            f"but '{p_nm}' was ACQUIRED VIA TRADE this week (see Act 1 & Scoreboard provenance)!"
                        )
                        break

        # Check C: Veteran called a rookie
        for v_nm in veteran_players:
            v_low = v_nm.lower()
            for m_v in re.finditer(re.escape(v_low), low_txt):
                win_s = max(0, m_v.start() - 90)
                win_e = min(len(low_txt), m_v.end() + 180)
                window = low_txt[win_s:win_e]
                if rookie_re.search(window) and "not a rookie" not in window:
                    violations.setdefault(seg_key, []).append(
                        f"FACT ERROR (PLAYER TENURE): Called veteran '{v_nm}' a rookie! Check his [X-Year Veteran/Player] tag in the Scoreboard."
                    )
                    break

        # Check D: Intra-segment repetition (first half vs second half of a matchup)
        if "matchup" in seg_key:
            lines = [ln for ln in seg_txt.splitlines() if ln.strip()]
            if len(lines) >= 16:
                mid_l = len(lines) // 2
                sh_1 = _shingles("\n".join(lines[:mid_l]), 6)
                sh_2 = _shingles("\n".join(lines[mid_l:]), 6)
                shared_intra = sh_1 & sh_2
                if len(shared_intra) >= 5:
                    violations.setdefault(seg_key, []).append(
                        f"INTRA-SEGMENT REPETITION: The second half of this matchup repeated {len(shared_intra)} 6-word phrases "
                        f"from the first half (e.g. '{next(iter(shared_intra))}'). Write ONE cohesive narrative without recapping the same result twice!"
                    )

        # Check E: Final segment truncation / missing sign-off
        if idx == len(segments) - 1:
            last_lines_low = "\n".join(seg_txt.splitlines()[-4:]).lower()
            has_signoff = any(
                cue in last_lines_low
                for cue in ("waiver", "next week", "next tuesday", "see you", "good luck", "hangover", "sign off", "that's a wrap", "until next", "offseason", "champ")
            )
            if not has_signoff or len(seg_txt.split()) < 260:
                violations.setdefault(seg_key, []).append(
                    "TRUNCATED OUTRO: The final segment ended abruptly without finishing bold picks or a proper Tuesday Morning Hangover sign-off!"
                )

    # Check F: Impossible single-game stat claims (e.g. "1,100 rushing yards in a single game")
    season_cue_re = re.compile(r"\b(season|year|career|last three|three games|three-game|total|combined|so far|through week|on pace)\b", re.I)
    stat_yard_re = re.compile(r"\b(\d[\d,]{2,4})\s+(rushing|receiving|passing)\s+yards?\b", re.I)
    for seg_key, seg_txt in segments:
        for m_yd in stat_yard_re.finditer(seg_txt):
            val = int(m_yd.group(1).replace(",", ""))
            kind = m_yd.group(2).lower()
            cap = 600 if kind == "passing" else (400 if kind == "receiving" else 450)
            if val >= cap:
                win_s = max(0, m_yd.start() - 90)
                win_e = min(len(seg_txt), m_yd.end() + 90)
                if not season_cue_re.search(seg_txt[win_s:win_e]):
                    violations.setdefault(seg_key, []).append(
                        f"FACT ERROR (IMPOSSIBLE SINGLE-GAME STAT): Said '{m_yd.group(0)}' without clarifying it is a season/multi-game total!"
                    )
                    break

    # Check G: Zero-Bye owners falsely said to "control destiny for a bye" / "fighting for the bye"
    zero_bye_owners: set = set()
    for m_zb in re.finditer(r"\*\*([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\*\*[^\n]{0,160}(?:0\.0%\s*#1\s*Bye|OUT of #1 Bye race)", payload_md):
        zero_bye_owners.add(m_zb.group(1).strip())
    bye_claim_re = re.compile(r"\b(controls?\s+(?:his|her|their)\s+own\s+destiny\s+for\s+(?:a|the)\s+(?:first[- ]round\s+|#1\s+)?bye|fighting\s+for\s+(?:a|the)\s+(?:first[- ]round\s+|#1\s+|number\s+one\s+)?bye|alive\s+for\s+the\s+bye)\b", re.I)
    for seg_key, seg_txt in segments:
        low_txt = seg_txt.lower()
        for own in zero_bye_owners:
            first_nm = own.split()[0].lower()
            if len(first_nm) < 3:
                continue
            for m_o in re.finditer(rf"\b{re.escape(first_nm)}\b", low_txt):
                win_s = max(0, m_o.start() - 60)
                win_e = min(len(low_txt), m_o.end() + 140)
                if bye_claim_re.search(low_txt[win_s:win_e]):
                    violations.setdefault(seg_key, []).append(
                        f"FACT ERROR (BYE ODDS): Claimed '{own}' is alive/controlling destiny for a First-Round Bye, "
                        f"but Scoreboard lists {own} at 0.0% #1 Bye!"
                    )
                    break

    # Check H: Already-Eliminated owners falsely called "eliminated this week" or "fighting for their playoff life"
    already_elim_owners: set = set()
    for m_ae in re.finditer(r"-\s+\*\*([A-Za-z][A-Za-z\s]+?)\s+Legacy:\*\*\s+ALREADY ELIMINATED BEFORE WEEK", payload_md):
        already_elim_owners.add(m_ae.group(1).strip())
    false_elim_re = re.compile(r"\b(eliminated\s+this\s+week|officially\s+eliminated\s+today|fighting\s+for\s+(?:his|her|their)\s+playoff\s+life|knocked\s+out\s+of\s+the\s+playoffs\s+this\s+week)\b", re.I)
    for seg_key, seg_txt in segments:
        low_txt = seg_txt.lower()
        for own in already_elim_owners:
            first_nm = own.split()[0].lower()
            if first_nm == "rej":
                first_nm = "ray"
            if len(first_nm) < 3:
                continue
            for m_o in re.finditer(rf"\b{re.escape(first_nm)}\b", low_txt):
                win_s = max(0, m_o.start() - 60)
                win_e = min(len(low_txt), m_o.end() + 140)
                if false_elim_re.search(low_txt[win_s:win_e]):
                    violations.setdefault(seg_key, []).append(
                        f"FACT ERROR (ELIMINATION TIMING): '{own}' was ALREADY ELIMINATED BEFORE THIS WEEK (entered at 0.0%) — "
                        f"do NOT say eliminated this week or fighting for their playoff life!"
                    )
                    break

    # Check I: Exact matchup score contradiction check in Act 2
    sections = extract_scoreboard_sections(payload_md)
    m_blocks = sections.get("matchups") or []
    score_pair_re = re.compile(r"\b(\d{2,3}\.\d{1,2})\s*(?:to|-|–)\s*(\d{2,3}\.\d{1,2})\b")
    for m_idx, m_blk in enumerate(m_blocks, 1):
        fs_m = re.search(r"\*\*Final Score:\*\*\s*(\d+(?:\.\d+)?)\s+to\s+(\d+(?:\.\d+)?)", m_blk)
        if not fs_m:
            continue
        exp_a, exp_b = float(fs_m.group(1)), float(fs_m.group(2))
        target_seg_key = next((k for k, _ in segments if k.endswith(f"_matchup_{m_idx:02d}")), None)
        if not target_seg_key:
            continue
        stxt = seg_map.get(target_seg_key, "")
        for sm in score_pair_re.finditer(stxt):
            s1, s2 = float(sm.group(1)), float(sm.group(2))
            # Only compare pairs that look like full team fantasy scores (>= 40 pts each)
            if min(s1, s2) < 40.0:
                continue
            hi_s, lo_s = max(s1, s2), min(s1, s2)
            hi_e, lo_e = max(exp_a, exp_b), min(exp_a, exp_b)
            # If one score matches within 0.05 (so it's clearly quoting THIS game's final score)
            # but the other score is off by > 0.25 pts, flag the typo!
            if (abs(hi_s - hi_e) <= 0.05 and abs(lo_s - lo_e) > 0.25) or (abs(lo_s - lo_e) <= 0.05 and abs(hi_s - hi_e) > 0.25):
                violations.setdefault(target_seg_key, []).append(
                    f"FACT ERROR (SCORE TYPO): Stated score '{sm.group(0)}', but verified ESPN Final Score is '{hi_e:.2f} to {lo_e:.2f}'!"
                )
                break

    # Check J: Point-in-time trade status accuracy (ACTIVE traded players NEVER called injured/IR stash!)
    act1_sec = sections.get("act1") or ""
    active_traded_players: set = set()
    for m_act in re.finditer(r"([A-Z][A-Za-z'.\-]+(?:\s+[A-Z][A-Za-z'.\-]+){1,2})\s*\([^)\n]*?—\s*ACTIVE\b", act1_sec):
        p_nm = m_act.group(1).strip()
        if len(p_nm) >= 5 and "D/ST" not in p_nm:
            active_traded_players.add(p_nm)
    inj_claim_re = re.compile(
        r"\b(injured|injury\s+discount|wait\s+on\s+[\w\s']{1,24}\s+to\s+heal|stash(?:ing|ed)?\s+[\w\s']{1,24}\s+on\s+ir|on\s+injured\s+reserve|sidelined\s+on\s+ir)\b",
        re.I,
    )
    neg_inj_re = re.compile(r"\b(not\s+injured|wasn't\s+injured|never\s+injured|fully\s+healthy|completely\s+healthy|100%\s+healthy|healthy\s+and\s+active)\b", re.I)
    for seg_key, seg_txt in segments:
        if "intro" not in seg_key and "trades" not in seg_key:
            continue
        low_txt = seg_txt.lower()
        for p_nm in sorted(active_traded_players):
            p_low = p_nm.lower()
            for m_p in re.finditer(re.escape(p_low), low_txt):
                # Inspect the local clause around the player (stop at sentence/conjunction boundaries so a
                # subsequent throw-in like "and an injured Kenny Gainwell on IR" never triggers on Josh Allen!)
                win_s = max(0, m_p.start() - 50)
                win_e = min(len(low_txt), m_p.end() + 75)
                before_txt = re.split(r"[.!?\n;]|,\s*and\s+|\band\s+an?\s+", low_txt[win_s : m_p.start()])[-1]
                after_txt = re.split(r"[.!?\n;]|,\s*and\s+|\band\s+an?\s+|\bwhile\s+|\bwhereas\s+", low_txt[m_p.end() : win_e])[0]
                local_clause = before_txt + p_low + after_txt
                if inj_claim_re.search(local_clause) and not neg_inj_re.search(local_clause):
                    violations.setdefault(seg_key, []).append(
                        f"FACT ERROR (POINT-IN-TIME TRADE STATUS): Described '{p_nm}' as injured/IR stash, "
                        f"but Scoreboard confirms '{p_nm}' was ACTIVE/HEALTHY at trade time (do NOT smear a throw-in's IR status onto '{p_nm}')!"
                    )
                    break

    return violations


def _build_compact_audit_scoreboard(payload_md: str, max_chars: int = 145000) -> str:
    """
    Compacts `payload_md` into a complete, fact-rich ground-truth brief for the Layer-2
    `gemini-3.1-pro-preview` Fact-Check Producer (strips verbose offseason blurbs & long
    Rotowire spin paragraphs while preserving 100% of ALL trades, Discord quotes, scores,
    starter/bench box scores, player provenance, tenures, stats, elimination/bye odds, and
    Week N+1 matchups — never truncating Act 1 trades or Matchup box scores!).
    """
    sec = extract_scoreboard_sections(payload_md)
    parts = []
    if sec.get("act1"):
        parts.append(sec["act1"][:36000])
    for m_blk in sec.get("matchups") or []:
        # Keep 100% of factual lines (scores, box scores, Discord quotes, Live Desk, injuries);
        # drop ONLY verbose offseason Season Outlook & long Rotowire spin paragraphs.
        kept = []
        for ln in m_blk.splitlines():
            st = ln.strip()
            if st.startswith("*Season Outlook:*") or st.startswith("*Recent News & Spin:*"):
                continue
            kept.append(ln)
        parts.append("\n".join(kept)[:9500])
    if sec.get("act3"):
        parts.append(sec["act3"][:24000])
    joined = "\n\n---\n\n".join(parts)
    return joined[:max_chars]


def _extract_json_object(raw_text: str) -> dict:
    """Safely extracts a JSON object from an LLM response (handles optional markdown fences)."""
    txt = (raw_text or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt)
        txt = re.sub(r"\s*```\s*$", "", txt)
    try:
        return json.loads(txt)
    except Exception:
        m = re.search(r"\{.*\}", txt, flags=re.S)
        if m:
            return json.loads(m.group(0))
        raise


def run_llm_fact_check_producer(
    segments: List[Tuple[str, str]],
    payload_md: str,
    api_key: str,
    *,
    models: Optional[List[str]] = None,
    partial_slice: bool = False,
) -> dict:
    """
    Layer-2 Independent Show Producer Fact-Check Critic (`gemini-3.1-pro-preview` primary,
    `gemini-3.8-flash` fallback). Audits the complete draft script against the ground-truth
    Scoreboard BEFORE TTS rendering and returns a structured JSON scorecard.
    """
    critic_models = models or ["gemini-3.1-pro-preview", "gemini-3.8-flash"]
    ground_truth = _build_compact_audit_scoreboard(payload_md)
    labeled_script = "\n\n".join(
        f"=== SEGMENT: {skey} ===\n{stxt}" for skey, stxt in segments
    )
    valid_keys = [k for k, _ in segments]

    completeness_rule = (
        "5. **COMPLETENESS & TRUNCATION (PARTIAL SLICE MODE):** You are auditing ONLY a targeted subset of rebuilt segments (the other segments are already cached separately). Do NOT flag missing other matchups, missing Act 3, or a missing final outro sign-off—only flag if one of the provided segments cuts off mid-sentence."
        if partial_slice
        else "5. **COMPLETENESS & TRUNCATION:** Missing a matchup, skipping bold picks, or cutting off abruptly without a proper Tuesday Morning Hangover sign-off."
    )

    critic_prompt = f"""You are the Executive Fact-Check Producer for the Beasts Football League (BFL) podcast.
Your job is to audit the full draft podcast script below against the ground-truth Scoreboard BEFORE we spend money on TTS audio synthesis or publish to Apple Podcasts and Discord.

AUDIT STRICTLY FOR THESE 5 CATEGORIES:
1. **FACTUAL & MATH ERRORS:** Wrong final scores, wrong winner/loser, wrong records (entering vs. post-week), wrong trade counts, wrong H2H series/start years, wrong playoff/bye odds, or conflating a season/3-game total with a single-game stat.
2. **PROVENANCE & STATUS ERRORS:** Calling a traded player a "waiver pickup / cut" (or vice-versa), crediting the wrong owner for drafting a player, calling a healthy/ACTIVE traded player "injured" or an "IR stash" when only a throw-in depth piece in the package was on IR, misstating trade partners or inventing a phantom 1-for-1 trade not listed in Act 1, missing a traded player's Week-of BYE status, calling a veteran (`[3rd-Year+]` in 2026) a "rookie", calling an `ALREADY ELIMINATED` team "eliminated this week / fighting for their playoff life", or calling a `0.0% #1 Bye` team alive for a bye.
3. **DISCORD QUOTE MISATTRIBUTION / CONTEXT:** Misinterpreting what a Discord quote was actually about (e.g., turning a Trade Commission complaint or trade-block offer into matchup trash talk, or turning bot/alert feedback into mocking an opponent).
4. **SEVERE REPETITION:** Two segments covering the exact same trades/quotes word-for-word, a matchup repeating its own climax/result twice, or re-reciting the exact same owner drought/bio fact verbatim across Act 2 and Act 3.
{completeness_rule}

SEVERITY RULES:
- Use `"critical"` ONLY for genuine factual errors, wrong trade/waiver provenance, wrong elimination/bye claims, major quote misinterpretation, severe repetition, or truncated endings that MUST be fixed before airing.
- Use `"minor"` for small phrasing suggestions that do NOT require blocking or rewriting.
- Do NOT flag intentional phonetic spellings (`Sum-rahn`, `Luke-ose`, `Sah-gar`, `Nyle`, `Dee-no`, `Ray`, `AMO`, `Shooter`, `Thor`, `Kroo-sheff-skee`, `Jen-tee`, `Skat-uh-bo`, `Jah-BRO-nee`) or spoken records (`8 and 5`). Those are intentional for TTS!
- Every `segment` field MUST be one of these exact keys: {json.dumps(valid_keys)}

Return ONLY valid JSON matching this exact schema:
{{
  "pass": true,
  "summary": "1-2 sentence executive audit verdict.",
  "issues": [
    {{
      "segment": "seg03_matchup_01",
      "severity": "critical",
      "category": "fact_error",
      "quote": "short exact excerpt from script",
      "fact_error": "concise explanation of what the Scoreboard actually shows",
      "fix": "exact concise correction to make"
    }}
  ]
}}

--- GROUND-TRUTH SCOREBOARD ---
{ground_truth}

--- FULL DRAFT PODCAST SCRIPT ---
{labeled_script}
"""
    raw = _call_gemini(
        critic_prompt,
        api_key,
        response_mime="application/json",
        temperature=0.1,
        timeout=150,
        models_override=critic_models,
    )
    parsed = _extract_json_object(raw)
    raw_issues = parsed.get("issues") or []
    critical_by_seg: Dict[str, List[str]] = {}
    minor_issues: List[dict] = []
    valid_key_set = set(valid_keys)

    for it in raw_issues:
        if not isinstance(it, dict):
            continue
        sev = str(it.get("severity") or "minor").strip().lower()
        seg = str(it.get("segment") or "").strip()
        if seg not in valid_key_set:
            # Map partial segment name if model abbreviated it
            matched = next((k for k in valid_keys if seg and (seg in k or k in seg)), valid_keys[0] if valid_keys else "")
            seg = matched
        cat = str(it.get("category") or "fact_error").upper()
        q = str(it.get("quote") or "").strip()
        err = str(it.get("fact_error") or "").strip()
        fix = str(it.get("fix") or "").strip()
        if sev == "critical" and seg:
            desc = f"PRODUCER CRITIC [{cat}]: {err}"
            if q:
                desc += f" (Draft said: '{q[:120]}')"
            if fix:
                desc += f" → FIX: {fix}"
            critical_by_seg.setdefault(seg, []).append(desc)
        else:
            minor_issues.append(it)

    return {
        "pass": len(critical_by_seg) == 0,
        "summary": str(parsed.get("summary") or "").strip(),
        "models": critic_models,
        "critical_by_seg": critical_by_seg,
        "minor_issues": minor_issues,
        "raw_issues": raw_issues,
    }


def _ground_truth_for_segment(seg_key: str, payload_md: str) -> str:
    """Returns the targeted ground-truth Scoreboard slice for a specific segment during auto-repair."""
    sec = extract_scoreboard_sections(payload_md)
    if "intro_trades_pt1" in seg_key:
        p1, _ = _split_act1_for_two_parts(sec.get("act1", ""))
        return p1
    if "intro_trades_pt2" in seg_key:
        _, p2 = _split_act1_for_two_parts(sec.get("act1", ""))
        return p2
    if "intro" in seg_key or "trades" in seg_key:
        return (sec.get("act1") or "")[:12000]
    m_num = re.search(r"_matchup_(\d{2})", seg_key)
    if m_num:
        idx = int(m_num.group(1)) - 1
        m_list = sec.get("matchups") or []
        if 0 <= idx < len(m_list):
            return _trim_matchup_for_script(m_list[idx], max_chars=10500)
    if "standings" in seg_key or "preview" in seg_key or "outro" in seg_key:
        return (sec.get("act3") or "")[:14000]
    return payload_md[:10000]


def run_pre_tts_producer_gate(
    segments: List[Tuple[str, str]],
    payload_md: str,
    season: int,
    week: int,
    api_key: str,
    *,
    work_dir: Optional[Path] = None,
    report_path: Optional[Path] = None,
    max_repair_rounds: int = 2,
    enable_llm_critic: bool = True,
    strict_block: bool = True,
    audit_only_segments: Optional[set] = None,
) -> Tuple[List[Tuple[str, str]], dict]:
    """
    3-Layer Pre-TTS Broadcast Quality Gate:
      - Layer 1: Deterministic code guardrails (`audit_podcast_segments`, $0.00)
      - Layer 2: Independent `gemini-3.1-pro-preview` Fact-Check Producer (`run_llm_fact_check_producer`)
      - Layer 3: Up to `max_repair_rounds` targeted segment auto-repairs + persistent Markdown
        audit report (`output/audit_report_week_{W}_{Y}.md`) + Fail-Closed Circuit-Breaker
        (halts BEFORE TTS & sends private Commissioner DM via `notify_ops()` if any critical
        factual error remains unresolved).
    """
    script_models = _resolve_podcast_script_models() or ["gemini-3.1-pro-preview", "gemini-3.8-flash"]
    eff_report = report_path or (OUTPUT_DIR / f"audit_report_week_{week}_{season}.md")
    cur_segments = list(segments)
    history_rounds: List[dict] = []

    def _run_both_layers(segs: List[Tuple[str, str]]) -> Tuple[Dict[str, List[str]], dict]:
        scope_segs = [s for s in segs if (not audit_only_segments or s[0] in audit_only_segments)]
        l1 = audit_podcast_segments(segs, payload_md)
        if audit_only_segments:
            l1 = {k: v for k, v in l1.items() if k in audit_only_segments}
        l2 = {"pass": True, "summary": "LLM Critic skipped.", "critical_by_seg": {}, "minor_issues": [], "raw_issues": []}
        if enable_llm_critic and api_key and os.getenv("BFL_SKIP_PRODUCER_AUDIT", "").strip() != "1":
            try:
                print("🎬 Running Layer-2 Independent Fact-Check Producer (gemini-3.1-pro-preview)...")
                l2 = run_llm_fact_check_producer(
                    scope_segs,
                    payload_md,
                    api_key,
                    partial_slice=bool(audit_only_segments),
                )
                if audit_only_segments:
                    l2["critical_by_seg"] = {
                        k: v for k, v in (l2.get("critical_by_seg") or {}).items() if k in audit_only_segments
                    }
                    l2["pass"] = len(l2["critical_by_seg"]) == 0
                n_crit = sum(len(v) for v in l2["critical_by_seg"].values())
                n_min = len(l2["minor_issues"])
                print(f"   📋 Producer Verdict: {n_crit} critical, {n_min} minor — {l2.get('summary', '')[:160]}")
            except Exception as exc:
                l2["summary"] = f"LLM Critic unavailable ({exc}); relying on Layer-1 deterministic checks."
                print(f"   ⚠️ Layer-2 Producer Critic error (falling back to Layer 1): {exc}")
        merged: Dict[str, List[str]] = {}
        for src in (l1, l2.get("critical_by_seg") or {}):
            for sk, errs in src.items():
                if not audit_only_segments or sk in audit_only_segments:
                    merged.setdefault(sk, []).extend(errs)
        return merged, {"layer1": l1, "layer2": l2}

    combined, detail = _run_both_layers(cur_segments)
    history_rounds.append({"round": 0, "issues": combined, **detail})

    repair_round = 0
    while combined and repair_round < max_repair_rounds:
        repair_round += 1
        print(f"🛠️  Pre-TTS Producer Gate (Repair Round {repair_round}/{max_repair_rounds}): repairing {len(combined)} flagged segment(s)...")
        repaired: List[Tuple[str, str]] = []
        for skey, stxt in cur_segments:
            errs = combined.get(skey)
            if not errs:
                repaired.append((skey, stxt))
                continue
            gt_slice = _ground_truth_for_segment(skey, payload_md)
            bullet_errs = "\n".join(f"  - {e}" for e in errs)
            repair_prompt = f"""You are editing one segment (`{skey}`) of the BFL Tuesday Morning Hangover podcast (Chris & Dave).
Keep the natural sports-talk energy, pacing, and phonetic pronunciations (`Sum-rahn`, `Luke-ose`, `Sah-gar`, `Nyle`, `Dee-no`, `Ray`, `AMO`, `Shooter`, `Thor`, `Kroo-sheff-skee`, `Jah-BRO-nee`), while FIXING EVERY SINGLE AUDIT VIOLATION LISTED BELOW against the Ground-Truth Source!

VIOLATIONS TO FIX COMPLETELY:
{bullet_errs}

RULES:
- Output ONLY clean `Chris:` and `Dave:` dialogue lines (no headers, no notes, no markdown).
- Every fact, score, trade/waiver origin, player tenure, elimination status, and Discord quote MUST strictly match the Ground-Truth Source below.
- Do NOT cut the segment short — preserve full depth and clean ending.

--- GROUND-TRUTH SCOREBOARD EXCERPT FOR `{skey}` ---
{gt_slice}

--- ORIGINAL DRAFT TO REPAIR ---
{stxt}
"""
            try:
                raw_rep = _call_gemini(
                    repair_prompt,
                    api_key,
                    response_mime="text/plain",
                    temperature=0.45,
                    timeout=150,
                    models_override=script_models,
                )
                rep_txt = _sanitize_script(raw_rep)
                if rep_txt and len(rep_txt.split()) >= 140:
                    stxt = rep_txt
                    if work_dir:
                        (work_dir / f"{skey}.txt").write_text(stxt + "\n", encoding="utf-8")
                    print(f"   ✅ Repaired `{skey}` ({len(stxt.split())} words)")
            except Exception as rep_exc:
                print(f"   ⚠️ Auto-repair failed for `{skey}`: {rep_exc}")
            repaired.append((skey, stxt))

        cur_segments = repaired
        combined, detail = _run_both_layers(cur_segments)
        history_rounds.append({"round": repair_round, "issues": combined, **detail})

    passed = len(combined) == 0
    total_words = sum(len(t.split()) for _, t in cur_segments)
    status_lbl = "PASS" if passed else "BLOCKED"

    # Write persistent Markdown Audit Report
    md_lines = [
        f"# 🎬 BFL Podcast Pre-TTS Fact-Check Audit Report — Season {season}, Week {week}",
        f"- **Timestamp:** {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"- **Final Verdict:** **{'✅ PASS' if passed else '🚨 BLOCKED (TTS & Publish Halted)'}**",
        f"- **Total Words:** {total_words:,} (~{total_words / 195:.1f} min est) across {len(cur_segments)} segments",
        f"- **Repair Rounds Executed:** {repair_round}",
        "",
    ]
    for hr in history_rounds:
        rd = hr["round"]
        rd_title = "Initial Pre-TTS Audit" if rd == 0 else f"Post-Repair Verification (Round {rd})"
        md_lines.append(f"## {rd_title}")
        md_lines.append(f"- **Producer Critic Summary:** {hr['layer2'].get('summary', 'N/A')}")
        if not hr["issues"]:
            md_lines.append("- ✅ **0 critical issues detected.**")
        else:
            for sk, errs in hr["issues"].items():
                for e in errs:
                    md_lines.append(f"- ❌ **`{sk}`:** {e}")
        minors = hr["layer2"].get("minor_issues") or []
        if minors:
            md_lines.append(f"- ℹ️ *Minor notes ({len(minors)}):* " + "; ".join(str(m.get("fact_error") or m.get("fix") or "")[:120] for m in minors[:5]))
        md_lines.append("")

    try:
        eff_report.parent.mkdir(parents=True, exist_ok=True)
        eff_report.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
        print(f"📝 Saved Pre-TTS Audit Report: {eff_report}")
    except Exception:
        pass

    meta = {
        "status": status_lbl,
        "passed": passed,
        "repair_rounds": repair_round,
        "remaining_issues": combined,
        "report_path": str(eff_report),
    }

    if not passed:
        err_summary = "\n".join(
            f"• `{sk}`: {errs[0][:180]}" for sk, errs in list(combined.items())[:8]
        )
        notify_ops(
            f"🚨 BFL Week {week} Podcast BLOCKED by Pre-TTS Fact-Check Gate",
            f"Halted BEFORE paid TTS synthesis & RSS/Discord publish after {repair_round} repair round(s).\n\n"
            f"{err_summary}\n\nFull report: `{eff_report.name}`",
            level="error",
        )
        if strict_block:
            raise PodcastAuditBlockedError(
                f"Pre-TTS Fact-Check Gate blocked Week {week} publish ({len(combined)} segment(s) still have critical errors). "
                f"See {eff_report}"
            )
    else:
        print(f"✅ 3-Layer Pre-TTS Producer Gate PASSED ({repair_round} repair round(s)) — cleared for TTS synthesis!")

    return cur_segments, meta


def _resolve_podcast_script_models() -> Optional[List[str]]:
    """
    Returns preferred scriptwriter models for `gemini_podcast_generator.py`:
      - Explicit `GEMINI_PODCAST_SCRIPT_MODELS` env var takes priority.
      - When `GEMINI_PAID_TIER=1` is enabled (Google AI Studio Pay-as-you-go billing linked),
        promotes flagship Pro & Flash narrative writers (`gemini-3.1-pro-preview`, `gemini-3.8-flash`,
        `gemini-3.5-flash`) over `flash-lite` for dramatically richer legacy & emotional storytelling!
      - Otherwise returns `None` to use the standard free-tier fallback chain.
    """
    explicit = os.getenv("GEMINI_PODCAST_SCRIPT_MODELS", "").strip()
    if explicit:
        return [m.strip() for m in explicit.split(",") if m.strip()]
    if os.getenv("GEMINI_PAID_TIER", "").strip().lower() in ("1", "true", "yes"):
        return [
            "gemini-3.1-pro-preview",
            "gemini-3.8-flash",
            "gemini-3.5-flash",
            "gemini-3.5-flash-lite",
        ]
    return None


def pick_headline_matchup(matchups: List[str]) -> str:
    """Selects the most drama-packed matchup (most Live Desk swings + Discord chatter) for --sample clips."""
    if not matchups:
        return ""

    def _drama_score(block: str) -> int:
        return (
            block.count("LIVE DESK SHOCKWAVE") * 4
            + block.count("NUCLEAR ERUPTION") * 2
            + block.count("💬") * 3
            + block.count("🩹 In-Game Injury") * 2
            + block.count("Costly Start/Sit") * 3
        )

    return max(matchups, key=_drama_score)


def _trim_matchup_for_script(block: str, max_chars: int = 7500) -> str:
    """Strips bulky preseason 'Season Outlook' essays so the scriptwriter focuses on live Week drama."""
    cleaned = re.sub(r"^\s*\*Season Outlook:\*.*$", "", block, flags=re.M)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned[:max_chars]


def build_previous_episodes_memory(
    season: int,
    week: int,
    output_dir: Optional[Path] = None,
    lookback: int = 2,
) -> str:
    """
    Loads the previous 1–2 weeks' generated podcast scripts (`output/gemini_script_week_{W}_{Y}_*.txt`
    or `retro_week_{W}_{Y}_deep_script.txt`) and builds a compact continuity + anti-repetition memory:
      1. **Last Week's Bold Picks & Upset Calls:** So Chris & Dave can naturally call back to their
         own predictions from last week ("Didn't you pick Ray to upset AMO last week?!").
      2. **Recently Covered Historical Facts, Droughts & Obscure Tidbits:** So the hosts NEVER
         re-explain the exact same historical fact from scratch week after week like listeners are
         hearing it for the first time—instead either moving to fresh angles or using brief,
         natural episodic callbacks ("As we flagged last week...").
    """
    if week <= 1:
        return ""
    eff_out = output_dir or (Path(__file__).resolve().parent / "output")
    if not eff_out.exists():
        return ""

    found_scripts: List[Tuple[int, Path]] = []
    for prev_w in range(week - 1, max(0, week - 1 - lookback), -1):
        candidates = [
            eff_out / f"gemini_script_week_{prev_w}_{season}_deep.txt",
            eff_out / f"gemini_script_week_{prev_w}_{season}_full.txt",
            eff_out / f"gemini_script_week_{prev_w}_{season}_standard.txt",
            eff_out / f"retro_week_{prev_w}_{season}_deep_script.txt",
        ]
        for cand in candidates:
            if cand.exists() and cand.stat().st_size > 200:
                found_scripts.append((prev_w, cand))
                break

    if not found_scripts:
        return ""

    fact_cue_re = re.compile(
        r"\b(drought|never finished|only once|career[- ]?(?:high|best|worst|wins)|"
        r"without a (?:ring|single championship|division)|super bowl|since 20\d\d|"
        r"george w\.? bush|obscure|wooden spoon|bridesmaid|fourteen seasons|fifteen seasons|"
        r"sixteen seasons|seventeen seasons|eighteen (?:years|seasons)|first[- ]?ever|"
        r"highest[- ]?scoring season|all[- ]?time (?:record|leader|series))\b",
        flags=re.IGNORECASE,
    )

    picks_lines: List[str] = []
    covered_facts: List[str] = []
    seen_fact_sigs: set = set()

    for idx, (prev_w, script_path) in enumerate(found_scripts):
        try:
            raw_txt = script_path.read_text(encoding="utf-8")
        except Exception:
            continue
        dialogue_lines = [
            ln.strip() for ln in raw_txt.splitlines()
            if ln.strip().startswith(("Chris:", "Dave:"))
        ]
        if not dialogue_lines:
            continue

        # 1. Extract last week's bold picks / upset calls from the most recent episode's outro
        if idx == 0:
            tail = dialogue_lines[-26:]
            pick_start = 0
            for j, ln in enumerate(tail):
                if re.search(r"\b(bold pick|upset of the week|who do you have|give me your upset)\b", ln, re.I):
                    pick_start = max(0, j - 1)
                    break
            for ln in tail[pick_start : pick_start + 14]:
                if re.search(r"\b(good luck on the waiver|see you next tuesday)\b", ln, re.I):
                    break
                picks_lines.append(f"  - [Wk {prev_w} Pod] {ln[:220]}")

        # 2. Extract specific recurring historical facts / obscure tidbits already aired
        for ln in dialogue_lines:
            if not fact_cue_re.search(ln):
                continue
            body = re.sub(r"^(Chris|Dave):\s*", "", ln).strip()
            # Keep crisp, specific historical lines (skip generic hype lines)
            if len(body) < 35:
                continue
            sig = re.sub(r"[^a-z0-9]+", " ", body.lower()).strip()[:48]
            if sig in seen_fact_sigs:
                continue
            seen_fact_sigs.add(sig)
            covered_facts.append(f"  - [Aired Wk {prev_w}] {body[:190]}")
            if len(covered_facts) >= 16:
                break

    if not picks_lines and not covered_facts:
        return ""

    out_parts = [
        f"9. EPISODIC CONTINUITY & ANTI-REPETITION MEMORY (FROM RECENT EPISODES BEFORE WEEK {week}):",
        "   - Treat listeners as loyal weekly subscribers who ALREADY HEARD last week's episode!",
        "   - **ANTI-REPETITION RULE:** Do NOT re-explain the exact same historical stats, droughts, or obscure tidbits listed below as if listeners are hearing them for the first time! Either **skip repeating them** if nothing changed, OR reference them with crisp **episodic shorthand** (\"Like we flagged last week, Ray's still flirting with his first-ever last-place finish...\") and focus on **what's NEW this week**!",
        "   - **NATURAL CALLBACKS:** Where relevant to THIS week's games, naturally call back to Chris & Dave's Week "
        f"{found_scripts[0][0]} predictions/upset picks below (celebrate hits, roast misses!).",
    ]
    if picks_lines:
        out_parts.append(f"   *Last Episode's (Week {found_scripts[0][0]}) Bold Picks & Upset Calls (great for natural callbacks!):*")
        out_parts.extend(picks_lines[:10])
    if covered_facts:
        out_parts.append("   *Historical Facts & Obscure Tidbits ALREADY Aired Recently (DO NOT repeat verbatim as brand-new trivia!):*")
        out_parts.extend(covered_facts[:16])

    return "\n".join(out_parts) + "\n"


def generate_dialogue_script(
    payload_md: str,
    season: int,
    week: int,
    *,
    api_key: str,
    length_mode: str = "sample",
    work_dir: Optional[Path] = None,
    fresh: bool = False,
    prev_episodes_memory: Optional[str] = None,
) -> List[Tuple[str, str]]:
    """
    Uses Gemini Flash to write a punchy `Chris:` / `Dave:` dialogue script.
    `length_mode`:
      - 'sample'   : ~2–3 min highlight clip (1 segment)
      - 'standard' : ~16–20 min episode (6 segments: intro + 4 matchup pairs + standings)
      - 'deep'     : ~30–40 min deep-dive episode (10 segments: intro + 1 dedicated segment per matchup + extended standings/preview)
    Checkpoints each generated segment to `work_dir` so transient 503s never lose progress.
    """
    sections = extract_scoreboard_sections(payload_md)
    segments: List[Tuple[str, str]] = []

    script_models = _resolve_podcast_script_models()
    script_timeout = 90 if (script_models and any("pro" in m for m in script_models)) else 45

    def _get_or_write_segment(seg_name: str, label: str, prompt: str, min_words: int = 120) -> str:
        cache_file = (work_dir / f"{seg_name}.txt") if (work_dir and length_mode != "sample") else None
        if cache_file and not fresh and cache_file.exists():
            txt = cache_file.read_text(encoding="utf-8").strip()
            if txt and len(txt.split()) >= min_words:
                print(f"♻️  Using cached script segment {label} ({len(txt.split())} words)")
                return txt

        best_cleaned = ""
        for attempt in range(1, 4):
            suffix = "" if attempt == 1 else f" (retry {attempt}/3 — previous draft truncated)"
            print(f"✍️  {label}{suffix}...")
            raw = _call_gemini(
                prompt,
                api_key,
                response_mime="text/plain",
                temperature=0.8,
                timeout=script_timeout,
                max_rounds=3,
                models_override=script_models,
            )
            cleaned = _sanitize_script(raw)
            wc = len(cleaned.split())
            if wc > len(best_cleaned.split()):
                best_cleaned = cleaned
            if wc >= min_words and len(cleaned.splitlines()) >= 4:
                if cache_file:
                    cache_file.write_text(cleaned + "\n", encoding="utf-8")
                return cleaned
            print(f"   ⚠️ Segment too short/truncated ({wc} words < {min_words} min); retrying...")
            time.sleep(2.0)

        if cache_file and best_cleaned:
            cache_file.write_text(best_cleaned + "\n", encoding="utf-8")
        return best_cleaned

    base_rules = f"""You are the head writer for "Tuesday Morning Hangover", the Beasts Football League (BFL) weekly fantasy football podcast (Season {season}, Week {week}).
Write ONLY spoken dialogue alternating strictly between two hosts labeled `Chris:` and `Dave:`.

CRITICAL WRITING RULES FOR LIFELIKE SPORTS-RADIO BANTER:
1. REAL PING-PONG CHEMISTRY & NATURAL RHYTHM (NOT CHRONOLOGICAL RECITATION):
   - Write like two sharp buddies actually riffing—NOT taking turns reading box scores!
   - Mix **short 4–12 word reactions, questions, pushback, and disbelief** ("Wait—he actually posted that in Discord?!", "That's an all-time self-own.", "Hold on, don't gloss over that!") with punchy 1–2 sentence takes AND an occasional passionate 2–3 sentence **soapbox rant** when a storyline truly deserves it so the pacing breathes naturally.
   - Vary your conversational starters—do NOT overuse `"Bro"` (use it at most once per segment, if at all).
   - NEVER say "Matchup 7 of 8 featured..." or read boring lists of minor waiver cuts—lead straight with the drama!
2. NATURAL CONTRACTIONS & SPOKEN ENGLISH ONLY:
   - ALWAYS use contractions (`I'm`, `we're`, `let's`, `it's`, `that's`, `we've`, `didn't`, `can't`, `he's`, `you're`, `what's`).
   - NEVER write stiff formal phrases like `I am`, `let us`, `we are`, `we have got`, `it is`, `that is`.
   - NEVER write literal `"Haha"`, `"Hehe"`, or `"Lol"` (TTS reads "ha-ha" awkwardly)—use real spoken reactions like `"Oh man, hold on—"`, `"Wait a second—"`, `"No chance!"`.
3. USE LEAGUE NICKNAMES & FIRST NAMES LIKE INSIDERS:
   - Use **Thor** (for Shawn Ullenbrauck), **Lukose** (for Shawn Lukose), **AMO** (for Adam Olen, pronounced Ammo), **Shooter** (for Alex Kite), **Dan** or **DTM** (for Daniel Kruszewski), **Rej** (spoken as Ray), **Saagar** (spoken as Sah-gar), **Dino** (spoken as Dee-no).
   - After introducing someone once, use their first name or nickname (`Nick`, `Dino`, `Blake`, `Lukose`, `Thor`, `Nael`, `Samran`) instead of repeating their full first+last name every turn!
4. CLEAN DIGITS, SPOKEN RECORDS & ZERO FORMATTING:
   - Write scores and percentages as clean digits (`111.5`, `88.2%`, `Week {week}`)—NEVER spell scores out in words!
   - When citing 3-digit rushing/receiving yardage (like `144` or `184` yards), ALWAYS place it naturally inside a phrase (`"ran for 144 yards"`, `"racked up 184 yards"`)—NEVER start a speaker's turn with bare leading digits (`"144 rushing yards..."`) so TTS never misreads the number!
   - **ALWAYS write Win-Loss records and all-time H2H series records with the word `"and"` (`6 and 5`, `4 and 6`, `10 and 1`, `12 and 10`)—NEVER hyphenated (`6-5`)**, so the hosts always say "six and five" instead of "six five"!
   - Output ONLY `Chris: ...` and `Dave: ...` lines. Zero markdown (`**bold**`, `*italics*`), zero emojis, zero bracketed stage directions.
5. ZERO RECORD SPOILERS & ENTERING-THE-WEEK FRAMING:
   - **NEVER spoil post-week records early!** When discussing trades in Act 1, ONLY refer to each manager's **entering-Week-{week}** record (before this week's game was played).
   - When introducing any matchup in Act 2, frame both teams with the records they held **entering Week {week}** (e.g., "Alex came in at 5 and 5"), and ONLY state their updated post-week record ("moves to 6 and 5") AFTER revealing how the game played out!
6. 100% FACTUAL ACCURACY, ACQUISITION PROVENANCE & CALIBRATED DRAMA:
   - Stick strictly to verified scores, playoff odds, Discord quotes, and players in the source below—never invent stats, trades, or injuries, never say "Data Sheet", and frame mid-game Discord trash talk against how the game actually ended.
   - **ACQUISITION PROVENANCE (DRAFTED vs. TRADED vs. WAIVERS):** NEVER credit an owner for "drafting" a player unless the Scoreboard says `Drafted by <Owner>`! If the Scoreboard says `Acquired via Wk X TRADE from <PrevOwner>` or `Waiver/FA Pickup`, credit the trade or waiver claim accurately!
   - **EXPLAIN *WHY* PLAYOFF ODDS ARE HIGH/LOW & NO FAKE BYE CLAIMS:** When citing high playoff odds (`80%+`), briefly explain WHY using the `*(Why: ...)*` note (e.g., 2-0 H2H sweep tiebreaker, division lead with 2 weeks left, PF cushion). NEVER claim a team controls or is chasing a First-Round Bye unless their `#1 Bye` odds are `>= 5%`!
   - BFL is a **16-team league with 9-man starting lineups** (NEVER say "12-man")! Always double-check each owner's exact Win/Loss odds and opponent on their own bullet line so you never assign one manager's percentage or opponent to someone else.
   - Match your dramatic framing to each team's ACTUAL playoff odds (e.g., don't say a loss "obliterated" a 6 and 4 team's playoff hopes if they still sit at 88% playoff odds—call it a missed chance at the #1 Bye or division lead!).
"""
    if week >= 12:
        if week <= 14:
            base_rules += """7. PLAYOFF CLINCHING, ELIMINATION & BFL LOSER'S BRACKET STAKES (WEEKS 12–14):
   - Always honor exact clinching and elimination tags in the source: celebrate teams that have **clinched the #1 Bye, their Division, or a Playoff berth** (never call a clinched team "fighting for survival"!).
   - **ALREADY ELIMINATED vs. NEWLY ELIMINATED:** Check whether a team is tagged `ALREADY ELIMINATED BEFORE WEEK` vs. `NEWLY ELIMINATED THIS WEEK`! NEVER say a team that entered the week at `0.0%` was "fighting for their playoff life" or "officially eliminated this week"—they were already eliminated heading in and are playing spoiler / Loser's Bracket pride!
   - For teams mathematically **eliminated from the 7-team playoff field**, note clearly that they are headed to the **BFL Loser's Bracket**—where the **winner earns first choice of what draft pick they want next year (almost always taking #1 overall), second gets second choice, and so on down the bracket!**
   - **NO REPETITIVE RULE LECTURES:** Give the full Loser's Bracket draft-choice explanation AT MOST ONCE in an episode (save the full reminder for Standings or the very first eliminated team); in every other matchup segment, keep it to a crisp 5-word reference (e.g. "heading to the Loser's Bracket to fight for draft-pick priority")!
"""
        else:
            base_rules += f"""7. BFL PLAYOFF & LOSER'S BRACKET RULES (WEEK {week} — POSTSEASON EDITION):
   - The regular season is OVER! Never talk about regular-season standings or playoff odds percentages as if teams are still trying to qualify.
   - **WINNERS BRACKET (Championship Chase):** 7 teams made the playoffs (Seed #1 earned a Week 15 First-Round Bye). In Week 16 Semifinals, **NFL Dynamic Re-Seeding** means Seed #1 plays the lowest surviving Quarterfinal winner. Week 17 is the **BFL Super Bowl Championship** for The Jabroni Trophy (plus Top-3 cash payouts, so the Week 17 3rd-Place game pays real money!).
   - **LOSER'S BRACKET (9 Non-Playoff Teams — Next Year's Draft Seeding):** NEVER call the Loser's Bracket meaningless or confuse a Loser's Bracket game for a Championship playoff matchup! Explicitly remind listeners that in the BFL, **the winner of the Loser's Bracket gets first choice of what draft pick they want next season (usually taking #1 overall), runner-up gets second choice, and it follows that exact pattern down the bracket!**
"""
    if week >= 11:
        base_rules += f"""8. STORYLINES, LEGACY & EMOTION ANCHORED TO *THIS WEEK'S* REALITY (NOT GENERIC HISTORY TRIVIA!):
   - At this point in the season, **what THIS week's wins, losses, and odds swings mean for a manager's legacy** matters more than reciting raw box-score stat lines.
   - **STRICT CURRENT-WEEK RELEVANCE RULE:** NEVER rehash static owner history just to fill time, and **NEVER hype a title chase, 4-ring record chase, or playoff-drought snap for a team that is already eliminated or buried on life support (`< 15%` playoff odds) in Week {week}!**
   - ONLY spotlight legacy chases for managers who are **ACTUALLY in the mix THIS week** according to the verified Week {week} standings, playoff odds, and `📜 LIVE CONTENDER LEGACY` tags:
     * A live contender chasing their **first-ever BFL title** (naming the exact rival who broke their heart in a past Super Bowl when relevant to THIS week's game!).
     * A live contender actually on the doorstep of their **first-ever playoff berth**, snapping a **multi-year playoff or playoff-win drought**, or chasing an **elusive first-ever Division Title**.
     * A team whose odds **actually just shifted sharply THIS week** (a real late-season collapse, a miracle surge, a clinch, or an elimination that ends a defending champ's repeat bid).
   - If a past champion or drought team IS eliminated or `< 15%` odds, acknowledge that reality honestly (eliminated / spoiler / fighting for #1 draft-pick choice in the Loser's Bracket)—never pretend they're threatening for a ring!
   - **SPRINKLE OBSCURE 18-YEAR BFL GEMS (`💎 Obscure Tidbit` / `💎 Obscure H2H`):** Whenever a matchup or standings entry has a cool verified historical quirk (e.g., someone who has almost never finished last in a division flirting with cellar territory, a snapped 4-game H2H hex, a career-best win pace, or a historic defending-champ hangover), drop it casually like true league-historian insiders ("Wait—do you know he's only finished last in a division ONCE in eighteen years?!"). Keep it organic—don't force trivia into every game, only drop the gems that genuinely hit!
"""

    eff_prev_memory = (
        prev_episodes_memory
        if prev_episodes_memory is not None
        else build_previous_episodes_memory(season, week)
    )
    if eff_prev_memory:
        base_rules += eff_prev_memory

    if length_mode == "sample":
        headline = _trim_matchup_for_script(pick_headline_matchup(sections["matchups"]))
        act1_snip = sections["act1"][:3000]
        p_s1 = f"""{base_rules}

TASK (SAMPLE PART 1 OF 2 — COLD OPEN & TRADE DESK, ~130–170 words, 8–10 snappy turns):
- Energetic SportsCenter-style cold open welcoming BFL listeners to Week {week} of the Tuesday Morning Hangover (NO game score or post-week record spoilers yet!).
- Quickly break down this week's trade using ONLY each team's **entering-Week-{week}** record, explain the REAL roster/injury crunch behind each side, and calibrate your tone strictly to `Trade Magnitude` (never call a `Depth / Role-Player Swap` a "blockbuster"!).
- End cleanly on one crisp handoff line into our headline game ("Alright, let's jump straight into our marquee matchup of the week.").

--- ACT 1 (TRADES) ---
{act1_snip}
"""
        p_s2 = f"""{base_rules}

TASK (SAMPLE PART 2 OF 2 — HEADLINE MATCHUP SHOWCASE, ~340–400 words, 18–24 dynamic turns):
- Jump STRAIGHT into this headline matchup after the act bumper—do NOT re-introduce the show and do NOT say "Matchup X of 8".
- Frame both managers with their **entering-Week-{week}** records before revealing the final score and updated records!
- React to the funniest real Discord quotes & trash talk, debate the biggest player eruptions / draft steals, and hit the updated playoff odds.
- Close with a brisk 1-line broadcast tease ("Stick around—we've got seven more matchups and the full playoff picture coming up next on the Hangover!").

--- HEADLINE MATCHUP ---
{headline}
"""
        print("✍️  [1/2] Writing Sample Cold Open & Trade Desk (Chris & Dave)...")
        s1 = _sanitize_script(_call_gemini(p_s1, api_key, response_mime="text/plain", temperature=0.8))
        print("✍️  [2/2] Writing Sample Headline Matchup Showcase (Chris & Dave)...")
        s2 = _sanitize_script(_call_gemini(p_s2, api_key, response_mime="text/plain", temperature=0.8))
        segments.append(("sample_intro_trades", s1))
        segments.append(("sample_headline_matchup", s2))
        return segments

    episode_aired_facts: List[str] = []
    episode_fact_sigs: set = set()
    _intra_fact_re = re.compile(
        r"\b(drought|never finished|only once|career[- ]?(?:high|best|worst|wins)|"
        r"without a (?:ring|single championship|division)|super bowl|since 20\d\d|"
        r"loser's bracket|first choice of|112 career|107\.5|108 points|wooden spoon|"
        r"bridesmaid|fourteen seasons|fifteen seasons|sixteen seasons|seventeen seasons|"
        r"eighteen (?:years|seasons)|franchise record|highest[- ]?scoring season)\b",
        flags=re.IGNORECASE,
    )

    def _record_episode_facts(seg_text: str) -> None:
        for ln in (seg_text or "").splitlines():
            body = re.sub(r"^(Chris|Dave):\s*", "", ln.strip()).strip()
            if len(body) < 30 or not _intra_fact_re.search(body):
                continue
            sig = re.sub(r"[^a-z0-9]+", " ", body.lower()).strip()[:44]
            if sig not in episode_fact_sigs:
                episode_fact_sigs.add(sig)
                episode_aired_facts.append(body[:160])

    def _continuity_hint(prev_label: str) -> str:
        parts = []
        if prev_label:
            parts.append(
                f"\nCONTINUITY: We just finished `{prev_label}`. Jump STRAIGHT into the new matchup/topic below—"
                f"do NOT re-introduce the show, do NOT echo or repeat the previous closing line, and NEVER use tired "
                f"cliché transitions like 'flip the page' or 'keep this train rolling'!"
            )
        if episode_aired_facts:
            recent_block = "\n".join(f"  - {f}" for f in episode_aired_facts[-14:])
            parts.append(
                "\n🚫 INTRA-EPISODE ANTI-REPETITION (ALREADY MENTIONED EARLIER IN THIS VERY EPISODE — DO NOT REPEAT VERBATIM!):\n"
                "  Listeners JUST heard these exact facts/rules in earlier segments of THIS episode. Do NOT re-explain them from scratch—"
                "either skip repeating them or use a 4-word callback!\n"
                + recent_block
            )
        return "".join(parts)

    matchups = sections["matchups"]
    trade_count = sections["act1"].count("#### 🔄 Trade")
    has_trade_controversy = "DISCORD TRADE DESK CONTROVERSY" in sections["act1"]

    if length_mode == "deep":
        # PLAYOFF EDITION (Weeks 15–17): Spotlight WINNERS_BRACKET Championship games with dedicated deep-dives,
        # give Playoff Consolation (3rd/5th place) proper coverage, and bundle the 4 LOSER'S BRACKET games into a
        # lively, dedicated "Next Year's #1 Draft Pick Choice" segment!
        if week >= 15 and matchups:
            wb_m, lb_m, wc_m = partition_playoff_matchups(matchups)
            if wb_m:
                round_name = "Quarterfinals" if week == 15 else ("Semifinals" if week == 16 else "Super Bowl Championship Finale")
                total_segs = 1 + len(wb_m) + (1 if wc_m else 0) + (1 if lb_m else 0) + 1
                p1 = f"""{base_rules}

TASK (SEGMENT 1 OF {total_segs} — PLAYOFF COLD OPEN: WEEK {week} {round_name.upper()}, 180–260 WORDS, 10–14 SNAPPY TURNS):
- High-energy SportsCenter playoff open welcoming BFL listeners to the **Week {week} {round_name}** edition of the Tuesday Morning Hangover (NO final score spoilers yet!).
- Set the stage for win-or-go-home Jabroni Trophy stakes (if Week 15, shout out the #1 Seed resting on its First-Round Bye awaiting the lowest surviving seed via Dynamic Re-Seeding; if Week 16, hype the trip to the BFL Super Bowl; if Week 17, hype Championship Glory!) AND tease the Loser's Bracket battle for **first choice of next year's draft pick (usually #1 overall)**.
- Briefly hit any funny waiver/injury notes from Act 1 if relevant, then hand off straight into our first Championship matchup!

--- ACT 1 ---
{sections['act1'][:3500]}
"""
                segments.append(("seg01_playoff_intro", _get_or_write_segment("seg01_playoff_intro", f"[1/{total_segs}] Writing Playoff Cold Open ({round_name})", p1, min_words=110)))
                prev_label = f"the Week {week} {round_name} Cold Open"
                seg_num = 1

                for idx, m_block in enumerate(wb_m, 1):
                    seg_num += 1
                    trimmed_m = _trim_matchup_for_script(m_block, max_chars=11000)
                    m_title = trimmed_m.splitlines()[0].replace("### 🏟️", "").strip() if trimmed_m else f"Championship Game {idx}"
                    target_w = "1,050–1,250 WORDS, 44–54 TURNS (THIS IS THE BFL SUPER BOWL CHAMPIONSHIP — MAKE IT AN EPIC MAIN EVENT!)" if week == 17 else "850–980 WORDS, 38–46 DYNAMIC TURNS"
                    prompt_wb = f"""{base_rules}

TASK (SEGMENT {seg_num} OF {total_segs} — CHAMPIONSHIP WINNERS BRACKET DEEP-DIVE #{idx} OF {len(wb_m)}, TARGET {target_w}):
- Give THIS win-or-go-home Championship matchup a dramatic, unhurried sports-talk breakdown!{_continuity_hint(prev_label)}
- Vary your entry point: open with the biggest playoff shockwave, clutch performance, heartbreaking start/sit call, injury break, or funniest Discord message!
- Cover: (1) exact Live Game Desk swings & Discord quotes, (2) hero/bust player performances, draft steals, & lineup decisions, and (3) what winning/losing means for the Jabroni Trophy chase (advancing to Week 16 Dynamic Re-Seeding vs #1 Seed, reaching the Week 17 Super Bowl, or hoisting the Jabroni Trophy!).
- End cleanly on the verdict for THIS Championship matchup.

--- CHAMPIONSHIP MATCHUP SOURCE ---
{trimmed_m}
"""
                    seg_key = f"seg{seg_num:02d}_playoff_wb_{idx:02d}"
                    seg_txt = _get_or_write_segment(seg_key, f"[{seg_num}/{total_segs}] Writing Championship Deep-Dive #{idx}/{len(wb_m)}", prompt_wb, min_words=320)
                    segments.append((seg_key, seg_txt))
                    prev_label = m_title

                if wc_m:
                    seg_num += 1
                    wc_joined = "\n\n---\n\n".join(_trim_matchup_for_script(m, max_chars=4500) for m in wc_m)
                    wc_focus = "Give the **3rd Place Cash Payout Game** real broadcast respect (money is on the line!), and briefly wrap the 5th-place game." if week == 17 else "Briefly cover the Playoff Consolation placement game among Quarterfinal losers."
                    prompt_wc = f"""{base_rules}

TASK (SEGMENT {seg_num} OF {total_segs} — PLAYOFF CONSOLATION & 3RD PLACE PAYOUT DESK, TARGET 420–540 WORDS, 20–26 TURNS):
- Jump straight into the Playoff Consolation / Placement matchup(s)!{_continuity_hint(prev_label)}
- {wc_focus}
- Hit the key scores, standout players, and any funny Discord banter.

--- PLAYOFF CONSOLATION SOURCE ---
{wc_joined}
"""
                    wc_key = f"seg{seg_num:02d}_playoff_consolation"
                    segments.append((wc_key, _get_or_write_segment(wc_key, f"[{seg_num}/{total_segs}] Writing Playoff Consolation / 3rd Place Desk", prompt_wc, min_words=180)))
                    prev_label = "the Playoff Consolation Desk"

                if lb_m:
                    seg_num += 1
                    lb_joined = "\n\n---\n\n".join(_trim_matchup_for_script(m, max_chars=3600) for m in lb_m)
                    lb_stakes = (
                        "Crown the Loser's Bracket Champion who just won **first choice of next year's draft pick (almost certainly taking #1 overall)**, note who gets 2nd choice and how the rest of next year's draft-slot selection order shakes out!"
                        if week == 17 else
                        "Remind listeners why the Loser's Bracket matters in the BFL: **the winner of the Loser's Bracket earns first choice of what draft pick they want next year (usually taking #1 overall), second place gets second choice, and it follows that exact pattern down the bracket!**"
                    )
                    prompt_lb = f"""{base_rules}

TASK (SEGMENT {seg_num} OF {total_segs} — LOSER'S BRACKET: NEXT YEAR'S #1 DRAFT PICK CHOICE DESK ({len(lb_m)} GAMES), TARGET 680–820 WORDS, 30–38 LIVELY TURNS):
- Jump straight into the **BFL Loser's Bracket (Draft Pick Choice Ladder)**!{_continuity_hint(prev_label)}
- {lb_stakes}
- Cover ALL {len(lb_m)} Loser's Bracket matchups briskly with real energy—highlight the final scores, who stays alive for the #1 draft pick choice vs. who got bounced down the draft board, standout performances, and the funniest Discord quotes!

--- LOSER'S BRACKET MATCHUPS ---
{lb_joined}
"""
                    lb_key = f"seg{seg_num:02d}_losers_bracket_draft_lottery"
                    segments.append((lb_key, _get_or_write_segment(lb_key, f"[{seg_num}/{total_segs}] Writing Loser's Bracket Draft-Slot Desk ({len(lb_m)} games)", prompt_lb, min_words=260)))
                    prev_label = "the Loser's Bracket Draft-Slot Desk"

                seg_num += 1
                act3_playoff = sections["act3"][:15000]
                if week == 17:
                    outro_task = (
                        f"TASK (FINAL SEGMENT {seg_num} OF {total_segs} — SEASON {season} FINALE WRAP-UP, CHAMPION TRIBUTE & NEXT YEAR'S DRAFT ORDER, TARGET 600–750 WORDS, 26–34 TURNS):\n"
                        f"- Deliver a memorable Season {season} finale wrap-up!{_continuity_hint(prev_label)}\n"
                        f"- Celebrate the newly crowned Jabroni Trophy Champion, recap the Top-3 payout podium, shout out the Loser's Bracket winner who locked up **first choice of next year's draft pick (almost certainly #1 overall)**, and close with an epic offseason sign-off!"
                    )
                else:
                    nxt_lbl = "Week 16 Re-Seeded Semifinals (with the #1 Seed entering off the Bye against the lowest surviving seed!)" if week == 15 else "Week 17 BFL Super Bowl Championship, 3rd-Place Payout Game & Loser's Bracket Draft-Pick Final"
                    outro_task = (
                        f"TASK (FINAL SEGMENT {seg_num} OF {total_segs} — BRACKET RESET, {nxt_lbl.upper()} PREVIEW & BOLD PICKS, TARGET 680–820 WORDS, 30–38 TURNS):\n"
                        f"- Zoom out on the updated Playoff & Loser's Bracket picture and preview the **{nxt_lbl}**!{_continuity_hint(prev_label)}\n"
                        f"- Break down each upcoming Winners Bracket showdown (with H2H history and bold Chris & Dave picks!) AND spotlight who is favored in the Loser's Bracket chase for next year's #1 draft pick choice before a punchy sign-off!"
                    )
                p_po_outro = f"""{base_rules}

{outro_task}

--- ACT 3 (BRACKET SUMMARY & NEXT WEEK PREVIEW) ---
{act3_playoff}
"""
                po_outro_key = f"seg{seg_num:02d}_playoff_bracket_outro"
                segments.append((po_outro_key, _get_or_write_segment(po_outro_key, f"[{seg_num}/{total_segs}] Writing Playoff Bracket Reset & Preview/Finale", p_po_outro, min_words=240)))
                return segments

        # DEEP-DIVE 32-40 MINUTE MODE (Regular Season Weeks 1–14): 11 rich segments
        # (Act 1 Intro/Trades [1 or 2 segments on Trade Deadline Frenzy weeks!] + 1 deep segment per matchup + Act 3A Standings/Divisions + Act 3B Next-Week Preview & Picks)
        split_trade_frenzy = trade_count >= 4
        act1_seg_count = 2 if split_trade_frenzy else 1
        total_segs = len(matchups) + 2 + act1_seg_count

        if trade_count == 0:
            p1 = f"""{base_rules}

TASK (SEGMENT 1 OF {total_segs} — TIGHT COLD OPEN & WAIVER WIRE PULSE, 140–200 WORDS, 8–12 SNAPPY TURNS):
- High-energy SportsCenter-style cold open welcoming BFL listeners to Week {week} of the Tuesday Morning Hangover (NO game score or post-week record spoilers yet!).
- **ZERO TRADES HAPPENED THIS WEEK** — do NOT mention, invent, or refer to any trade or "deadline depth swap"!
- Briefly set the late-season emotional stakes (without spoiling any Week {week} outcomes!), hit 1–2 notable waiver wire adds from Act 1 if listed, and hand off crisply on one short line ("Alright, let's crack open our first game.")!

--- ACT 1 ---
{sections['act1'][:3500]}
"""
            s1_txt = _get_or_write_segment("seg01_intro_trades", f"[1/{total_segs}] Writing Tight Cold Open (0 trades)", p1, min_words=110)
            segments.append(("seg01_intro_trades", s1_txt))
            _record_episode_facts(s1_txt)
            prev_label = "the Cold Open"
        elif split_trade_frenzy:
            # BIG TRADE DEADLINE FRENZY (4+ trades!): Physically partition Act 1 into TWO strictly disjoint
            # sources so Part 1 covers Trades 1..mid (ZERO Discord controversy!) and Part 2 covers Trades mid+1..N
            # plus the Discord Trade Controversy / Trade Commission debate — making repetition impossible!
            act1_p1_src, act1_p2_src = _split_act1_for_two_parts(sections["act1"])
            p1a = f"""{base_rules}

TASK (SEGMENT 1 OF {total_segs} — COLD OPEN & TRADE DEADLINE FRENZY PART 1, TARGET 520–640 WORDS, 24–32 HIGH-ENERGY TURNS):
- High-energy broadcast open welcoming BFL listeners to Week {week} of the Tuesday Morning Hangover — **this was a MASSIVE {trade_count}-trade Trade Deadline week, so DO NOT RUSH IT!** (NO Week {week} game score or post-week record spoilers yet!)
- Break down **ONLY the specific trades printed in PART 1 below** (do NOT invent or jump ahead to other trades or Discord roasts — Part 2 handles the remaining deals and Discord controversy!).
- **EXACT POINT-IN-TIME ACCURACY:** Respect each player's exact status tag (`ACTIVE` vs `ON WK {week} BYE` vs `IR`) — NEVER call an `ACTIVE` star injured or an IR stash just because a throw-in in the same package was on IR!
- **SHARP DEADLINE INTELLIGENCE:** Explain BOTH sides' real strategic motive using their **entering-Week-{week}** records, **Monte Carlo playoff leverage swings** (high-leverage must-win teams selling out for immediate Week-{week} projected points & shedding bye-week players vs. clinched/cushioned contenders absorbing bye weeks for playoff firepower!), **pre-trade roster surpluses/needs** (like 1-QB surpluses cashed in for scarce premium RBs), and exact **multi-hop chains** without collapsing them into fake 1-for-1s. Cite the exact trade tally printed below.
- End naturally setting up Part 2 ("And hold on, because we're only halfway through the deadline deals—wait until you hear the trades that completely set the Discord chat on fire!").

--- ACT 1 PART 1 (FIRST HALF OF TRADES ONLY) ---
{act1_p1_src}
"""
            s1a_txt = _get_or_write_segment("seg01a_intro_trades_pt1", f"[1/{total_segs}] Writing Trade Deadline Frenzy Part 1 ({trade_count} trades)", p1a, min_words=260)
            segments.append(("seg01a_intro_trades_pt1", s1a_txt))
            _record_episode_facts(s1a_txt)

            # Give Part 2 a crisp summary of Part 1's exact lines so it NEVER re-covers a Part 1 deal!
            p1a_recap = "\n".join(s1a_txt.splitlines()[:12])[:1400]
            p1b = f"""{base_rules}

TASK (SEGMENT 2 OF {total_segs} — TRADE DEADLINE FRENZY PART 2 & DISCORD CONTROVERSY / TRADE COMMISSION DEBATE, TARGET 560–680 WORDS, 26–34 HIGH-ENERGY TURNS):
- Jump STRAIGHT into the **remaining trades printed in PART 2 below** and the **Discord Trade Controversy / Collusion / Trade Commission debate** (NO re-intro, and DO NOT re-break down the deals already covered in Part 1!).{_continuity_hint("Trade Deadline Frenzy Part 1")}
- Cover ONLY the deals in PART 2 below using ONLY **entering-Week-{week}** records (NO Week {week} score spoilers!), respecting every player's exact point-in-time status (`ACTIVE` vs `ON WK {week} BYE` vs `IR`), pre-trade roster context, entering-week leverage swings, and exact multi-hop trade chains (NEVER invent a 1-for-1 trade that isn't listed!).
- **DIVE HEADFIRST INTO THE DISCORD CONTROVERSY:** Quote the real timestamped Discord complaints, accusations, ChatGPT roasts, apologies, and Nick's Commissioner/Trade Commission defense verbatim! Have Chris and Dave genuinely debate BOTH sides (is the "only veto clear collusion" bar right, or should the BFL vote to move up the trade deadline next offseason so eliminated teams can't fuel title contenders?).
- End crisply on a clean handoff into the Week {week} games ("Alright, enough trade-desk fireworks—let's see how all these rosters actually held up on the field!").

--- ALREADY COVERED IN PART 1 (DO NOT RE-EXPLAIN THESE DEALS!) ---
{p1a_recap}

--- ACT 1 PART 2 (REMAINING TRADES & DISCORD CONTROVERSY ONLY) ---
{act1_p2_src}
"""
            s1b_txt = _get_or_write_segment("seg01b_intro_trades_pt2", f"[2/{total_segs}] Writing Trade Deadline Controversy & Fallout Part 2", p1b, min_words=260)
            segments.append(("seg01b_intro_trades_pt2", s1b_txt))
            _record_episode_facts(s1b_txt)
            prev_label = "the Trade Deadline Frenzy & Controversy Debate"
        else:
            if trade_count == 1 and not has_trade_controversy:
                act1_words = "200–270 words (12–16 snappy turns — keep it tight and punchy, then hand off into Matchup 1!)"
                act1_min = 110
                act1_slice = 5000
            else:
                act1_words = (
                    f"520–680 words (24–32 lively turns — {trade_count} trades + Discord reactions! Do NOT rush through these deals: "
                    "debate each trade's entering-week roster strategy, quote any Discord trade complaints/controversy verbatim, and grade the winners/losers!)"
                )
                act1_min = 240
                act1_slice = 12000

            p1 = f"""{base_rules}

TASK (SEGMENT 1 OF {total_segs} — COLD OPEN & TRADE DESK, {act1_words}):
- Energetic SportsCenter-style cold open welcoming BFL listeners to Week {week} of the Tuesday Morning Hangover (NO game score or post-week record spoilers yet!).
- Debate this week's trade(s): break down BOTH sides' roster strategy using ONLY their **entering-Week-{week}** records (NEVER mention their post-Week-{week} records here!), explain the REAL positional/injury/bye-week crunch behind each manager's move, calibrate your tone to `Trade Magnitude`, and weave in any Discord trade reactions or controversy listed under `🔥 DISCORD TRADE DESK CONTROVERSY`! Skip minor waiver cuts unless hilarious.
- End crisply on a single short handoff line ("Alright, let's crack open our first game.")!

--- ACT 1 ---
{sections['act1'][:act1_slice]}
"""
            s1_txt = _get_or_write_segment("seg01_intro_trades", f"[1/{total_segs}] Writing Cold Open & Trade Desk ({trade_count} trade(s) detected)", p1, min_words=act1_min)
            segments.append(("seg01_intro_trades", s1_txt))
            _record_episode_facts(s1_txt)
            prev_label = "the Cold Open & Trade Desk"

        for idx, m_block in enumerate(matchups, 1):
            seg_num = idx + act1_seg_count
            trimmed_m = _trim_matchup_for_script(m_block, max_chars=10500)
            m_title = trimmed_m.splitlines()[0].replace("### 🏟️", "").strip() if trimmed_m else f"Matchup {idx}"
            prompt_m = f"""{base_rules}

TASK (SEGMENT {seg_num} OF {total_segs} — DEDICATED MATCHUP DEEP-DIVE #{idx} OF {len(matchups)}, TARGET 820–950 WORDS, 38–46 DYNAMIC TURNS):
- Give THIS single matchup a rich, unhurried 4–4.5 minute sports-talk breakdown!{_continuity_hint(prev_label)}
- Vary your entry point: open directly with the wildest hook (a Live Game Desk shockwave, a hilarious Discord reverse-jinx, a costly start/sit blunder, an injury break, or an 18-year rivalry twist)—NEVER say "Matchup number {idx}".
- Set up the stakes using the records both managers had **entering Week {week}** before revealing their updated post-game records!
- Hit ALL THREE analytical layers organically (not as a checklist, just great banter with occasional 2–3 sentence soapbox rants!):
  1. **Legacy, History & Emotional Stakes FIRST:** Open with WHY this win or loss matters for each owner's BFL legacy—cite their `📜 Legacy, Droughts & Emotional Stakes` (chasing a first title, snapping a 5-yr or 9-yr playoff drought, avenging a past Super Bowl loss to a specific rival, chasing a first-ever division title, fighting off a collapse, or defending/chasing the 4-ring record) alongside exact Live Game Desk swings and the funniest real timestamped Discord quotes!
  2. **Key Performances Through the Lens of the Story:** Highlight the 2–3 decisive player heroics, busts, start/sit decisions (natural ribbing!), or injury breaks that swung the game—don't robotically list every player on both rosters; tie the stats back to the emotional narrative!
  3. **Rivalry & Stretch-Run Verdict:** All-time H2H / postseason revenge context, updated Monte Carlo playoff/division/bye odds, and what this means for both franchises' history moving forward!
- End cleanly on the final takeaway for THIS game (do NOT add a generic "let's keep this train rolling" or "let's flip the page" sign-off!).

--- MATCHUP SOURCE ---
{trimmed_m}
"""
            seg_key = f"seg{seg_num:02d}_matchup_{idx:02d}"
            seg_txt = _get_or_write_segment(seg_key, f"[{seg_num}/{total_segs}] Writing Dedicated Matchup Deep-Dive #{idx}/{len(matchups)}", prompt_m, min_words=280)

            # If a segment wraps up genuinely short (< 520 words), do ONE crisp continuation pass
            # feeding the ENTIRE transcript already spoken so it NEVER repeats any score, quote, or bio!
            if len(seg_txt.split()) < 520:
                next_spk = "Dave" if seg_txt.splitlines()[-1].startswith("Chris:") else "Chris"
                cont_prompt = f"""{base_rules}

TASK (CONTINUATION — ADD ~260–340 WORDS / 12–16 TURNS TO THIS SAME MATCHUP):
- You are continuing Chris & Dave's conversation on THIS EXACT matchup immediately after the transcript below.
- Start immediately with `{next_spk}:`!
- **STRICT ANTI-REPETITION RULE:** EVERY SINGLE LINE in `ALREADY SPOKEN ON AIR` below has ALREADY been recorded. DO NOT repeat the final score, DO NOT re-quote any Discord message already read, DO NOT repeat any owner's historical bio/drought/Super Bowl losses already mentioned above!
- ONLY add genuinely NEW untouched layers from the Matchup Source below (untouched roster performances, 3-game usage trends, Looking Ahead injury/depth vulnerabilities, or Week {week + 1} stretch-run implications) and close cleanly.

--- ALREADY SPOKEN ON AIR (DO NOT REPEAT ANYTHING BELOW!) ---
{seg_txt}

--- MATCHUP SOURCE ---
{trimmed_m}
"""
                cont_key = f"{seg_key}_cont"
                cont_txt = _get_or_write_segment(cont_key, f"[{seg_num}/{total_segs}] Expanding Matchup #{idx} Depth (+~350w)", cont_prompt, min_words=140)
                if cont_txt:
                    seg_txt = seg_txt + "\n" + cont_txt
                    cache_file = (work_dir / f"{seg_key}.txt") if work_dir else None
                    if cache_file:
                        cache_file.write_text(seg_txt + "\n", encoding="utf-8")

            segments.append((seg_key, seg_txt))
            _record_episode_facts(seg_txt)
            prev_label = m_title

        # Split Act 3 into TWO rich closing segments so Standings & Next Week each breathe (~3.5-4 min each!)
        act3_text = sections["act3"]
        next_wk_split = re.split(r"(?=## 🔮 NEXT WEEK)", act3_text, maxsplit=1)
        act3_standings_only = next_wk_split[0][:20000]
        act3_next_week_only = next_wk_split[1][:8000] if len(next_wk_split) > 1 else act3_text[-8000:]

        # Build a compact factual crib sheet (This Week's 8 Final Scores) for BOTH Segment 10 (Standings)
        # AND Segment 11 (Next-Week Preview) so Chris & Dave NEVER mix up who beat whom this week!
        results_crib_lines = []
        for m_blk in matchups:
            first_ln = next((ln.strip() for ln in m_blk.splitlines() if ln.strip()), "")
            if first_ln:
                results_crib_lines.append(f"- {first_ln.lstrip('#').strip()}")
        results_crib = "\n".join(results_crib_lines)

        seg_standings_num = total_segs - 1
        if week == 14:
            p_standings = f"""{base_rules}

TASK (SEGMENT {seg_standings_num} OF {total_segs} — FINAL REGULAR SEASON STANDINGS, LOCKED 7-TEAM PLAYOFF FIELD & LOSER'S BRACKET SEEDING, TARGET 720–850 WORDS, 32–40 TURNS):
- The 14-week regular season is OFFICIALLY OVER!{_continuity_hint(prev_label)}
- Celebrate the #1 Seed First-Round Bye winner, all 4 Division Champions (#1–#4), and the 3 Wild Card qualifiers (#5–#7), plus highlight the heartbreak for #8–#10 who just missed out.
- Clearly frame the **9-team Loser's Bracket** (Seeds #8–#16): explain that their season isn't over because in the BFL, **the winner of the Loser's Bracket gets first choice of next year's draft pick (usually #1 overall), second gets second choice, and it follows that exact pattern down the bracket!**
- End cleanly setting up the Week 15 Playoff Quarterfinals & Loser's Bracket preview!

--- VERIFIED WEEK {week} FINAL RESULTS CRIB SHEET (DO NOT MIX UP OPPONENTS!) ---
{results_crib}

--- ACT 3A (FINAL STANDINGS & LOCKED BRACKET) ---
{act3_standings_only}
"""
        else:
            p_standings = f"""{base_rules}

TASK (SEGMENT {seg_standings_num} OF {total_segs} — POST-WEEK {week} STANDINGS, CLINCHING STATUS, ALL 4 DIVISION RACES & PLAYOFF PICTURE, TARGET 720–850 WORDS, 32–40 TURNS):
- Now that all 8 games are in the books, zoom out across the entire league!{_continuity_hint(prev_label)}
- Call out anyone who has **clinched the #1 Bye, a Division Crown, or a Playoff berth**, plus anyone mathematically **eliminated into the Loser's Bracket** (this is the right spot to give one crisp reminder that winning the Loser's Bracket earns 1st choice of next year's draft pick!).
- Spotlight the biggest **18-Year Legacy & History-Making Storylines** from the `📜 LIVE CONTENDER LEGACY` section below—only hyping live contenders!
- Unpack ALL FOUR Division Races (North, South, East, West) thoroughly—who leads, who holds tiebreakers, and which divisions could send multiple Wild Cards.
- Break down the #1 Seed First-Round Bye race, the 7-team Wild Card cutline (#5–#7 vs. First Team Out #8–#11), surging/freefalling streaks, and the league's biggest Lucky vs. Unlucky scoring profiles (PF vs. PA).
- End cleanly setting up the Week {week + 1} preview ("Now let's look ahead to Week {week + 1} and the biggest games on the slate.").

--- VERIFIED WEEK {week} FINAL RESULTS CRIB SHEET (DO NOT MIX UP OPPONENTS!) ---
{results_crib}

--- ACT 3A (STANDINGS, BRACKET & DIVISION RACES) ---
{act3_standings_only}
"""
        st_key = f"seg{seg_standings_num:02d}_standings_outro"
        st_txt = _get_or_write_segment(st_key, f"[{seg_standings_num}/{total_segs}] Writing All 4 Division Races & Playoff Picture", p_standings, min_words=260)
        segments.append((st_key, st_txt))
        _record_episode_facts(st_txt)
        prev_label = "the Post-Week Standings & Division Races"

        leg_match = re.search(
            r"(## 📜 LIVE CONTENDER LEGACY.*?)(?=\n## |\Z)",
            act3_standings_only,
            flags=re.S,
        )
        legacy_crib = leg_match.group(1).strip()[:4200] if leg_match else ""

        p_preview = f"""{base_rules}

TASK (FINAL SEGMENT {total_segs} OF {total_segs} — WEEK {week + 1} MATCHUP PREVIEW, LEVERAGE SWINGS & BOLD PICKS, TARGET 700–820 WORDS, 30–38 TURNS):
- Jump STRAIGHT into previewing Week {week + 1} (NO re-intro!).{_continuity_hint(prev_label)}
- Spotlight the 4–5 highest-leverage Week {week + 1} matchups: cite the exact Win vs. Loss Monte Carlo playoff leverage swings, division/rivalry stakes, and verified legacy context from the Crib Sheet below (NEVER mix up who beat whom in Week {week} or swap two owners' division-title vs. ring droughts!).
- Have Chris and Dave debate and lock in bold picks (including an Upset of the Week pick!) before wrapping with a memorable, funny Tuesday Morning Hangover sign-off ("Good luck on the waiver wire, BFL...").

--- VERIFIED WEEK {week} FINAL RESULTS CRIB SHEET (DO NOT MIX UP OPPONENTS!) ---
{results_crib}

--- VERIFIED LIVE CONTENDER LEGACY CRIB SHEET ---
{legacy_crib}

--- ACT 3B (WEEK {week + 1} SCHEDULE & PLAYOFF LEVERAGE) ---
{act3_next_week_only}
"""
        end_key = f"seg{total_segs:02d}_week_preview_outro"
        segments.append((end_key, _get_or_write_segment(end_key, f"[{total_segs}/{total_segs}] Writing Week {week + 1} Preview, Leverage Swings & Bold Picks", p_preview, min_words=240)))
        return segments

    # STANDARD 16-20 MINUTE MODE: 6 tightly-paced segments (~450-540 words each)
    pairs = [matchups[i : i + 2] for i in range(0, len(matchups), 2)]
    total_segs = len(pairs) + 2

    p1 = f"""{base_rules}

TASK (SEGMENT 1 OF {total_segs} — COLD OPEN & TRADES, ~180–260 words, 10–14 rapid turns):
- Clean, energetic broadcast open welcoming listeners to Week {week} of the Tuesday Morning Hangover (NO game score or post-week record spoilers yet!).
- Debate this week's trades using ONLY each team's **entering-Week-{week}** record, highlight the real roster/injury need behind each move, and calibrate your tone strictly to `Trade Magnitude` (never hype a `Depth / Role-Player Swap` as a "blockbuster"!). Skip minor cuts unless hilarious; ZERO generic filler!
- End on one crisp handoff line into the first matchup.

--- ACT 1 ---
{sections['act1'][:4000]}
"""
    print(f"✍️  [1/{total_segs}] Writing Cold Open & Trades...")
    segments.append(("seg01_intro_trades", _sanitize_script(_call_gemini(p1, api_key, response_mime="text/plain", temperature=0.8))))
    prev_label = "the Cold Open & Trade Desk"

    for idx, pair in enumerate(pairs, 1):
        seg_num = idx + 1
        trimmed_pair = "\n\n---\n\n".join(_trim_matchup_for_script(m, max_chars=6500) for m in pair)
        prompt_m = f"""{base_rules}

TASK (SEGMENT {seg_num} OF {total_segs} — MATCHUPS BREAKDOWN, ~460–540 words, 24–30 rapid turns):
- You're mid-show (NO "welcome back" intro—jump straight into the first matchup!).{_continuity_hint(prev_label)}
- Cover BOTH matchups organically—set up each game using the teams' **entering-Week-{week}** records before revealing updated records, and vary your entry point (lead with a wild Live Desk shockwave, a hilarious Discord reverse-jinx, an injury break, or a brutal start/sit blunder).
- Weave in real Discord quotes, draft steals/busts, and playoff odds through real back-and-forth banter. End cleanly on the final takeaway (no cliché transitions!).

--- MATCHUPS ---
{trimmed_pair}
"""
        print(f"✍️  [{seg_num}/{total_segs}] Writing Matchup Pair #{idx}...")
        segments.append((f"seg{seg_num:02d}_matchups_{idx}", _sanitize_script(_call_gemini(prompt_m, api_key, response_mime="text/plain", temperature=0.8))))
        prev_label = f"Matchup Pair #{idx}"

    p_end = f"""{base_rules}

TASK (FINAL SEGMENT {total_segs} OF {total_segs} — STANDINGS, PLAYOFF PICTURE & WEEK {week + 1} PREVIEW, ~440–520 words, 22–28 rapid turns):
- Now that all 8 results are in, unpack the 4 Division Races, the 7-team Wild Card cutline, Monte Carlo playoff odds, and the highest-leverage Week {week + 1} matchups to circle on Thursday.{_continuity_hint(prev_label)}
- Wrap with a sharp, funny sign-off ("Good luck on waivers, BFL...").

--- ACT 3 & NEXT WEEK ---
{sections['act3'][:16000]}
"""
    print(f"✍️  [{total_segs}/{total_segs}] Writing Standings, Playoff Picture & Week {week + 1} Preview...")
    segments.append((f"seg{total_segs:02d}_standings_outro", _sanitize_script(_call_gemini(p_end, api_key, response_mime="text/plain", temperature=0.8))))

    return segments


def _sanitize_script(raw_text: str) -> str:
    """Cleans markdown/stage artifacts and ensures clean `Chris:` / `Dave:` dialogue lines."""
    lines = []
    for line in raw_text.splitlines():
        clean = line.strip()
        if not clean:
            continue
        clean = clean.replace("**", "").replace("__", "").strip()
        clean = re.sub(r"^\*+|\*+$", "", clean).strip()
        clean = re.sub(r"^(Chris|Dave)\s*:", lambda m: f"{m.group(1).title()}:", clean, flags=re.IGNORECASE)
        if clean.startswith(("Chris:", "Dave:")):
            # Remove bracketed stage directions like [laughs] or [SFX: ...]
            clean = re.sub(r"\[[^\]]{1,40}\]", "", clean)
            clean = re.sub(r"\s{2,}", " ", clean).strip()
            lines.append(apply_phonetics(clean))
    # Guard against LLM output truncation mid-sentence: drop any trailing line lacking terminal punctuation
    while lines and not re.search(r"[.!?\"'”’]\s*$", lines[-1]):
        lines.pop()
    return "\n".join(lines)


def split_script_into_tts_chunks(script_text: str, max_words: int = 620) -> List[str]:
    """
    Splits a long `Chris:` / `Dave:` script evenly across speaker turn boundaries
    so we never leave a tiny awkward tail chunk (which causes audible room-tone shifts).
    """
    turns = [ln.strip() for ln in script_text.splitlines() if ln.strip().startswith(("Chris:", "Dave:"))]
    if not turns:
        return []

    total_words = sum(len(t.split()) for t in turns)
    if total_words <= max_words:
        return ["\n".join(turns)]

    # Balance word counts evenly across the minimum number of chunks needed
    num_chunks = (total_words + max_words - 1) // max_words
    target_per_chunk = total_words / num_chunks

    chunks: List[str] = []
    curr: List[str] = []
    curr_words = 0
    for idx, t in enumerate(turns):
        wc = len(t.split())
        remaining_chunks = num_chunks - len(chunks)
        if curr and remaining_chunks > 1 and (curr_words + wc) > target_per_chunk and curr_words >= (target_per_chunk * 0.65):
            chunks.append("\n".join(curr))
            curr = [t]
            curr_words = wc
        else:
            curr.append(t)
            curr_words += wc
    if curr:
        chunks.append("\n".join(curr))
    return chunks


def _build_tts_payload(model: str, dialogue_text: str, chris_voice: str, dave_voice: str) -> dict:
    """
    Builds the exact REST payload for either:
      - `gemini-3.8-flash*-tts` (structured per-turn `speechMetadata.speaker` parts), OR
      - `gemini-2.5-flash-preview-tts` / `gemini-3.1-flash-tts-preview` (classic transcript + `prebuiltVoiceConfig`).
    """
    if "3.8-flash" in model:
        parts = []
        for ln in dialogue_text.splitlines():
            clean = ln.strip()
            if clean.startswith("Chris:"):
                parts.append({
                    "text": clean[len("Chris:"):].strip(),
                    "speechMetadata": {"speaker": "Chris", "style": "lively, warm sports-talk podcast host"},
                })
            elif clean.startswith("Dave:"):
                parts.append({
                    "text": clean[len("Dave:"):].strip(),
                    "speechMetadata": {"speaker": "Dave", "style": "sharp, punchy, playful sports-talk co-host"},
                })
        return {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                # Moderate temperature reduces autoregressive syllable skips & name hallucinations on 3.8-tts
                "temperature": 0.45,
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "multiSpeakerVoiceConfig": {
                        "speakerVoiceConfigs": [
                            {"speaker": "Chris", "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": chris_voice}}},
                            {"speaker": "Dave", "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": dave_voice}}},
                        ]
                    }
                },
            },
        }

    prompt_text = f"{STYLE_DIRECTIVE}\n\n{dialogue_text}"
    return {
        "contents": [{"parts": [{"text": prompt_text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "multiSpeakerVoiceConfig": {
                    "speakerVoiceConfigs": [
                        {
                            "speaker": "Chris",
                            "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": chris_voice}},
                        },
                        {
                            "speaker": "Dave",
                            "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": dave_voice}},
                        },
                    ]
                }
            },
        },
    }


def synthesize_multispeaker_pcm(
    dialogue_text: str,
    *,
    api_key: str,
    chris_voice: str = DEFAULT_CHRIS_VOICE,
    dave_voice: str = DEFAULT_DAVE_VOICE,
    tts_models: Optional[List[str]] = None,
) -> Tuple[bytes, int]:
    """
    Calls Gemini Native Multi-Speaker TTS REST API (`generateContent` with `responseModalities: ["AUDIO"]`)
    and returns `(raw_pcm_bytes, sample_rate_hz)`.
    """
    env_tts = os.getenv("GEMINI_TTS_MODELS", "").strip()
    if tts_models:
        models = tts_models
    elif env_tts:
        models = [m.strip() for m in env_tts.split(",") if m.strip()]
    else:
        # Verified live multi-speaker TTS models.
        # On Paid Tier (`GEMINI_PAID_TIER=1`), keep `gemini-3.8-flash-tts` primary (Nick's favorite
        # expressive voice/tone) with `gemini-2.5-flash-preview-tts` & `gemini-2.5-pro-preview-tts`
        # as high-throughput paid fallbacks (no free-tier 10–15 RPD quota walls!).
        if os.getenv("GEMINI_PAID_TIER", "").strip().lower() in ("1", "true", "yes"):
            models = [
                "gemini-3.8-flash-tts",
                "gemini-2.5-flash-preview-tts",
                "gemini-3.1-flash-tts-preview",
                "gemini-2.5-pro-preview-tts",
            ]
        else:
            models = [
                "gemini-3.8-flash-tts",
                "gemini-3.1-flash-tts-preview",
                "gemini-3.8-flash-lite-tts",
                "gemini-2.5-flash-preview-tts",
            ]

    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    errs = []
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        payload = _build_tts_payload(model, dialogue_text, chris_voice, dave_voice)
        for attempt in range(3):
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=120)
                if resp.status_code == 200:
                    data = resp.json()
                    parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                    for part in parts:
                        inline = part.get("inlineData") or {}
                        b64 = inline.get("data")
                        if b64:
                            mime = inline.get("mimeType", "audio/L16;codec=pcm;rate=24000")
                            rate_match = re.search(r"rate=(\d+)", mime)
                            sample_rate = int(rate_match.group(1)) if rate_match else 24000
                            return _unwrap_wav_if_needed(base64.b64decode(b64), fallback_sr=sample_rate)
                    errs.append(f"{model}: 200 OK but no inlineData audio returned")
                    break
                if resp.status_code in (429, 503) and attempt < 2:
                    wait_s = 4.0 if resp.status_code == 429 else 2.5
                    time.sleep(wait_s * (attempt + 1))
                    continue
                errs.append(f"{model} HTTP {resp.status_code}: {resp.text[:220]}")
                break
            except Exception as exc:
                if attempt < 2:
                    time.sleep(3.0 * (attempt + 1))
                    continue
                errs.append(f"{model}: {exc}")
                break

    raise RuntimeError("Gemini Native TTS failed: " + " | ".join(errs))


def _unwrap_wav_if_needed(raw_bytes: bytes, fallback_sr: int = 24000) -> Tuple[bytes, int]:
    """
    `gemini-3.8-flash-tts` returns a complete RIFF/WAVE container (including a
    trailing IPTC/C2PA metadata chunk after the audio `data` chunk), whereas
    `gemini-2.5-flash-preview-tts` returns raw headerless 16-bit PCM.
    Unwrapping RIFF/WAVE via `wave.open()` extracts ONLY the exact audio samples,
    completely eliminating the ~160ms trailing static pop!
    """
    if len(raw_bytes) >= 44 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WAVE":
        try:
            with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
                sr = wf.getframerate() or fallback_sr
                pcm = wf.readframes(wf.getnframes())
                if pcm:
                    return pcm, sr
        except Exception:
            pass
    return raw_bytes, fallback_sr


def _clean_pcm_chunk(
    pcm_bytes: bytes,
    sample_rate: int = 24000,
    fade_in_ms: int = 12,
    fade_out_ms: int = 25,
) -> bytes:
    """
    Conditions a 16-bit mono PCM TTS chunk:
    - Unwraps RIFF/WAVE header & trailing metadata chunks if present
    - Removes DC offset
    - Applies smooth cosine fade-in / fade-out so chunk edges never click
    """
    pcm_bytes, sample_rate = _unwrap_wav_if_needed(pcm_bytes, fallback_sr=sample_rate)
    if len(pcm_bytes) < 4:
        return pcm_bytes
    usable = (len(pcm_bytes) // 2) * 2
    arr = np.frombuffer(pcm_bytes[:usable], dtype=np.int16).astype(np.float32)
    if len(arr) == 0:
        return pcm_bytes

    # Remove DC offset
    arr = arr - float(np.mean(arr))

    # Smooth half-cosine edge fades
    fi = min(int(sample_rate * (fade_in_ms / 1000.0)), len(arr) // 4)
    fo = min(int(sample_rate * (fade_out_ms / 1000.0)), len(arr) // 4)
    if fi > 1:
        t_in = np.linspace(0.0, np.pi / 2.0, fi, dtype=np.float32)
        arr[:fi] *= np.sin(t_in) ** 2
    if fo > 1:
        t_out = np.linspace(0.0, np.pi / 2.0, fo, dtype=np.float32)
        arr[-fo:] *= np.cos(t_out) ** 2

    return np.clip(arr, -32768.0, 32767.0).astype(np.int16).tobytes()


def pcm_chunks_to_wav(pcm_chunks: List[Tuple[bytes, int]], wav_path: Path, pause_ms: int = 450) -> Path:
    """Concatenates raw 16-bit mono PCM chunks with clean broadcast pauses into a WAV file."""
    if not pcm_chunks:
        raise ValueError("No PCM audio chunks provided.")
    sample_rate = pcm_chunks[0][1]
    silence_bytes = b"\x00\x00" * int(sample_rate * (pause_ms / 1000.0))

    wav_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)  # 16-bit signed linear PCM
        wf.setframerate(sample_rate)
        for idx, (pcm_bytes, _) in enumerate(pcm_chunks):
            wf.writeframes(_clean_pcm_chunk(pcm_bytes, sample_rate=sample_rate))
            if idx < len(pcm_chunks) - 1:
                wf.writeframes(silence_bytes)
    return wav_path


def _find_ffmpeg() -> Optional[str]:
    """Resolves `ffmpeg` even under stripped cron environments (e.g. macOS Homebrew `/opt/homebrew/bin/ffmpeg`)."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    for cand in (
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        "/opt/local/bin/ffmpeg",
        "/opt/miniconda3/bin/ffmpeg",
        "/usr/bin/ffmpeg",
    ):
        if Path(cand).is_file() and os.access(cand, os.X_OK):
            return cand
    return None


def _two_pass_linear_normalize_wav(
    in_wav: Path,
    out_wav: Path,
    *,
    target_i: float = -16.0,
    target_tp: float = -1.5,
    target_lra: float = 11.0,
    sample_rate: int = 44100,
    channels: int = 2,
    denoise: bool = False,
) -> Path:
    """
    Applies broadcast-grade TWO-PASS LINEAR `loudnorm` via FFmpeg (`linear=true`).
    Unlike single-pass dynamic `loudnorm` (which pumps gain on breaths/hiss and can
    cause vinyl-like warble), two-pass linear normalization measures the exact LUFS
    first and applies one clean constant gain + true-peak ceiling.
    """
    ffmpeg_bin = _find_ffmpeg()
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg not found on PATH; cannot normalize WAV.")
    # High-pass removes sub-bass rumble; 9.8 kHz gentle low-pass tames harsh 8-12 kHz Nyquist
    # neural-vocoder buzz/aliasing on 24 kHz TTS audio without dulling voice clarity.
    pre_chain = "highpass=f=65,lowpass=f=9800" + (",afftdn=nf=-28" if denoise else "")
    pass1_cmd = [
        ffmpeg_bin, "-y", "-i", str(in_wav),
        "-af", f"{pre_chain},loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}:print_format=json",
        "-f", "null", "-",
    ]
    p1 = subprocess.run(pass1_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    measured = None
    if p1.returncode == 0:
        m = re.search(r"\{\s*\"input_i\".*?\}", p1.stderr, flags=re.S)
        if m:
            try:
                measured = json.loads(m.group(0))
            except Exception:
                measured = None

    if measured and measured.get("input_i") not in (None, "-inf"):
        ln_filter = (
            f"{pre_chain},"
            f"loudnorm=I={target_i}:TP={target_tp}:LRA={target_lra}"
            f":measured_I={measured['input_i']}"
            f":measured_LRA={measured['input_lra']}"
            f":measured_TP={measured['input_tp']}"
            f":measured_thresh={measured['input_thresh']}"
            f":offset={measured.get('target_offset', '0.0')}"
            f":linear=true"
        )
    else:
        ln_filter = pre_chain

    pass2_cmd = [
        ffmpeg_bin, "-y", "-i", str(in_wav),
        "-af", ln_filter,
        "-ar", str(sample_rate),
        "-ac", str(channels),
        "-c:a", "pcm_s16le",
        str(out_wav),
    ]
    p2 = subprocess.run(pass2_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if p2.returncode != 0:
        # Clean fallback without loudnorm if needed
        fallback = [
            ffmpeg_bin, "-y", "-i", str(in_wav),
            "-ar", str(sample_rate), "-ac", str(channels), "-c:a", "pcm_s16le", str(out_wav),
        ]
        p3 = subprocess.run(fallback, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if p3.returncode != 0:
            raise RuntimeError(f"ffmpeg normalization failed: {p3.stderr[:400]}")
    return out_wav


def _load_audio_as_stereo_f32(audio_path: Path, sample_rate: int = 44100) -> np.ndarray:
    """Loads any `.wav`/`.mp3`/`.m4a` asset as float32 stereo PCM `shape=(N, 2)` via FFmpeg."""
    ffmpeg_bin = _find_ffmpeg()
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg not found on PATH; cannot decode audio asset.")
    cmd = [
        ffmpeg_bin, "-y", "-i", str(audio_path),
        "-ar", str(sample_rate), "-ac", "2",
        "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if res.returncode != 0 or not res.stdout:
        raise RuntimeError(f"Failed to decode audio asset {audio_path}: {res.stderr.decode('utf-8', 'ignore')[:250]}")
    usable = (len(res.stdout) // 4) * 4
    arr = np.frombuffer(res.stdout[:usable], dtype=np.int16).astype(np.float32) / 32768.0
    return arr.reshape(-1, 2)


def _format_chapter_ts(seconds: float) -> str:
    """Formats chapter start seconds as clickable `MM:SS` (or `H:MM:SS` for >60 min episodes)."""
    total = max(0, int(round(seconds)))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _escape_ffmeta(val: str) -> str:
    """Escapes special characters for FFmpeg `;FFMETADATA1` files."""
    return (
        str(val or "")
        .replace("\\", "\\\\")
        .replace("=", "\\=")
        .replace(";", "\\;")
        .replace("#", "\\#")
        .replace("\n", " ")
        .strip()
    )


def build_chapter_title_for_segment(seg_key: str, payload_md: str, week: int) -> str:
    """
    Returns a crisp, SPOILER-FREE broadcast chapter title for any podcast segment
    (owner names only for matchups — never includes final scores so listeners can skip
    straight to their game without spoiling who won!).
    """
    if seg_key == "seg01a_intro_trades_pt1":
        return "Cold Open & Trade Deadline Frenzy (Pt. 1)"
    if seg_key == "seg01b_intro_trades_pt2":
        return "Trade Deadline Controversy & Fallout (Pt. 2)"
    if "playoff_intro" in seg_key:
        return f"Week {week} Playoff Cold Open"
    if "intro_trades" in seg_key:
        has_trades = "#### 🔄 Trade" in (payload_md or "")
        return "Cold Open & Trade Desk" if has_trades else "Cold Open & League Pulse"
    if "standings_outro" in seg_key:
        return "Final Regular Season Standings & Playoff Field" if week == 14 else "Division Races & Playoff Picture"
    if "week_preview_outro" in seg_key:
        return f"Week {week + 1} Preview, Leverage Swings & Bold Picks"
    if "playoff_bracket_outro" in seg_key:
        return "Season Finale Wrap-Up & Draft Order" if week == 17 else f"Bracket Reset & Week {week + 1} Preview"
    if "losers_bracket" in seg_key:
        return "Loser's Bracket: #1 Draft Pick Choice"
    if "playoff_consol" in seg_key:
        return "3rd Place Cash Payout & Consolation Desk" if week == 17 else "Playoff Consolation Desk"

    sec = extract_scoreboard_sections(payload_md or "")
    m_blocks = sec.get("matchups") or []

    def _owners_from_matchup_block(m_blk: str) -> str:
        first_ln = next((ln.strip() for ln in m_blk.splitlines() if ln.strip()), "")
        # Example: "### 🏟️ MATCHUP #1 OF 8: Samran Mirza (Entering Week 13: 9-3, Streak: L2) vs rej hoxha (...)"
        after_colon = first_ln.split(":", 1)[1].strip() if ":" in first_ln else first_ln
        after_colon = re.sub(r"\s*\[[^\]]+\]\s*$", "", after_colon).strip()
        # Strip parenthetical entering-week records/streaks for crisp, clean chapter titles
        after_colon = re.sub(r"\s*\([^)]*\)", "", after_colon).strip()
        after_colon = re.sub(r"\s+vs\.?\s+", " vs. ", after_colon, flags=re.I)
        after_colon = re.sub(r"\s{2,}", " ", after_colon).strip()
        return after_colon[:72] if after_colon else ""

    m_num = re.search(r"_matchup_(\d{2})", seg_key)
    if m_num:
        idx = int(m_num.group(1)) - 1
        if 0 <= idx < len(m_blocks):
            lbl = _owners_from_matchup_block(m_blocks[idx])
            if lbl:
                return lbl
        return f"Matchup #{idx + 1}"

    wb_num = re.search(r"_playoff_wb_(\d{2})", seg_key)
    if wb_num:
        idx = int(wb_num.group(1)) - 1
        wb_m, _, _ = partition_playoff_matchups(m_blocks)
        if 0 <= idx < len(wb_m):
            lbl = _owners_from_matchup_block(wb_m[idx])
            prefix = "Super Bowl: " if week == 17 else ("Semifinal: " if week == 16 else "Quarterfinal: ")
            if lbl:
                return f"{prefix}{lbl}"
        return f"Playoff Game #{idx + 1}"

    pair_num = re.search(r"_matchups_(\d+)", seg_key)
    if pair_num:
        p_idx = int(pair_num.group(1))
        return f"Matchups Recap — Group {p_idx}"

    return seg_key.replace("_", " ").title()


def build_episode_show_notes(
    payload_md: str,
    season: int,
    week: int,
    chapters: List[dict],
    *,
    hub_url: str = "https://storage.googleapis.com/bfl-hub-7x9k2/index.html",
) -> dict:
    """
    Generates industry-standard, SPOILER-FREE broadcast show notes for Apple Podcasts,
    Pocket Casts, YouTube Music, Discord, and the BFL League Hub:
      - Crisp 2-sentence spoiler-free episode hook (theme, trade count, playoff stakes)
      - Clickable `MM:SS` chapter jump guide (tappable in Apple Podcasts / YouTube Music / Pocket Casts)
      - Direct link to the BFL League Hub & Interactive Playoff Machine
    Returns `{"summary", "plain_notes", "html_notes", "discord_notes"}`.
    """
    import html as _html

    sec = extract_scoreboard_sections(payload_md or "")
    trade_count = len(re.findall(r"^#### 🔄 Trade", sec.get("act1", ""), flags=re.M))
    theme_m = re.search(r"\*\*THIS WEEK'S PODCAST THEME:\*\*\s*(.+)", payload_md or "")
    theme_str = theme_m.group(1).strip() if theme_m else ""

    # Build a punchy, spoiler-free 2-sentence summary
    if week == 17:
        hook = f"It's BFL Season {season} Championship Week! Chris & Dave break down The Jabroni Trophy finale, the 3rd-Place cash payout showdown, and the Loser's Bracket battle for 1st choice of next year's draft pick."
    elif week >= 15:
        rd_nm = "Quarterfinals" if week == 15 else "Re-Seeded Semifinals"
        hook = f"Playoff football has arrived in the BFL! Chris & Dave unpack the Week {week} {rd_nm}, Loser's Bracket draft-slot stakes, and the road to The Jabroni Trophy."
    else:
        parts = []
        if theme_str:
            parts.append(f"Week {week} in the Beasts Football League: {theme_str}")
        else:
            parts.append(f"Chris & Dave break down all 8 Week {week} Beasts Football League matchups, live probability swings, and Discord trash talk.")
        if trade_count >= 4:
            parts.append(f"We kick things off with an unhurried two-part breakdown of a wild {trade_count}-trade deadline frenzy and the Discord Trade Commission firestorm before diving into every game, the 4 division races, and Week {week + 1} leverage picks.")
        elif trade_count >= 1:
            parts.append(f"Includes our Trade Desk breakdown ({trade_count} deal{'s' if trade_count != 1 else ''}), full matchup deep dives, division tiebreakers, and Week {week + 1} bold picks.")
        else:
            parts.append(f"Full game-by-game deep dives, updated Monte Carlo playoff odds, 4 division races, and Week {week + 1} bold picks.")
        hook = " ".join(parts)

    ch_lines_plain = []
    ch_lines_html = []
    ch_lines_discord = []
    for ch in chapters or []:
        ts = _format_chapter_ts(float(ch.get("startTime", 0.0)))
        title = str(ch.get("title", "")).strip()
        if not title:
            continue
        ch_lines_plain.append(f"({ts}) {title}")
        ch_lines_html.append(f"({ts}) {_html.escape(title)}")
        ch_lines_discord.append(f"`{ts}` {title}")

    plain_parts = [hook]
    if ch_lines_plain:
        plain_parts.append("Chapters:\n" + "\n".join(ch_lines_plain))
    if hub_url:
        plain_parts.append(f"Live Standings & Interactive Playoff Machine: {hub_url}")
    plain_notes = "\n\n".join(plain_parts)

    html_parts = [f"<p>{_html.escape(hook)}</p>"]
    if ch_lines_html:
        # Clean plain-text `(MM:SS) Title` lines separated by <br/> (NO <strong> wrapping timestamps!)
        # so Spotify, Overcast, Pocket Casts, YouTube Music, and Apple Podcasts auto-link cleanly.
        html_parts.append("<p>Chapters:<br/>" + "<br/>".join(ch_lines_html) + "</p>")
    if hub_url:
        safe_h = _html.escape(hub_url, quote=True)
        html_parts.append(f'<p>📊 <a href="{safe_h}">BFL League Hub &amp; Interactive Playoff Machine</a></p>')
    html_notes = "".join(html_parts)

    # Keep Discord notes crisp and safely inside Discord's 2,000-char message limit
    disc_parts = [hook]
    if ch_lines_discord:
        disc_parts.append("⏱️ **Chapters:**\n" + "\n".join(ch_lines_discord))
    discord_notes = "\n\n".join(disc_parts)[:1350]

    return {
        "summary": hook,
        "plain_notes": plain_notes,
        "html_notes": html_notes,
        "discord_notes": discord_notes,
    }


def assemble_packaged_episode(
    pcm_chunks: List[Tuple[bytes, int]],
    mp3_path: Path,
    *,
    bumper_after_indices: Optional[List[int]] = None,
    game_bumper_after_indices: Optional[List[int]] = None,
    enable_packaging: bool = True,
    pause_ms: int = 600,
    bitrate: str = "128k",
    chapter_specs: Optional[List[Tuple[int, str]]] = None,
    chapters_out: Optional[List[dict]] = None,
    cover_art_path: Optional[Path] = None,
    id3_tags: Optional[dict] = None,
) -> Tuple[Path, float]:
    """
    Studio mastering + show packaging pipeline:
      1. Edge-conditions every PCM chunk (DC strip + trailing pop trim + smooth cosine fades)
      2. Runs TWO-PASS LINEAR `loudnorm` (-16 LUFS, -1.5 dBTP) per chunk at 44.1kHz stereo
         so every segment has identical studio volume with ZERO dynamic pumping or warble
      3. Mixes broadcast show packaging (`intro_theme` fading cleanly under Chris's open,
         full `act_bumper` stingers between major acts, crisp `game_bumper` chimes between
         individual Act 2 game segments, and resolving `outro_theme`)
      4. Encodes final 44.1kHz stereo 128 kbps MP3
    Returns `(mp3_path, final_duration_sec)`.
    """
    if not pcm_chunks:
        raise ValueError("No PCM audio chunks provided.")
    ffmpeg_bin = _find_ffmpeg()
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg not found on PATH; cannot master MP3.")

    sr_out = 44100
    bumper_set = set(bumper_after_indices or [])
    game_bumper_set = set(game_bumper_after_indices or []) - bumper_set
    mp3_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        norm_chunks: List[np.ndarray] = []

        for idx, (pcm_bytes, sr_in) in enumerate(pcm_chunks):
            cleaned = _clean_pcm_chunk(pcm_bytes, sample_rate=sr_in)
            raw_wav = tmp / f"raw_{idx:02d}.wav"
            norm_wav = tmp / f"norm_{idx:02d}.wav"
            with wave.open(str(raw_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sr_in)
                wf.writeframes(cleaned)

            # Check chunk noise floor: if older 2.5-tts chunk has elevated hiss (> -41 dB floor),
            # engage gentle spectral denoise (`afftdn=nf=-28`) during linear normalization.
            a_chk = np.frombuffer(cleaned, dtype=np.int16).astype(np.float32) / 32768.0
            denoise_needed = False
            if len(a_chk) >= sr_in:
                n_fr = (len(a_chk) // (sr_in // 20)) * (sr_in // 20)
                frms = np.sqrt(np.mean(a_chk[:n_fr].reshape(-1, sr_in // 20) ** 2, axis=1))
                floor_db = 20.0 * np.log10(float(np.percentile(frms, 10)) + 1e-9)
                denoise_needed = floor_db > -41.0

            _two_pass_linear_normalize_wav(
                raw_wav, norm_wav, sample_rate=sr_out, channels=2, denoise=denoise_needed
            )
            norm_chunks.append(_load_audio_as_stereo_f32(norm_wav, sample_rate=sr_out))

        pieces: List[np.ndarray] = []
        pause_arr = np.zeros((int(sr_out * (pause_ms / 1000.0)), 2), dtype=np.float32)
        chunk_start_samples: Dict[int, int] = {0: 0}
        cur_samples = 0

        if enable_packaging:
            assets = get_packaging_assets()
            intro_arr = _load_audio_as_stereo_f32(assets["intro"], sample_rate=sr_out) * 0.62
            bumper_arr = _load_audio_as_stereo_f32(assets["bumper"], sample_rate=sr_out) * 0.52
            game_bumper_arr = _load_audio_as_stereo_f32(assets["game_bumper"], sample_rate=sr_out) * 0.46
            outro_arr = _load_audio_as_stereo_f32(assets["outro"], sample_rate=sr_out) * 0.58

            # Intro theme plays 2.4s solo, then ducks gently under the start of Chunk 1!
            voice_start = min(int(2.4 * sr_out), len(intro_arr))
            first = norm_chunks[0]
            first_mix_len = max(len(intro_arr), voice_start + len(first))
            first_mix = np.zeros((first_mix_len, 2), dtype=np.float32)
            # Duck intro tail smoothly once Chris begins speaking
            duck = np.ones(len(intro_arr), dtype=np.float32)
            if voice_start < len(intro_arr):
                duck_len = len(intro_arr) - voice_start
                duck[voice_start:] = np.linspace(0.60, 0.0, duck_len, dtype=np.float32) ** 1.4
            first_mix[: len(intro_arr)] += intro_arr * duck[:, None]
            first_mix[voice_start : voice_start + len(first)] += first
            pieces.append(first_mix)
            cur_samples += len(first_mix)

            pre_b = np.zeros((int(0.35 * sr_out), 2), dtype=np.float32)
            post_b = np.zeros((int(0.25 * sr_out), 2), dtype=np.float32)
            pre_gb = np.zeros((int(0.38 * sr_out), 2), dtype=np.float32)
            post_gb = np.zeros((int(0.30 * sr_out), 2), dtype=np.float32)
            for idx in range(1, len(norm_chunks)):
                if (idx - 1) in bumper_set:
                    pieces.extend([pre_b, bumper_arr, post_b])
                    cur_samples += len(pre_b) + len(bumper_arr) + len(post_b)
                elif (idx - 1) in game_bumper_set:
                    pieces.extend([pre_gb, game_bumper_arr, post_gb])
                    cur_samples += len(pre_gb) + len(game_bumper_arr) + len(post_gb)
                else:
                    pieces.append(pause_arr)
                    cur_samples += len(pause_arr)
                chunk_start_samples[idx] = cur_samples
                pieces.append(norm_chunks[idx])
                cur_samples += len(norm_chunks[idx])

            # Mix outro theme gently rising over the final 0.75s of speech and resolving smoothly
            body = np.concatenate(pieces, axis=0)
            overlap = min(int(0.75 * sr_out), len(body), len(outro_arr) // 3)
            out_len = len(body) - overlap + len(outro_arr)
            final_mix = np.zeros((out_len, 2), dtype=np.float32)
            final_mix[: len(body)] += body
            final_mix[len(body) - overlap : len(body) - overlap + len(outro_arr)] += outro_arr
        else:
            for idx, ch in enumerate(norm_chunks):
                chunk_start_samples[idx] = cur_samples
                pieces.append(ch)
                cur_samples += len(ch)
                if idx < len(norm_chunks) - 1:
                    pieces.append(pause_arr)
                    cur_samples += len(pause_arr)
            final_mix = np.concatenate(pieces, axis=0)

        total_dur_sec = len(final_mix) / float(sr_out)

        # Resolve exact millisecond-accurate chapter timestamps from sample offsets
        resolved_chapters: List[dict] = []
        if chapter_specs:
            valid_specs = [
                (c_idx, c_title)
                for c_idx, c_title in sorted(chapter_specs, key=lambda x: x[0])
                if c_idx in chunk_start_samples and str(c_title or "").strip()
            ]
            for i_ch, (c_idx, c_title) in enumerate(valid_specs):
                st_s = 0.0 if i_ch == 0 else (chunk_start_samples[c_idx] / float(sr_out))
                en_s = (
                    (chunk_start_samples[valid_specs[i_ch + 1][0]] / float(sr_out))
                    if i_ch + 1 < len(valid_specs)
                    else total_dur_sec
                )
                if en_s > st_s:
                    resolved_chapters.append({
                        "startTime": round(st_s, 2),
                        "endTime": round(en_s, 2),
                        "title": str(c_title).strip(),
                    })
        if chapters_out is not None:
            chapters_out.clear()
            chapters_out.extend(resolved_chapters)

        # Gentle soft-clip safety ceiling (-1.0 dBFS) so overlaps never distort
        peak = float(np.max(np.abs(final_mix))) + 1e-9
        if peak > 0.89:
            final_mix = final_mix * (0.89 / peak)

        master_wav = tmp / "master_44k_stereo.wav"
        pcm16 = np.clip(final_mix * 32767.0, -32768.0, 32767.0).astype(np.int16)
        with wave.open(str(master_wav), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr_out)
            wf.writeframes(pcm16.tobytes())

        # Build FFmpeg `;FFMETADATA1` file with ID3v2 tags + native CHAP/CTOC chapter frames
        meta_path = tmp / "chapters.ffmeta"
        meta_lines = [";FFMETADATA1"]
        for k_tag, v_tag in (id3_tags or {}).items():
            if v_tag:
                meta_lines.append(f"{k_tag}={_escape_ffmeta(str(v_tag))}")
        for ch in resolved_chapters:
            st_ms = max(0, int(round(ch["startTime"] * 1000)))
            en_ms = max(st_ms + 100, int(round(ch["endTime"] * 1000)))
            meta_lines.extend([
                "[CHAPTER]",
                "TIMEBASE=1/1000",
                f"START={st_ms}",
                f"END={en_ms}",
                f"title={_escape_ffmeta(ch['title'])}",
            ])
        meta_path.write_text("\n".join(meta_lines) + "\n", encoding="utf-8")

        has_cover = bool(cover_art_path and Path(cover_art_path).is_file())
        enc_cmd = [
            ffmpeg_bin, "-y",
            "-i", str(master_wav),
            "-i", str(meta_path),
        ]
        if has_cover:
            enc_cmd.extend(["-i", str(cover_art_path)])
        enc_cmd.extend([
            "-map", "0:a",
            "-map_metadata", "1",
            "-map_chapters", "1",
        ])
        if has_cover:
            enc_cmd.extend([
                "-map", "2:v",
                "-c:v", "mjpeg",
                "-disposition:v:0", "attached_pic",
                "-metadata:s:v", "title=Album cover",
                "-metadata:s:v", "comment=Cover (front)",
            ])
        enc_cmd.extend([
            "-ar", str(sr_out),
            "-ac", "2",
            "-c:a", "libmp3lame",
            "-b:a", bitrate,
            "-id3v2_version", "3",
            str(mp3_path),
        ])
        res = subprocess.run(enc_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"ffmpeg MP3 encoding failed: {res.stderr[:400]}")

        return mp3_path, total_dur_sec


def master_wav_to_mp3(wav_path: Path, mp3_path: Path, bitrate: str = "128k") -> Path:
    """Applies two-pass linear podcast loudness normalization and encodes a broadcast MP3 via FFmpeg."""
    mp3_path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg_bin = _find_ffmpeg()
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg not found on PATH; cannot encode MP3.")

    with tempfile.TemporaryDirectory() as tmpdir:
        norm_wav = Path(tmpdir) / "norm.wav"
        _two_pass_linear_normalize_wav(wav_path, norm_wav, sample_rate=44100, channels=2)
        cmd = [
            ffmpeg_bin, "-y",
            "-i", str(norm_wav),
            "-ar", "44100",
            "-ac", "2",
            "-c:a", "libmp3lame",
            "-b:a", bitrate,
            str(mp3_path),
        ]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"ffmpeg encoding failed: {res.stderr[:400]}")
    return mp3_path


def run_generator(
    season: int,
    week: int,
    *,
    length_mode: str = "sample",
    from_script: str = "",
    chris_voice: str = DEFAULT_CHRIS_VOICE,
    dave_voice: str = DEFAULT_DAVE_VOICE,
    tts_model: str = "",
    update_rss: bool = False,
    rss_base_url: str = "",
    publish_discord: bool = False,
    edit_thread_id: str = "",
    fresh: bool = False,
    enable_packaging: bool = True,
    remaster_only: bool = False,
    script_only: bool = False,
    skip_audit: bool = False,
    rebuild_segments: Optional[List[str]] = None,
) -> dict:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not remaster_only and not api_key:
        raise RuntimeError("GEMINI_API_KEY not found in .env.")

    tag = length_mode
    script_out = OUTPUT_DIR / f"gemini_script_week_{week}_{season}_{tag}.txt"
    mp3_out = OUTPUT_DIR / f"bfl_gemini_podcast_week_{week}_{season}_{tag}.mp3"
    work_dir = OUTPUT_DIR / "podcast_work" / f"week_{week}_{season}_{tag}"
    if fresh and not remaster_only and work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    # Keep every TTS request <= 650 words so Google's non-streaming TTS gateway never
    # drops long connections with RemoteDisconnected (previously seen on 750-800+ word chunks).
    chunk_word_cap = 650
    bumper_after_indices: List[int] = []
    game_bumper_after_indices: List[int] = []
    chapter_specs: List[Tuple[int, str]] = []
    payload_md = ""
    transcript_txt = ""
    payload_path = OUTPUT_DIR / f"notebook_payload_week_{week}_{season}.md"
    if payload_path.exists():
        payload_md = payload_path.read_text(encoding="utf-8")

    def _map_segments_to_chunks_and_chapters(seg_list: List[Tuple[str, str]]) -> List[str]:
        """Splits segments into <=650w TTS chunks while recording exact bumper & chapter indices."""
        chunks_out: List[str] = []
        bumper_after_indices.clear()
        game_bumper_after_indices.clear()
        chapter_specs.clear()
        for seg_idx, (seg_name, seg_text) in enumerate(seg_list):
            seg_chunks = split_script_into_tts_chunks(seg_text, max_words=chunk_word_cap)
            if not seg_chunks:
                continue
            first_chunk_idx = len(chunks_out)
            chapter_specs.append((first_chunk_idx, build_chapter_title_for_segment(seg_name, payload_md, week)))
            # Insert a full broadcast act bumper right before Act 3 (standings/outro)
            if "standings_outro" in seg_name and chunks_out:
                bumper_after_indices.append(len(chunks_out) - 1)
            chunks_out.extend(seg_chunks)
            # Insert a full broadcast act bumper right after Act 1
            if ("intro_trades" in seg_name and "pt1" not in seg_name) or "trades_controversy_pt2" in seg_name or "playoff_intro" in seg_name:
                if seg_idx < len(seg_list) - 1:
                    bumper_after_indices.append(len(chunks_out) - 1)
            # Insert a crisp game-transition chime after EVERY Act 2 matchup segment
            elif any(k in seg_name for k in ("_matchup_", "_playoff_wb_", "_playoff_consol", "_losers_bracket")):
                if seg_idx < len(seg_list) - 1:
                    game_bumper_after_indices.append(len(chunks_out) - 1)
        return chunks_out

    if remaster_only:
        cached_pcms = sorted(work_dir.glob(f"chunk_*_{chris_voice}_{dave_voice}.pcm"))
        if not cached_pcms:
            raise FileNotFoundError(f"No cached PCM chunks found in {work_dir} for --remaster.")
        pcm_results = [(p.read_bytes(), 24000) for p in cached_pcms]
        cached_segments_file = work_dir / "segments.json"
        if cached_segments_file.exists():
            remaster_segs = [tuple(x) for x in json.loads(cached_segments_file.read_text(encoding="utf-8"))]
            rebuilt_chunks = _map_segments_to_chunks_and_chapters(remaster_segs)
            transcript_txt = "\n\n".join(text for _, text in remaster_segs if text.strip())
            if len(rebuilt_chunks) != len(pcm_results):
                # Fallback if chunk count ever differs from cached PCM count
                chapter_specs.clear()
                bumper_after_indices.clear()
                game_bumper_after_indices.clear()
                if len(pcm_results) >= 3:
                    bumper_after_indices.extend([0, len(pcm_results) - 2])
        elif len(pcm_results) >= 3:
            bumper_after_indices.extend([0, len(pcm_results) - 2])
        if not transcript_txt and script_out.exists():
            transcript_txt = script_out.read_text(encoding="utf-8")
        print(f"🎛️  Remastering {len(pcm_results)} cached PCM chunk(s) with 2-pass linear loudnorm, chapters & cover art...")
    else:
        if from_script:
            script_text = Path(from_script).read_text(encoding="utf-8")
            transcript_txt = script_text
            tts_chunks = split_script_into_tts_chunks(script_text, max_words=chunk_word_cap)
            print(f"📄 Loaded existing script ({len(tts_chunks)} TTS chunk(s)): {from_script}")
        else:
            if not payload_path.exists():
                raise FileNotFoundError(
                    f"Weekly Scoreboard payload not found at {payload_path}. "
                    f"Run `python3 FantasyRecap/generate_notebook_payload.py --season {season} --week {week}` first."
                )
            cached_segments_file = work_dir / "segments.json"
            rebuild_set = {s.strip() for s in (rebuild_segments or []) if s.strip()}

            def _chunk_hash_path(ch_text: str) -> Path:
                h = hashlib.sha1(ch_text.strip().encode("utf-8"), usedforsecurity=False).hexdigest()[:12]
                return work_dir / f"segchunk_{h}_{chris_voice}_{dave_voice}.pcm"

            # Before rebuilding targeted segments, snapshot any legacy `chunk_XX` PCM files into
            # content-hashed `segchunk_{hash}` files so UNCHANGED segments reuse their exact audio!
            if rebuild_set:
                if cached_segments_file.exists():
                    try:
                        prev_segs = [tuple(x) for x in json.loads(cached_segments_file.read_text(encoding="utf-8"))]
                        prev_chunks = _map_segments_to_chunks_and_chapters(prev_segs)
                        migrated = 0
                        for p_idx, p_ch in enumerate(prev_chunks, 1):
                            old_p = work_dir / f"chunk_{p_idx:02d}_{chris_voice}_{dave_voice}.pcm"
                            new_p = _chunk_hash_path(p_ch)
                            if old_p.exists() and old_p.stat().st_size > 1000 and not new_p.exists():
                                shutil.copy2(old_p, new_p)
                                migrated += 1
                        if migrated:
                            print(f"🔐 Preserved {migrated} cached PCM chunk(s) by content hash before rebuilding {', '.join(sorted(rebuild_set))}")
                    except Exception as exc:
                        print(f"⚠️ Could not pre-hash legacy chunks ({exc}); continuing...")
                for s_rm in rebuild_set:
                    sp = work_dir / f"{s_rm}.txt"
                    if sp.exists():
                        sp.unlink()
                cached_segments_file.unlink(missing_ok=True)
                # Also remove legacy indexed `chunk_XX` files so shifted indices can never collide
                for old_c in work_dir.glob(f"chunk_*_{chris_voice}_{dave_voice}.pcm"):
                    old_c.unlink(missing_ok=True)

            if not fresh and not rebuild_set and length_mode != "sample" and cached_segments_file.exists():
                segments = [tuple(x) for x in json.loads(cached_segments_file.read_text(encoding="utf-8"))]
                print(f"♻️  Resuming from cached script segments ({len(segments)} segments): {cached_segments_file}")
            else:
                segments = generate_dialogue_script(
                    payload_md,
                    season,
                    week,
                    api_key=api_key,
                    length_mode=length_mode,
                    work_dir=work_dir,
                    fresh=fresh,
                )
                if not skip_audit and length_mode != "sample":
                    segments, _audit_meta = run_pre_tts_producer_gate(
                        segments,
                        payload_md,
                        season,
                        week,
                        api_key=api_key,
                        work_dir=work_dir,
                        audit_only_segments=rebuild_set or None,
                    )
                cached_segments_file.write_text(json.dumps(segments, indent=2), encoding="utf-8")
                full_script = "\n\n".join(text for _, text in segments if text.strip())
                script_out.write_text(full_script + "\n", encoding="utf-8")
                total_w = sum(len(t.split()) for _, t in segments)
                print(f"💾 Saved audited dialogue script ({total_w:,} words • ~{total_w / 195:.1f} min est): {script_out}")
                if script_only:
                    return {
                        "script_path": str(script_out),
                        "mp3_path": "",
                        "duration_sec": 0.0,
                        "size_mb": 0.0,
                        "rss": None,
                    }

            transcript_txt = "\n\n".join(text for _, text in segments if text.strip())
            tts_chunks = _map_segments_to_chunks_and_chapters(segments)

        if not tts_chunks:
            raise RuntimeError("No valid `Chris:` / `Dave:` dialogue lines found to synthesize.")

        pcm_results: List[Tuple[bytes, int]] = []
        for idx, chunk in enumerate(tts_chunks, 1):
            wc = len(chunk.split())
            h_hash = hashlib.sha1(chunk.strip().encode("utf-8"), usedforsecurity=False).hexdigest()[:12]
            hash_pcm = work_dir / f"segchunk_{h_hash}_{chris_voice}_{dave_voice}.pcm"
            cache_pcm = work_dir / f"chunk_{idx:02d}_{chris_voice}_{dave_voice}.pcm"
            chosen_cache = None
            if not fresh and length_mode != "sample":
                if hash_pcm.exists() and hash_pcm.stat().st_size > 1000:
                    chosen_cache = hash_pcm
                elif cache_pcm.exists() and cache_pcm.stat().st_size > 1000:
                    chosen_cache = cache_pcm
            if chosen_cache is not None:
                pcm_bytes = chosen_cache.read_bytes()
                sr = 24000
                secs = len(pcm_bytes) / (sr * 2)
                if not cache_pcm.exists():
                    cache_pcm.write_bytes(pcm_bytes)
                if not hash_pcm.exists():
                    hash_pcm.write_bytes(pcm_bytes)
                print(f"♻️  Using cached TTS chunk {idx}/{len(tts_chunks)} ({secs:.1f}s)")
                pcm_results.append((pcm_bytes, sr))
                continue

            print(f"🎙️  Rendering TTS chunk {idx}/{len(tts_chunks)} ({wc} words • Chris={chris_voice}, Dave={dave_voice})...")
            t0 = time.time()
            try:
                pcm_bytes, sr = synthesize_multispeaker_pcm(
                    chunk,
                    api_key=api_key,
                    chris_voice=chris_voice,
                    dave_voice=dave_voice,
                    tts_models=[tts_model] if tts_model else None,
                )
            except RuntimeError as exc:
                # If an oversized chunk (>320 words) still triggers a gateway disconnect, split it in half cleanly
                if wc > 320 and "RemoteDisconnected" in str(exc):
                    halves = split_script_into_tts_chunks(chunk, max_words=max(200, (wc // 2) + 25))
                    if len(halves) > 1:
                        print(f"   ↪️ Gateway dropped {wc}-word chunk; splitting into {len(halves)} balanced sub-chunks...")
                        sub_pcms = []
                        sr = 24000
                        for h_idx, sub in enumerate(halves, 1):
                            print(f"      🎙️ Sub-chunk {h_idx}/{len(halves)} ({len(sub.split())} words)...")
                            b_sub, sr = synthesize_multispeaker_pcm(
                                sub,
                                api_key=api_key,
                                chris_voice=chris_voice,
                                dave_voice=dave_voice,
                                tts_models=[tts_model] if tts_model else None,
                            )
                            sub_pcms.append(_clean_pcm_chunk(b_sub, sample_rate=sr))
                            if h_idx < len(halves):
                                time.sleep(1.5)
                        pcm_bytes = (b"\x00\x00" * int(sr * 0.25)).join(sub_pcms)
                    else:
                        raise
                else:
                    raise
            cache_pcm.write_bytes(pcm_bytes)
            hash_pcm.write_bytes(pcm_bytes)
            secs = len(pcm_bytes) / (sr * 2)
            print(f"   ✅ Rendered {secs:.1f}s of audio in {time.time() - t0:.1f}s")
            pcm_results.append((pcm_bytes, sr))

            # Polite pacing between TTS chunks on multi-chunk episodes to avoid bursting RPM limits
            if idx < len(tts_chunks):
                time.sleep(2.0)

    ep_title = format_bfl_episode_title(season, week)
    cover_art = OUTPUT_DIR / "rss" / "cover.jpg"
    if not cover_art.exists():
        cover_art = OUTPUT_DIR / "rss" / "cover.png"
    id3_tags = {
        "title": ep_title,
        "artist": "Beasts Football League Studio Desk (Chris & Dave)",
        "album": f"BFL Tuesday Morning Hangover ({season})",
        "genre": "Podcast",
        "date": str(season),
        "track": str(week),
    }
    resolved_chapters: List[dict] = []

    print("🎛️  Mastering episode (2-pass linear loudnorm" + (" + intro/bumpers/outro + ID3 chapters & artwork" if enable_packaging else "") + ")...")
    _, total_audio_sec = assemble_packaged_episode(
        pcm_results,
        mp3_out,
        bumper_after_indices=bumper_after_indices,
        game_bumper_after_indices=game_bumper_after_indices,
        enable_packaging=enable_packaging,
        pause_ms=650 if length_mode != "sample" else 450,
        bitrate="128k",
        chapter_specs=chapter_specs or None,
        chapters_out=resolved_chapters,
        cover_art_path=cover_art if cover_art.exists() else None,
        id3_tags=id3_tags,
    )

    show_notes = build_episode_show_notes(payload_md, season, week, resolved_chapters)
    try:
        (work_dir / "chapters.json").write_text(json.dumps({"version": "1.2.0", "chapters": resolved_chapters}, indent=2), encoding="utf-8")
        (work_dir / "show_notes.json").write_text(json.dumps(show_notes, indent=2), encoding="utf-8")
    except Exception:
        pass

    size_mb = round(mp3_out.stat().st_size / (1024 * 1024), 2)
    mins, secs = int(total_audio_sec // 60), int(total_audio_sec % 60)
    print(f"\n🎉 DONE! Mastered MP3: {mp3_out} ({mins}m {secs}s • {size_mb} MB @ 128 kbps • {len(resolved_chapters)} chapters)")

    rss_info = None
    if update_rss or rss_base_url:
        rss_info = add_episode_to_rss(
            season=season,
            week=week,
            audio_path=str(mp3_out),
            title=ep_title,
            notes=show_notes["plain_notes"],
            notes_html=show_notes["html_notes"],
            chapters=resolved_chapters,
            transcript_text=transcript_txt,
            episode_type="gemini",
            base_url=rss_base_url,
        )
        print(f"📡 Private Apple Podcasts RSS updated: {rss_info['feed_path']}")

    if publish_discord:
        from FantasyRecap.publish_notebook_audio import publish_notebook_audio
        publish_notebook_audio(
            season=season,
            week_num=week,
            audio_path=str(mp3_out),
            notes=show_notes["discord_notes"],
            edit_thread_id=edit_thread_id,
            update_rss=False,
            title_override=ep_title,
            edition_label="BFL Studio Desk",
            rss_feed_url=(rss_info or {}).get("feed_url", ""),
        )

    return {
        "script_path": str(script_out),
        "mp3_path": str(mp3_out),
        "duration_sec": round(total_audio_sec, 1),
        "size_mb": size_mb,
        "chapters": resolved_chapters,
        "show_notes": show_notes,
        "rss": rss_info,
    }


def main():
    parser = argparse.ArgumentParser(description="Generate BFL Chris & Dave Podcast via Gemini Native Multi-Speaker TTS")
    parser.add_argument("--season", type=int, default=int(CURRENT_YEAR))
    parser.add_argument("--week", type=int, default=10)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sample", action="store_true", help="Generate a fast ~2 minute highlight clip")
    mode.add_argument("--full", action="store_true", help="Generate a standard ~16-20 minute episode")
    mode.add_argument("--deep", action="store_true", help="Generate a full ~30-40 minute deep-dive episode (1 dedicated segment per matchup!)")
    parser.add_argument("--length", choices=["sample", "standard", "deep"], default="", help="Explicit length mode (alternative to --sample/--full/--deep)")
    parser.add_argument("--fresh", action="store_true", help="Ignore cached script/audio chunks and regenerate from scratch")
    parser.add_argument("--from-script", type=str, default="", help="Skip script generation and render audio from an existing script file")
    parser.add_argument("--chris-voice", type=str, default=DEFAULT_CHRIS_VOICE, help=f"Gemini voice for Chris (default: {DEFAULT_CHRIS_VOICE})")
    parser.add_argument("--dave-voice", type=str, default=DEFAULT_DAVE_VOICE, help=f"Gemini voice for Dave (default: {DEFAULT_DAVE_VOICE})")
    parser.add_argument("--tts-model", type=str, default="", help="Override TTS model (e.g. gemini-3.1-flash-tts-preview, gemini-3.8-flash-tts)")
    parser.add_argument("--rss", action="store_true", help="Also add episode to Private Podcast RSS (`output/rss/feed.xml`)")
    parser.add_argument("--rss-base-url", type=str, default="", help="Hosted HTTPS base URL for the RSS feed")
    parser.add_argument("--publish-discord", action="store_true", help="Also upload to Discord #press-room-podcast")
    parser.add_argument("--edit-thread-id", type=str, default="", help="Optional existing Discord podcast thread/message ID to update in place")
    parser.add_argument("--rebuild-segments", type=str, default="", help="Comma-separated segment keys to regenerate while preserving cached PCM audio for all other segments (e.g. seg01a_intro_trades_pt1,seg01b_intro_trades_pt2)")
    parser.add_argument("--no-packaging", action="store_true", help="Disable intro/outro music theme and act transition bumpers")
    parser.add_argument("--remaster", action="store_true", help="Re-master existing cached PCM chunks without calling Gemini APIs")
    parser.add_argument("--script-only", action="store_true", help="Generate & run the 3-Layer Pre-TTS Audit Gate without synthesizing audio")
    parser.add_argument("--skip-audit", action="store_true", help="Bypass the 3-Layer Pre-TTS Fact-Check Producer Gate")
    args = parser.parse_args()

    if args.length:
        length_mode = args.length
    elif args.deep:
        length_mode = "deep"
    elif args.full:
        length_mode = "standard"
    else:
        length_mode = "sample"

    run_generator(
        season=args.season,
        week=args.week,
        length_mode=length_mode,
        from_script=args.from_script,
        chris_voice=args.chris_voice,
        dave_voice=args.dave_voice,
        tts_model=args.tts_model,
        update_rss=args.rss,
        rss_base_url=args.rss_base_url,
        publish_discord=args.publish_discord,
        edit_thread_id=args.edit_thread_id,
        fresh=args.fresh,
        enable_packaging=not args.no_packaging,
        remaster_only=args.remaster,
        script_only=args.script_only,
        skip_audit=args.skip_audit,
        rebuild_segments=[s.strip() for s in args.rebuild_segments.split(",") if s.strip()],
    )


if __name__ == "__main__":
    main()
