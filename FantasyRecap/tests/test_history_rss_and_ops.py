import json
import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from FantasyRecap.bfl_history_db import DB_PATH, _parse_draft_picks, _parse_team_seasons, init_db, validate_readonly_sql
from FantasyRecap.core.ops import ProcessLock
from FantasyRecap.gemini_podcast_generator import (
    _clean_pcm_chunk,
    _sanitize_script,
    apply_phonetics,
    assemble_packaged_episode,
    format_spoken_records,
    pcm_chunks_to_wav,
    split_script_into_tts_chunks,
)
from FantasyRecap.generate_notebook_payload import analyze_trade_strategic_motives
from FantasyRecap.league_history_intelligence import _compile_h2h_from_sqlite
from FantasyRecap.podcast_packaging import get_packaging_assets
from FantasyRecap.podcast_rss_builder import add_episode_to_rss, upload_file_to_gcs


class TestSQLValidatorAndHistoryFastPath(unittest.TestCase):
    def test_parse_team_seasons_divisions_ranks_and_same_division_query(self):
        import sqlite3

        sample_espn = {
            "settings": {
                "scheduleSettings": {
                    "playoffTeamCount": 7,
                    "divisions": [{"id": 1, "name": "North"}, {"id": 2, "name": "South"}],
                }
            },
            "members": [
                {"id": "m1", "firstName": "Nick", "lastName": "Christus"},
                {"id": "m2", "firstName": "Dan", "lastName": "Kruszewski"},
                {"id": "m3", "firstName": "Abe", "lastName": "Thomas"},
            ],
            "teams": [
                {
                    "id": 1, "name": "Mykonos Minotaurs", "primaryOwner": "m1", "owners": ["m1"],
                    "divisionId": 1, "playoffSeed": 2, "rankCalculatedFinal": 3,
                    "record": {"overall": {"wins": 10, "losses": 4, "ties": 0, "pointsFor": 1620.5, "pointsAgainst": 1410.0},
                               "division": {"wins": 4, "losses": 2, "ties": 0}},
                },
                {
                    "id": 2, "name": "Dynasty Destroyers", "primaryOwner": "m2", "owners": ["m2"],
                    "divisionId": 1, "playoffSeed": 6, "rankCalculatedFinal": 2,
                    "record": {"overall": {"wins": 8, "losses": 6, "ties": 0, "pointsFor": 1510.2, "pointsAgainst": 1490.0},
                               "division": {"wins": 3, "losses": 3, "ties": 0}},
                },
                {
                    "id": 3, "name": "Crashee Bandicoot", "primaryOwner": "m3", "owners": ["m3"],
                    "divisionId": 2, "playoffSeed": 1, "rankCalculatedFinal": 1,
                    "record": {"overall": {"wins": 11, "losses": 3, "ties": 0, "pointsFor": 1700.0, "pointsAgainst": 1300.0},
                               "division": {"wins": 5, "losses": 1, "ties": 0}},
                },
            ],
            "schedule": [
                {"playoffTierType": "WINNERS_BRACKET", "away": {"teamId": 1}, "home": {"teamId": 2}},
                {"playoffTierType": "WINNERS_BRACKET", "away": {"teamId": 2}, "home": {"teamId": 3}},
            ],
        }

        rows = _parse_team_seasons(sample_espn, season=2025, current_yr=2026)
        self.assertEqual(len(rows), 3)

        conn = sqlite3.connect(":memory:")
        init_db(conn)
        conn.executemany(
            "INSERT INTO team_seasons VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        res = conn.execute(
            """
            SELECT a.season, a.division_name, a.division_rank, b.division_rank
            FROM team_seasons a
            JOIN team_seasons b
              ON a.season = b.season AND a.division_id = b.division_id AND a.team_id != b.team_id
            WHERE a.owner = 'Nick Christus' AND b.owner = 'Daniel Kruszewski'
            """
        ).fetchall()
        conn.close()
        self.assertEqual(res, [(2025, "North", 1, 2)])

    def test_parse_draft_picks_computes_pos_ranks_value_delta_and_round_baseline(self):
        import sqlite3

        conn = sqlite3.connect(":memory:")
        init_db(conn)
        # Seed a couple of starter boxscores for drafter Team 1 (player 102)
        conn.execute(
            "INSERT INTO player_boxscores VALUES (2025,1,1,1,'Mykonos','Nick Christus','Nick Christus',2,'Dan','NONE',1,0,0,102,'Puka Steal','LAR','WR',4,'WR',1,24.5,10.0)"
        )
        conn.execute(
            "INSERT INTO player_boxscores VALUES (2025,2,2,1,'Mykonos','Nick Christus','Nick Christus',2,'Dan','NONE',1,0,0,102,'Puka Steal','LAR','WR',4,'WR',1,21.5,11.0)"
        )
        conn.commit()

        draft_data = {
            "members": [
                {"id": "m1", "firstName": "Nick", "lastName": "Christus"},
                {"id": "m2", "firstName": "Dan", "lastName": "Kruszewski"},
            ],
            "teams": [
                {"id": 1, "name": "Mykonos", "primaryOwner": "m1", "owners": ["m1"]},
                {"id": 2, "name": "Destroyers", "primaryOwner": "m2", "owners": ["m2"]},
            ],
            "draftDetail": {
                "picks": [
                    {"overallPickNumber": 1, "roundId": 1, "roundPickNumber": 1, "teamId": 2, "playerId": 101},
                    {"overallPickNumber": 2, "roundId": 1, "roundPickNumber": 2, "teamId": 1, "playerId": 103},
                    {"overallPickNumber": 150, "roundId": 10, "roundPickNumber": 6, "teamId": 1, "playerId": 102},
                ]
            },
        }
        player_info = {
            101: {"name": "Round1 Bust", "position": "WR", "pro_team": "NYJ", "season_points": 90.0, "season_ppg": 6.0, "has_season_stats": 1},
            103: {"name": "Round1 Stud", "position": "WR", "pro_team": "CIN", "season_points": 290.0, "season_ppg": 17.1, "has_season_stats": 1},
            102: {"name": "Puka Steal", "position": "WR", "pro_team": "LAR", "season_points": 260.0, "season_ppg": 15.3, "has_season_stats": 1},
        }

        rows = _parse_draft_picks(draft_data, player_info, season=2025, conn=conn)
        self.assertEqual(len(rows), 3)
        conn.executemany(
            "INSERT INTO draft_picks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        steal = conn.execute(
            "SELECT player_name, pos_draft_rank, pos_finish_rank, pos_value_delta, started_points_for_drafter, weeks_started_for_drafter FROM draft_picks WHERE player_id = 102"
        ).fetchone()
        bust = conn.execute(
            "SELECT player_name, pos_draft_rank, pos_finish_rank, pos_value_delta, points_above_round_avg FROM draft_picks WHERE player_id = 101"
        ).fetchone()
        conn.close()

        # Drafted as WR3 (pick 150), finished WR2 -> pos_value_delta = +1; started 2 wks for 46.0 pts for drafter
        self.assertEqual(steal, ("Puka Steal", 3, 2, 1, 46.0, 2))
        # Drafted as WR1 (pick 1), finished WR3 -> pos_value_delta = -2; Round 1 avg = (90+290)/2 = 190 -> -100.0 vs round avg
        self.assertEqual(bust, ("Round1 Bust", 1, 3, -2, -100.0))
    def test_readonly_sql_validator_allows_select_and_with(self):
        self.assertEqual(validate_readonly_sql("SELECT * FROM games LIMIT 5;"), "SELECT * FROM games LIMIT 5")
        self.assertTrue(validate_readonly_sql("WITH cte AS (SELECT 1) SELECT * FROM cte").startswith("WITH"))

    def test_readonly_sql_validator_blocks_mutations_and_injection(self):
        bad_queries = [
            "",
            "DELETE FROM games",
            "DROP TABLE games",
            "SELECT * FROM games; DROP TABLE games",
            "PRAGMA table_info(games)",
            "UPDATE games SET win = 1",
            "ATTACH DATABASE '/tmp/x.db' AS x",
        ]
        for q in bad_queries:
            with self.assertRaises(ValueError, msg=f"Should reject: {q}"):
                validate_readonly_sql(q)

    def test_sqlite_h2h_fast_path_loads_when_db_present(self):
        if not DB_PATH.exists():
            self.skipTest("bfl_history.db not present")
        h2h, career_stats, covered_years = _compile_h2h_from_sqlite(current_season=2026, up_to_week=11)
        self.assertGreater(len(h2h), 50)
        self.assertIn("Nick Christus", career_stats)
        self.assertIn(2008, covered_years)
        self.assertIn(2025, covered_years)


class TestProcessLockAndRSSBuilder(unittest.TestCase):
    def test_atomic_process_lock_prevents_double_acquire(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "test.lock"
            lock1 = ProcessLock(lock_path)
            lock2 = ProcessLock(lock_path)
            self.assertTrue(lock1.acquire())
            self.assertTrue(ProcessLock.is_locked(lock_path))
            self.assertFalse(lock2.acquire())
            lock1.release()
            self.assertFalse(ProcessLock.is_locked(lock_path))
            self.assertTrue(lock2.acquire())
            lock2.release()

    def test_podcast_rss_builder_generates_valid_itunes_feed(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_audio = tmp_path / "sample.mp3"
            fake_audio.write_bytes(b"ID3" + b"\x00" * 1024)
            rss_dir = tmp_path / "rss"

            with patch("FantasyRecap.podcast_rss_builder.upload_file_to_gcs") as mock_gcs_upload:
                info = add_episode_to_rss(
                    season=2026,
                    week=10,
                    audio_path=str(fake_audio),
                    title="Week 10 Test Episode",
                    notes="Test recap notes",
                    base_url="https://pod.bfl.test",
                    rss_dir=rss_dir,
                )
                # Guardrail: custom temp rss_dir must NEVER touch live GCS!
                mock_gcs_upload.assert_not_called()
            feed_path = Path(info["feed_path"])
            self.assertTrue(feed_path.exists())
            root = ET.fromstring(feed_path.read_text(encoding="utf-8"))
            self.assertEqual(root.tag, "rss")
            channel = root.find("channel")
            self.assertIsNotNone(channel)
            items = channel.findall("item")
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].find("title").text, "Week 10 Test Episode")
            enc = items[0].find("enclosure")
            self.assertEqual(enc.attrib["url"], "https://pod.bfl.test/episodes/bfl_notebooklm_s2026_w10.mp3")
            self.assertEqual(enc.attrib["type"], "audio/mpeg")

    def test_gemini_podcast_phonetics_chunking_and_wav_stitching(self):
        import wave

        raw = (
            "**Chris:** Let us look at Nick Christus, Saagar, Dino, Nael, AMO, and rej hoxha chasing the Jabroni Trophy! [laughs]\n"
            "**Dave:** I am telling you, Lukose and Kruszewski traded Perine, Jeanty, and Tyler Shough for 9. points in Mykonos!\n"
            "Chris: Quick shoutout to the wire before we move on, with Lukose grabbing"
        )
        cleaned = _sanitize_script(raw)
        self.assertIn("Let's", cleaned)
        self.assertIn("I'm", cleaned)
        self.assertIn("Sah-gar", cleaned)
        self.assertIn("Dee-no", cleaned)
        self.assertIn("Nyle", cleaned)
        self.assertIn("AMO", cleaned)  # AMO ("Ammo") stays untouched!
        self.assertIn("Pee-rine", cleaned)
        self.assertIn("Jen-tee", cleaned)
        self.assertIn("Shuck", cleaned)
        self.assertIn("9 points", cleaned)
        self.assertIn("Ray Hozha", cleaned)
        self.assertIn("Jah-bronee", cleaned)
        self.assertIn("Luke-ose", cleaned)
        self.assertIn("Kris-tus", cleaned)
        self.assertIn("Kroo-sheff-skee", cleaned)
        self.assertIn("Mee-ko-nos", cleaned)
        self.assertNotIn("[laughs]", cleaned)
        self.assertNotIn("**", cleaned)
        # Incomplete trailing fragment without terminal punctuation must be dropped
        self.assertNotIn("grabbing", cleaned)

        chunks = split_script_into_tts_chunks(cleaned, max_words=12)
        self.assertEqual(len(chunks), 2)
        # Ensure balanced chunking never produces a tiny tail when total_words <= max_words
        single = split_script_into_tts_chunks(cleaned, max_words=500)
        self.assertEqual(len(single), 1)

        with tempfile.TemporaryDirectory() as tmp:
            wav_path = Path(tmp) / "out.wav"
            # 2 chunks of 0.1s silence at 24kHz 16-bit mono PCM (2400 samples * 2 bytes = 4800 bytes each)
            chunk_pcm = b"\x00\x00" * 2400
            pcm_chunks_to_wav([(chunk_pcm, 24000), (chunk_pcm, 24000)], wav_path, pause_ms=100)
            with wave.open(str(wav_path), "rb") as wf:
                self.assertEqual(wf.getnchannels(), 1)
                self.assertEqual(wf.getsampwidth(), 2)
                self.assertEqual(wf.getframerate(), 24000)
                # 2400 + 2400 (pause) + 2400 = 7200 frames (0.3s)
                self.assertEqual(wf.getnframes(), 7200)

    def test_format_spoken_records_converts_records_without_touching_scores_or_hyphens(self):
        sample = (
            "Nick entered at 4-6 and moves to 5-6, while Daniel sits at 6-5 with a 6-5 record. "
            "Ray leads the all-time series 12-10, and Alex (5-5) won a 3-for-1 trade after Herbert's 27-24 loss on 11-23 with a B-plus grade."
        )
        out = format_spoken_records(sample)
        self.assertIn("entered at 4 and 6", out)
        self.assertIn("moves to 5 and 6", out)
        self.assertIn("sits at 6 and 5", out)
        self.assertIn("a 6 and 5 record", out)
        self.assertIn("all-time series 12 and 10", out)
        self.assertIn("(5 and 5)", out)
        # Must NOT corrupt non-records
        self.assertIn("3-for-1", out)
        self.assertIn("27-24 loss", out)
        self.assertIn("11-23", out)
        self.assertIn("B-plus", out)

    def test_trade_analysis_uses_entering_week_records(self):
        tr = {
            "owner_a": "Nick Christus",
            "owner_b": "Daniel Kruszewski",
            "a_sends": [{"name": "Samaje Perine", "pos": "RB", "injury": "ACTIVE"}],
            "b_sends": [{"name": "Brenton Strange", "pos": "TE", "injury": "ACTIVE"}],
        }
        teams = {1: {"owner": "Nick Christus"}, 2: {"owner": "Daniel Kruszewski"}}
        entering = {
            1: {"overall_w": 4, "overall_l": 6, "pf_rank": 9},
            2: {"overall_w": 6, "overall_l": 4, "pf_rank": 6},
        }
        raw_data = {
            "teams": [
                {
                    "id": 1,
                    "roster": {
                        "entries": [
                            {
                                "lineupSlotId": 6,
                                "playerPoolEntry": {
                                    "player": {"id": 10, "fullName": "Brenton Strange", "defaultPositionId": 4, "injuryStatus": "ACTIVE", "stats": [{"statSourceId": 1, "scoringPeriodId": 11, "appliedTotal": 6.4}]}
                                },
                            },
                            {
                                "lineupSlotId": 20,
                                "playerPoolEntry": {
                                    "player": {"id": 11, "fullName": "Brock Bowers", "defaultPositionId": 4, "injuryStatus": "OUT", "stats": [{"statSourceId": 0, "scoringPeriodId": 11, "appliedTotal": 0.0}]}
                                },
                            },
                        ]
                    },
                },
                {
                    "id": 2,
                    "roster": {
                        "entries": [
                            {
                                "lineupSlotId": 2,
                                "playerPoolEntry": {
                                    "player": {"id": 20, "fullName": "Samaje Perine", "defaultPositionId": 2, "injuryStatus": "ACTIVE", "stats": [{"statSourceId": 1, "scoringPeriodId": 11, "appliedTotal": 6.9}]}
                                },
                            },
                            {
                                "lineupSlotId": 2,
                                "playerPoolEntry": {
                                    "player": {"id": 21, "fullName": "Tony Pollard", "defaultPositionId": 2, "injuryStatus": "ACTIVE", "stats": [{"statSourceId": 1, "scoringPeriodId": 11, "appliedTotal": 14.0}]}
                                },
                            },
                            {
                                "lineupSlotId": 21,
                                "playerPoolEntry": {
                                    "player": {"id": 22, "fullName": "Josh Jacobs", "defaultPositionId": 2, "injuryStatus": "INJURY_RESERVE", "stats": []}
                                },
                            },
                            {
                                "lineupSlotId": 20,
                                "playerPoolEntry": {
                                    "player": {"id": 23, "fullName": "Rhamondre Stevenson", "defaultPositionId": 2, "injuryStatus": "ACTIVE", "stats": [{"statSourceId": 0, "scoringPeriodId": 11, "appliedTotal": 0.0}, {"statSourceId": 1, "scoringPeriodId": 11, "appliedTotal": 0.0}]}
                                },
                            },
                        ]
                    },
                },
            ]
        }
        player_context = {
            10: {"pos_rank": 22, "season_avg": 6.1, "injury": "ACTIVE"},
            11: {"pos_rank": 4, "season_avg": 13.8, "injury": "OUT"},
            20: {"pos_rank": 46, "season_avg": 5.8, "injury": "ACTIVE"},
            21: {"pos_rank": 19, "season_avg": 12.1, "injury": "ACTIVE"},
            22: {"pos_rank": 12, "season_avg": 14.5, "injury": "INJURY_RESERVE"},
            23: {"pos_rank": 32, "season_avg": 8.4, "injury": "ACTIVE"},
        }
        an = analyze_trade_strategic_motives(
            tr, teams, entering, entering_week=11, raw_data=raw_data, player_context=player_context, week_num=11
        )
        self.assertTrue(an["tier"].startswith("Depth / Role-Player Swap"))
        self.assertEqual(an["theme"], "Mutual Emergency Depth & Spot-Start Swap")
        self.assertIn("entering Week 11 at 4-6", an["owner_a_why"])
        self.assertIn("Brock Bowers (Out)", an["owner_a_why"])
        self.assertIn("0 other active TEs", an["owner_a_why"])
        self.assertIn("entering Week 11 at 6-4", an["owner_b_why"])
        self.assertIn("Josh Jacobs (IR)", an["owner_b_why"])
        self.assertIn("Rhamondre Stevenson (inactive/bye)", an["owner_b_why"])
        self.assertIn("Tony Pollard", an["owner_b_why"])

    def test_packaged_episode_assembly_produces_valid_stereo_mp3(self):
        import io
        import wave
        import numpy as np

        assets = get_packaging_assets()
        for k in ("intro", "bumper", "outro"):
            self.assertTrue(assets[k].exists(), f"Missing packaging asset {k}")

        sr = 24000
        t = np.arange(sr, dtype=np.float32) / sr
        tone = (np.sin(2 * np.pi * 220.0 * t) * 4000.0).astype(np.int16).tobytes()

        # Wrap tone in a RIFF/WAVE container with trailing IPTC metadata garbage (like gemini-3.8-flash-tts)
        wav_buf = io.BytesIO()
        with wave.open(wav_buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(tone)
        wav_with_trailer = wav_buf.getvalue() + b"JUNK" + b"\xff" * 4000
        cleaned = _clean_pcm_chunk(wav_with_trailer, sample_rate=sr)
        self.assertEqual(len(cleaned), len(tone))  # Exact audio samples extracted; header + trailer stripped!

        with tempfile.TemporaryDirectory() as tmp:
            mp3_out = Path(tmp) / "packaged.mp3"
            out_path, dur_sec = assemble_packaged_episode(
                [(tone, sr), (tone, sr), (tone, sr)],
                mp3_out,
                bumper_after_indices=[0, 1],
                enable_packaging=True,
                pause_ms=200,
            )
            self.assertTrue(out_path.exists())
            self.assertGreater(out_path.stat().st_size, 10000)
            # 2.4s intro lead + 3s speech + 2 bumpers (~2.5s) + ~3.4s outro tail > 9s
            self.assertGreater(dur_sec, 9.0)

    def test_gcs_rest_uploader_sends_auth_and_cache_headers(self):
        from unittest.mock import MagicMock, patch

        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "feed.xml"
            sample.write_text("<rss/>", encoding="utf-8")
            mock_post = MagicMock(return_value=MagicMock(status_code=200))
            mock_patch = MagicMock(return_value=MagicMock(status_code=200))
            with patch("FantasyRecap.podcast_rss_builder._get_gcs_access_token", return_value="fake-tok"), \
                 patch("FantasyRecap.podcast_rss_builder.requests.post", mock_post), \
                 patch("FantasyRecap.podcast_rss_builder.requests.patch", mock_patch):
                url = upload_file_to_gcs(
                    sample,
                    "bfl-pod-secret123",
                    "feed.xml",
                    content_type="application/rss+xml; charset=utf-8",
                    cache_control="no-cache, max-age=60",
                )
            self.assertEqual(url, "https://storage.googleapis.com/bfl-pod-secret123/feed.xml")
            self.assertEqual(mock_post.call_count, 1)
            self.assertEqual(mock_post.call_args.kwargs["headers"]["Authorization"], "Bearer fake-tok")
            self.assertEqual(mock_patch.call_count, 1)

    def test_playoff_clinch_losers_bracket_and_tuesday_auto_publish(self):
        from FantasyRecap.generate_notebook_payload import (
            build_bfl_playoff_bracket_summary,
            classify_bfl_clinch_status,
            classify_bfl_playoff_matchup,
        )
        from FantasyRecap.gemini_podcast_generator import (
            format_bfl_episode_title,
            partition_playoff_matchups,
        )
        from FantasyRecap.bfl_auto_scheduler import load_scheduler_state

        # 1. Clinch / Elimination status (Weeks 12–13 Monte Carlo + Week 14 locked)
        self.assertEqual(classify_bfl_clinch_status(12, 1, {"bye_pct": 100.0, "div_title_pct": 100.0, "playoff_pct": 100.0}), "CLINCHED #1 SEED & FIRST-ROUND BYE")
        self.assertEqual(classify_bfl_clinch_status(12, 2, {"bye_pct": 10.0, "div_title_pct": 100.0, "playoff_pct": 100.0}), "CLINCHED DIVISION & PLAYOFFS")
        self.assertEqual(classify_bfl_clinch_status(13, 5, {"bye_pct": 0.0, "div_title_pct": 5.0, "playoff_pct": 100.0}), "CLINCHED PLAYOFF BERTH")
        self.assertIn("LOSER'S BRACKET", classify_bfl_clinch_status(13, 14, {"bye_pct": 0.0, "div_title_pct": 0.0, "playoff_pct": 0.0}))
        self.assertEqual(classify_bfl_clinch_status(13, 8, {"bye_pct": 0.0, "div_title_pct": 12.0, "playoff_pct": 44.0}), "")
        self.assertEqual(classify_bfl_clinch_status(14, 1, {}), "CLINCHED #1 SEED & FIRST-ROUND BYE")
        self.assertIn("LOSER'S BRACKET", classify_bfl_clinch_status(14, 8, {}))

        # 2. Playoff & Loser's Bracket classification (Weeks 15, 16, 17 + 3rd-place detection!)
        teams = {
            1: {"id": 1, "owner": "Seed1 Bye"},
            2: {"id": 2, "owner": "Seed2 Team"},
            3: {"id": 3, "owner": "Seed3 Team"},
            4: {"id": 4, "owner": "Seed4 Team"},
            8: {"id": 8, "owner": "Seed8 LoserBye"},
            9: {"id": 9, "owner": "Seed9 Loser"},
            10: {"id": 10, "owner": "Seed10 Loser"},
        }
        seed_map = {v["owner"]: {"seed": k, "div_name": "East"} for k, v in teams.items()}
        wk15_wb = {"winner": teams[2], "loser": teams[3], "away_score": 120.0, "home_score": 110.0, "playoff_tier": "WINNERS_BRACKET", "is_winners_bracket": True}
        wk15_lb = {"winner": teams[9], "loser": teams[10], "away_score": 95.0, "home_score": 88.0, "playoff_tier": "LOSERS_CONSOLATION_LADDER", "is_losers_bracket": True}

        cls15_wb = classify_bfl_playoff_matchup(wk15_wb, 15, seed_map, [], teams)
        cls15_lb = classify_bfl_playoff_matchup(wk15_lb, 15, seed_map, [], teams)
        self.assertEqual(cls15_wb["category"], "winners_bracket")
        self.assertIn("QUARTERFINAL", cls15_wb["badge"])
        self.assertEqual(cls15_lb["category"], "losers_bracket")
        self.assertIn("#1 overall", cls15_lb["stakes"])

        # Week 17: distinguish 3rd-place payout game (two Wk 16 Semifinal losers: 3 vs 4) from 5th-place game
        raw_sched = [
            {"matchupPeriodId": 16, "playoffTierType": "WINNERS_BRACKET", "away": {"teamId": 1, "totalPoints": 130.0}, "home": {"teamId": 4, "totalPoints": 100.0}},
            {"matchupPeriodId": 16, "playoffTierType": "WINNERS_BRACKET", "away": {"teamId": 2, "totalPoints": 125.0}, "home": {"teamId": 3, "totalPoints": 105.0}},
        ]
        wk17_3rd = {"winner": teams[3], "loser": teams[4], "away_score": 115.0, "home_score": 102.0, "playoff_tier": "WINNERS_CONSOLATION_LADDER", "is_winners_consolation": True}
        cls17_3rd = classify_bfl_playoff_matchup(wk17_3rd, 17, seed_map, raw_sched, teams)
        self.assertIn("3RD PLACE CASH PAYOUT", cls17_3rd["badge"])

        # 3. Week 15 Bracket summary identifies BOTH #1 Seed Bye & #8 Loser's Bracket Bye!
        summary15 = build_bfl_playoff_bracket_summary({"schedule": []}, 15, teams, seed_map, [wk15_wb, wk15_lb])
        self.assertIn("Seed1 Bye", summary15)
        self.assertIn("Seed8 LoserBye", summary15)
        self.assertIn("1st choice of next year's draft slot", summary15)

        # 4. Episode titles & playoff matchup partitioning
        self.assertIn("Playoff Quarterfinals", format_bfl_episode_title(2026, 15))
        self.assertIn("Super Bowl Championship Finale", format_bfl_episode_title(2026, 17))
        wb_p, lb_p, wc_p = partition_playoff_matchups([
            "### 🏟️ MATCHUP #1 OF 3: A vs B [🏆 PLAYOFF QUARTERFINAL]\n**Bracket Stakes (WINNERS_BRACKET):** ...",
            "### 🏟️ MATCHUP #2 OF 3: C vs D [🎯 LOSER'S BRACKET RD 1]\n**Bracket Stakes (LOSERS_BRACKET):** ...",
            "### 🏟️ MATCHUP #3 OF 3: E vs F [🥉 3RD PLACE CASH PAYOUT GAME]\n**Bracket Stakes (WINNERS_CONSOLATION):** ...",
        ])
        self.assertEqual((len(wb_p), len(lb_p), len(wc_p)), (1, 1, 1))

        # 5. Auto-scheduler initializes Tuesday podcast auto-publish flag cleanly
        st = load_scheduler_state(2099, 15)
        self.assertIn("tuesday_podcast_published", st)
        self.assertFalse(st["tuesday_podcast_published"])

    def test_legacy_stakes_profiles_and_paid_tier_model_promotion(self):
        from unittest.mock import patch
        from FantasyRecap.generate_notebook_payload import (
            build_bfl_legacy_stakes_profiles,
            format_matchup_legacy_block,
        )
        from FantasyRecap.gemini_podcast_generator import _resolve_podcast_script_models

        # 1. Paid-tier env var promotes flagship Pro/Flash scriptwriters; Free tier returns None
        with patch.dict(os.environ, {"GEMINI_PAID_TIER": "1", "GEMINI_PODCAST_SCRIPT_MODELS": ""}, clear=False):
            m_paid = _resolve_podcast_script_models()
            self.assertIsNotNone(m_paid)
            self.assertEqual(m_paid[0], "gemini-3.1-pro-preview")
        with patch.dict(os.environ, {"GEMINI_PAID_TIER": "", "GEMINI_PODCAST_SCRIPT_MODELS": ""}, clear=False):
            self.assertIsNone(_resolve_podcast_script_models())

        # 2. Verify real 18-year BFL DB legacy hooks (if present locally)
        db_file = Path(__file__).resolve().parent.parent / "live_state" / "bfl_history.db"
        if db_file.exists() and db_file.stat().st_size > 0:
            seed_map = {
                "Samran Mirza": {"seed": 1},
                "Nael Ahmed": {"seed": 2},
                "Alex Kite": {"seed": 4},
                "Daniel Kruszewski": {"seed": 6},
                "Tommy Ehrlich": {"seed": 7},
                "Blake Whitehouse": {"seed": 9},
                "Nick Christus": {"seed": 12},
                "Abe Thomas": {"seed": 14},
            }
            po_odds = {
                "Samran Mirza": {"playoff_pct": 100.0, "div_title_pct": 99.0},
                "Nael Ahmed": {"playoff_pct": 96.0, "div_title_pct": 80.0},
                "Alex Kite": {"playoff_pct": 91.0, "div_title_pct": 60.0},
                "Daniel Kruszewski": {"playoff_pct": 55.0, "div_title_pct": 45.0},
                "Tommy Ehrlich": {"playoff_pct": 66.0, "div_title_pct": 40.0},
                "Blake Whitehouse": {"playoff_pct": 48.0, "div_title_pct": 15.0},
                "Nick Christus": {"playoff_pct": 1.0, "div_title_pct": 0.0},
                "Abe Thomas": {"playoff_pct": 0.0, "div_title_pct": 0.0},
            }
            leg, po_h2h, md = build_bfl_legacy_stakes_profiles(2026, 12, po_odds, seed_map, db_path=db_file)
            self.assertIn("FIRST EVER BFL playoff", " ".join(leg["Nael Ahmed"]["hooks"]))
            self.assertIn("5 years", " ".join(leg["Alex Kite"]["hooks"]))
            self.assertIn("9 years", " ".join(leg["Blake Whitehouse"]["hooks"]))
            self.assertIn("FIRST EVER division crown", " ".join(leg["Daniel Kruszewski"]["hooks"]))
            self.assertIn("Shawn Lukose", " ".join(leg["Samran Mirza"]["hooks"]))
            # Eliminated / buried past champs MUST NOT be hyped as live title contenders
            abe_txt = " ".join(leg["Abe Thomas"]["hooks"])
            nick_txt = " ".join(leg["Nick Christus"]["hooks"])
            self.assertIn("ELIMINATED", abe_txt)
            self.assertNotIn("ONE ring away", abe_txt)
            self.assertIn("On life support", nick_txt)
            self.assertNotIn("ONE ring away", nick_txt)
            blk = format_matchup_legacy_block("Daniel Kruszewski", "Tommy Ehrlich", leg, po_h2h)
            self.assertIn("Daniel Kruszewski Legacy", blk)
            self.assertIn("Tommy Ehrlich Legacy", blk)
            self.assertIn("LIVE CONTENDER LEGACY", md)
            self.assertIn("Eliminated / Longshots", md)

    def test_trailing_contraction_guard_and_previous_episode_memory(self):
        from FantasyRecap.gemini_podcast_generator import (
            apply_phonetics,
            build_previous_episodes_memory,
        )

        # 1. Clause-ending "we are" / "he is" MUST NOT become awkward "we're." / "he's."
        self.assertEqual(apply_phonetics("Here we are, buddy."), "Here we are, buddy.")
        self.assertEqual(apply_phonetics("People forget how consistent he is."), "People forget how consistent he is.")
        self.assertEqual(apply_phonetics("We are live right now and he is rolling."), "We're live right now and he's rolling.")

        # 2. Previous-episode memory pulls bold picks & already-aired historical facts cleanly
        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            (td / "gemini_script_week_11_2026_deep.txt").write_text(
                "Chris: In fourteen seasons in the BFL, Ray has never finished dead last.\n"
                "Dave: And Tommy has 112 career wins and 7 division titles without a single championship banner.\n"
                "Chris: Alright, bold picks for Week 12! Who do you have in Tommy versus Dan?\n"
                "Dave: Give me Dan! And my Upset of the Week is Ray shocking AMO.\n"
                "Chris: Good luck on the waiver wire, BFL!\n",
                encoding="utf-8",
            )
            mem = build_previous_episodes_memory(2026, 12, output_dir=td, lookback=2)
            self.assertIn("EPISODIC CONTINUITY & ANTI-REPETITION MEMORY", mem)
            self.assertIn("Upset of the Week is Ray shocking AMO", mem)
            self.assertIn("never finished dead last", mem)
            self.assertIn("112 career wins", mem)
            # Week 1 returns empty cleanly
            self.assertEqual(build_previous_episodes_memory(2026, 1, output_dir=td), "")

    def test_acquisition_provenance_h2h_first_year_already_eliminated_and_trade_controversy(self):
        from FantasyRecap.generate_notebook_payload import (
            _format_acquisition_provenance,
            build_completed_matchup_h2h_tidbit,
            classify_bfl_clinch_status,
        )
        from FantasyRecap.press_conference_manager import extract_trade_desk_discord_chatter

        # 1. Acquisition provenance: Drafted vs. Traded vs. Waiver/FA
        drafted_ctx = {
            "owner_team_id": 1, "owner_name": "Tommy Ehrlich",
            "drafted_by_team_id": 1, "drafted_by_owner": "Tommy Ehrlich",
            "acquisition_type": "DRAFT", "draft_pick": 42, "draft_round": 3, "pos_draft_rank": 22,
        }
        self.assertIn("Drafted by Tommy Ehrlich at BFL Pick #42", _format_acquisition_provenance(drafted_ctx, "RB"))

        traded_ctx = {
            "owner_team_id": 2, "owner_name": "Daniel Kruszewski",
            "drafted_by_team_id": 7, "drafted_by_owner": "Abe Thomas",
            "acquisition_type": "TRADE", "draft_pick": 14, "draft_round": 1, "pos_draft_rank": 1,
            "acquired_via_trade_week": 13, "acquired_from_owner": "Abe Thomas",
        }
        tr_lbl = _format_acquisition_provenance(traded_ctx, "QB")
        self.assertIn("Acquired via Wk 13 TRADE from Abe Thomas", tr_lbl)
        self.assertIn("by Abe Thomas", tr_lbl)

        waiver_ctx = {
            "owner_team_id": 1, "owner_name": "Tommy Ehrlich",
            "drafted_by_team_id": 5, "drafted_by_owner": "Nick Christus",
            "acquisition_type": "ADD", "draft_pick": 215, "draft_round": 14, "pos_draft_rank": 26,
        }
        wv_lbl = _format_acquisition_provenance(waiver_ctx, "QB")
        self.assertIn("Waiver/FA Pickup", wv_lbl)
        self.assertIn("NOT drafted by Tommy Ehrlich", wv_lbl)

        # 2. H2H first-meeting year (NEVER hardcoded "since 2008" for a 2026 rookie!)
        h2h = {
            tuple(sorted(["Nael Ahmed", "Nitesh Patel"])): [
                {"year": 2026, "week": 6, "winner": "Nitesh Patel", "margin": 5.5, "score_a": 100.0, "score_b": 94.5},
                {"year": 2026, "week": 12, "winner": "Nael Ahmed", "margin": 22.3, "score_a": 105.5, "score_b": 83.2},
            ]
        }
        h2h_txt = build_completed_matchup_h2h_tidbit("Nael Ahmed", "Nitesh Patel", h2h, 2026, 12)
        self.assertIn("first met in 2026", h2h_txt)
        self.assertNotIn("since 2008", h2h_txt)

        # 3. Already-eliminated vs. Newly eliminated this week
        self.assertIn("ALREADY ELIMINATED", classify_bfl_clinch_status(12, 16, {"playoff_pct": 0.0}, entering_po_pct=0.0))
        self.assertIn("NEWLY ELIMINATED", classify_bfl_clinch_status(12, 13, {"playoff_pct": 0.0}, entering_po_pct=12.4))

        # 4. Trade controversy chatter extraction moves trade complaints into Act 1 and out of Act 2
        from datetime import datetime
        dt0 = datetime(2026, 12, 2, 15, 0)
        chatter = [
            {"speaker": "Adam Olen", "text": "This gotta be collusion", "channel_name": "#trash-talk", "dt_ct": dt0},
            {"speaker": "Saagar Gupta", "text": "Where is the trade commission on this trade", "channel_name": "#trash-talk", "dt_ct": dt0},
            {"speaker": "Nick Christus", "text": "TLaw is so ass", "channel_name": "#trash-talk", "dt_ct": dt0},
        ]
        recent_trades = [{"owner_a": "Abe Thomas", "owner_b": "Daniel Kruszewski", "a_sends": [{"name": "Josh Allen"}], "b_sends": [{"name": "Josh Jacobs"}]}]
        t_msgs, m_msgs = extract_trade_desk_discord_chatter(chatter, recent_trades)
        self.assertEqual(len(t_msgs), 2)
        self.assertEqual(len(m_msgs), 1)
        self.assertEqual(m_msgs[0]["text"], "TLaw is so ass")

        # 5. Game bumper asset exists & packages cleanly
        assets = get_packaging_assets()
        self.assertIn("game_bumper", assets)
        self.assertTrue(assets["game_bumper"].exists())

    def test_live_desk_cold_start_preseed_and_ops_cooldown(self):
        from unittest.mock import patch
        from FantasyRecap.core.ops import _ops_cooldown_allows
        from FantasyRecap import live_game_desk_daemon as lgd

        # 1. Verify cold-start first tick of run_live_desk_tick (no prior state file!) handles tuple NUCLEAR_THRESHOLDS cleanly
        fake_raw = {
            "teams": [
                {
                    "id": 1, "abbrev": "A", "name": "Team A", "owners": ["u1"],
                    "roster": {"entries": [{"lineupSlotId": 2, "playerPoolEntry": {"player": {"id": 100, "fullName": "Star RB", "defaultPositionId": 2, "proTeamId": 1, "injuryStatus": "ACTIVE", "stats": [{"statSourceId": 0, "scoringPeriodId": 13, "seasonId": 2026, "appliedTotal": 32.5}, {"statSourceId": 1, "scoringPeriodId": 13, "seasonId": 2026, "appliedTotal": 16.0}]}}}]},
                },
                {
                    "id": 2, "abbrev": "B", "name": "Team B", "owners": ["u2"],
                    "roster": {"entries": []},
                },
            ],
            "members": [{"id": "u1", "firstName": "Alex", "lastName": "Kite"}, {"id": "u2", "firstName": "Nick", "lastName": "Christus"}],
            "schedule": [
                {"id": 99, "matchupPeriodId": 13, "away": {"teamId": 1, "totalPoints": 32.5, "rosterForCurrentScoringPeriod": {"entries": [{"lineupSlotId": 2, "playerPoolEntry": {"appliedStatTotal": 32.5, "player": {"id": 100, "fullName": "Star RB", "defaultPositionId": 2, "proTeamId": 1, "injuryStatus": "ACTIVE", "stats": [{"statSourceId": 0, "scoringPeriodId": 13, "seasonId": 2026, "appliedTotal": 32.5}, {"statSourceId": 1, "scoringPeriodId": 13, "seasonId": 2026, "appliedTotal": 16.0}]}}}]}}, "home": {"teamId": 2, "totalPoints": 0.0, "rosterForCurrentScoringPeriod": {"entries": []}}},
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            tmp_state = Path(td)
            with (
                patch.object(lgd, "STATE_DIR", tmp_state),
                patch.object(lgd, "fetch_espn_week_data", return_value=fake_raw),
                patch.object(lgd, "fetch_nfl_scoreboard", return_value={"events": []}),
                patch.object(lgd, "fetch_pro_team_schedules", return_value={}),
                patch.object(lgd, "post_live_desk_embed", return_value=None),
            ):
                n = lgd.run_live_desk_tick(2026, 13)
                self.assertEqual(n, 1)
                saved = json.loads((tmp_state / "state_2026_week_13.json").read_text(encoding="utf-8"))
                self.assertIn("Star RB", saved["99"]["nuclear_alerted"])

            # 2. Verify ops alert cooldown allows first alert, blocks immediate duplicate, allows cooldown_sec=0
            cd_file = tmp_state / "cd.json"
            self.assertTrue(_ops_cooldown_allows("ESPN 403", 3600, cd_file))
            self.assertFalse(_ops_cooldown_allows("ESPN 403", 3600, cd_file))
            self.assertTrue(_ops_cooldown_allows("ESPN 403", 0, cd_file))

    def test_live_desk_dst_kickoff_race_micro_lead_changes_and_playoff_relevance(self):
        from unittest.mock import patch
        from FantasyRecap import live_game_desk_daemon as lgd
        from FantasyRecap.live_win_probability_monitor import calculate_matchup_win_probability

        # 1. Win probability MUST NOT spike when ESPN Fantasy credits D/ST +10.0 while status is still PRE
        pre_away = [{"name": "Bills D/ST", "pos_id": 16, "baseline_proj": 7.5, "current_score": 0.0, "game_status": "PRE", "pct_remaining": 1.0}]
        pre_home = [{"name": "Star WR", "pos_id": 3, "baseline_proj": 12.0, "current_score": 10.0, "game_status": "FINAL", "pct_remaining": 0.0}]
        p0_a, _, exp0_a, _ = calculate_matchup_win_probability(pre_away, pre_home, 0.0, 10.0)
        race_away = [{"name": "Bills D/ST", "pos_id": 16, "baseline_proj": 7.5, "current_score": 10.0, "game_status": "PRE", "pct_remaining": 1.0}]
        p1_a, _, exp1_a, _ = calculate_matchup_win_probability(race_away, pre_home, 10.0, 10.0)
        self.assertAlmostEqual(exp0_a, exp1_a, places=2)
        self.assertAlmostEqual(p0_a, p1_a, places=4)

        # 2. D/ST 0.0 -> 10.0 when scoreboard ALREADY flipped IN_PROGRESS (0.98 rem) is still detected as kickoff bonus
        prev_m = {
            "away_owner": "Alex", "home_owner": "Shawn",
            "away_starters": [{"name": "Bills D/ST", "pos_id": 16, "pos": "D/ST", "current_score": 0.0, "game_status": "IN_PROGRESS", "pct_remaining": 0.99}],
            "home_starters": [],
        }
        curr_m = {
            "away_owner": "Alex", "home_owner": "Shawn",
            "away_starters": [{"name": "Bills D/ST", "pos_id": 16, "pos": "D/ST", "current_score": 10.0, "game_status": "IN_PROGRESS", "pct_remaining": 0.97}],
            "home_starters": [],
        }
        cush = lgd._dst_kickoff_cushion_jump(prev_m, curr_m)
        self.assertEqual(cush["away"], 10.0)
        cat, delta = lgd._find_swing_catalyst_player(prev_m, curr_m, min_delta=0.5, target_side="AWAY")
        self.assertEqual(cat, "")
        self.assertEqual(delta, 0.0)

        # 3. Playoff & Losers Bracket Championship relevance (Week 16 & Week 17)
        wk16_raw = {
            "schedule": [
                {"id": 122, "matchupPeriodId": 16, "playoffTierType": "WINNERS_BRACKET", "away": {"teamId": 1, "totalPoints": 100.0}, "home": {"teamId": 2, "totalPoints": 90.0}},
                {"id": 123, "matchupPeriodId": 16, "playoffTierType": "WINNERS_BRACKET", "away": {"teamId": 3, "totalPoints": 80.0}, "home": {"teamId": 4, "totalPoints": 110.0}},
                {"id": 124, "matchupPeriodId": 16, "playoffTierType": "WINNERS_CONSOLATION_LADDER", "away": {"teamId": 5, "totalPoints": 70.0}, "home": {"teamId": 6, "totalPoints": 75.0}},
                {"id": 126, "matchupPeriodId": 16, "playoffTierType": "LOSERS_CONSOLATION_LADDER", "away": {"teamId": 8, "totalPoints": 88.0}, "home": {"teamId": 10, "totalPoints": 94.0}},
                {"id": 127, "matchupPeriodId": 16, "playoffTierType": "LOSERS_CONSOLATION_LADDER", "away": {"teamId": 9, "totalPoints": 78.0}, "home": {"teamId": 12, "totalPoints": 63.0}},
                {"id": 128, "matchupPeriodId": 16, "playoffTierType": "LOSERS_CONSOLATION_LADDER", "away": {"teamId": 11, "totalPoints": 92.0}, "home": {"teamId": 14, "totalPoints": 100.0}},
                {"id": 129, "matchupPeriodId": 16, "playoffTierType": "LOSERS_CONSOLATION_LADDER", "away": {"teamId": 13, "totalPoints": 98.0}, "home": {"teamId": 16, "totalPoints": 106.0}},
                # Week 17 games
                {"id": 131, "matchupPeriodId": 17, "playoffTierType": "WINNERS_BRACKET", "away": {"teamId": 1}, "home": {"teamId": 4}},
                {"id": 132, "matchupPeriodId": 17, "playoffTierType": "WINNERS_CONSOLATION_LADDER", "away": {"teamId": 2}, "home": {"teamId": 3}},
                {"id": 133, "matchupPeriodId": 17, "playoffTierType": "WINNERS_CONSOLATION_LADDER", "away": {"teamId": 5}, "home": {"teamId": 6}},
                {"id": 135, "matchupPeriodId": 17, "playoffTierType": "LOSERS_CONSOLATION_LADDER", "away": {"teamId": 9}, "home": {"teamId": 10}},
                {"id": 136, "matchupPeriodId": 17, "playoffTierType": "LOSERS_CONSOLATION_LADDER", "away": {"teamId": 8}, "home": {"teamId": 14}},
                {"id": 137, "matchupPeriodId": 17, "playoffTierType": "LOSERS_CONSOLATION_LADDER", "away": {"teamId": 11}, "home": {"teamId": 12}},
            ]
        }
        rel16 = lgd.compute_matchup_alert_relevance(wk16_raw, 16, 2026)
        self.assertTrue(rel16["122"][0])   # Winners Semifinal
        self.assertFalse(rel16["124"][0])  # 5th-place consolation
        self.assertTrue(rel16["126"][0])   # Losers Semifinal #1
        self.assertTrue(rel16["127"][0])   # Losers Semifinal #2
        self.assertFalse(rel16["128"][0])  # Bottom Losers placement
        self.assertFalse(rel16["129"][0])  # Bottom Losers placement

        rel17 = lgd.compute_matchup_alert_relevance(wk16_raw, 17, 2026)
        self.assertTrue(rel17["131"][0])   # Super Bowl Championship
        self.assertTrue(rel17["132"][0])   # 3rd-Place Cash Payout (Wk16 WB losers 2 & 3)
        self.assertFalse(rel17["133"][0])  # 5th-Place meaningless game
        self.assertTrue(rel17["135"][0])   # Losers Bracket Championship (#1 draft choice)
        self.assertFalse(rel17["136"][0])  # 10th-place game
        self.assertFalse(rel17["137"][0])  # 12th-place game

        # 4. End-to-end tick: micro 0.4-pt lead flip suppressed; real TD lead flip fires; rapid repeat suppressed
        def _make_raw(a_pts, h_pts, dst_pts=0.0):
            return {
                "teams": [
                    {"id": 1, "abbrev": "A", "name": "Team A", "owners": ["u1"]},
                    {"id": 2, "abbrev": "B", "name": "Team B", "owners": ["u2"]},
                ],
                "members": [{"id": "u1", "firstName": "Alex", "lastName": "Kite"}, {"id": "u2", "firstName": "Nick", "lastName": "Christus"}],
                "schedule": [{
                    "id": 99, "matchupPeriodId": 13,
                    "away": {"teamId": 1, "totalPoints": a_pts + dst_pts, "rosterForCurrentScoringPeriod": {"entries": [
                        {"lineupSlotId": 2, "playerPoolEntry": {"appliedStatTotal": a_pts, "player": {"id": 100, "fullName": "Star RB", "defaultPositionId": 2, "proTeamId": 1, "injuryStatus": "ACTIVE", "stats": [{"statSourceId": 1, "scoringPeriodId": 13, "seasonId": 2026, "appliedTotal": 16.0}]}}},
                        {"lineupSlotId": 16, "playerPoolEntry": {"appliedStatTotal": dst_pts, "player": {"id": 101, "fullName": "Bills D/ST", "defaultPositionId": 16, "proTeamId": 2, "injuryStatus": "ACTIVE", "stats": [{"statSourceId": 1, "scoringPeriodId": 13, "seasonId": 2026, "appliedTotal": 7.5}]}}},
                    ]}},
                    "home": {"teamId": 2, "totalPoints": h_pts, "rosterForCurrentScoringPeriod": {"entries": [
                        {"lineupSlotId": 2, "playerPoolEntry": {"appliedStatTotal": h_pts, "player": {"id": 200, "fullName": "Home RB", "defaultPositionId": 2, "proTeamId": 3, "injuryStatus": "ACTIVE", "stats": [{"statSourceId": 1, "scoringPeriodId": 13, "seasonId": 2026, "appliedTotal": 16.0}]}}},
                    ]}},
                }],
            }

        posted = []
        with tempfile.TemporaryDirectory() as td:
            tmp_state = Path(td)
            with (
                patch.object(lgd, "STATE_DIR", tmp_state),
                patch.object(lgd, "fetch_nfl_scoreboard", return_value={"events": []}),
                patch.object(lgd, "fetch_pro_team_schedules", return_value={}),
                patch.object(lgd, "post_live_desk_embed", side_effect=lambda **kw: posted.append(kw)),
            ):
                # Tick 1 (baseline): Home leads 50.0 to 49.5
                with patch.object(lgd, "fetch_espn_week_data", return_value=_make_raw(49.5, 50.0, 0.0)):
                    lgd.run_live_desk_tick(2026, 13)
                # Tick 2 (micro +0.9 pt flip -> 50.4 vs 50.0, margin 0.4): MUST BE SUPPRESSED
                with patch.object(lgd, "fetch_espn_week_data", return_value=_make_raw(50.4, 50.0, 0.0)):
                    lgd.run_live_desk_tick(2026, 13)
                self.assertEqual(len(posted), 0)
                # Tick 3 (real +6.5 pt TD by Home -> 50.4 vs 56.5, margin 6.1): MUST FIRE
                with patch.object(lgd, "fetch_espn_week_data", return_value=_make_raw(50.4, 56.5, 0.0)):
                    lgd.run_live_desk_tick(2026, 13)
                self.assertEqual(len(posted), 1)
                # Tick 4 (immediate back-to-back TD by Away 60s later -> 59.4 vs 56.5): SUPPRESSED BY 15-MIN COOLDOWN
                with patch.object(lgd, "fetch_espn_week_data", return_value=_make_raw(59.4, 56.5, 0.0)):
                    lgd.run_live_desk_tick(2026, 13)
                self.assertEqual(len(posted), 1)
                # Tick 5 (D/ST +10.0 kickoff bonus flips lead after cooldown cleared): MUST BE SUPPRESSED
                st_file = tmp_state / "state_2026_week_13.json"
                st_data = json.loads(st_file.read_text(encoding="utf-8"))
                st_data["99"]["last_lead_alert_time"] = 0
                st_data["99"]["last_alert_time"] = 0
                st_data["99"]["leader"] = "Team B"
                st_data["99"]["away_score"] = 59.4
                st_data["99"]["home_score"] = 62.0
                st_file.write_text(json.dumps(st_data), encoding="utf-8")
                with patch.object(lgd, "fetch_espn_week_data", return_value=_make_raw(59.4, 62.0, 10.0)):
                    lgd.run_live_desk_tick(2026, 13)
                self.assertEqual(len(posted), 1)

    def test_podcast_pre_tts_audit_gate_disjoint_act1_and_discord_meta_filter(self):
        from FantasyRecap.gemini_podcast_generator import (
            _split_act1_for_two_parts,
            audit_podcast_segments,
        )
        from FantasyRecap.press_conference_manager import attribute_discord_chatter_to_matchups

        # 1. Disjoint Act 1 split puts deals 1-2 in Part 1 (NO controversy) and deals 3-4 + controversy in Part 2
        sample_act1 = (
            "## 🔄 ACT 1: TRADE DEADLINE FRENZY\n"
            "**📊 Exact Trade Tally:** Samran (3)\n\n"
            "#### 🔄 Trade (Week 13): A <---> B\n- **A acquired:** Player One (WR) (from B)\n\n"
            "#### 🔄 Trade (Week 13): C <---> D\n- **C acquired:** Player Two (RB) (from D)\n\n"
            "#### 🔄 Trade (Week 13): E <---> F\n- **E acquired:** Kenneth Walker III (RB) (from F)\n\n"
            "#### 🔄 Trade (Week 13): G <---> H\n- **G acquired:** Josh Allen (QB) (from H)\n\n"
            "### 🔥 DISCORD TRADE DESK CONTROVERSY:\n- ChatGPT roast goes here\n"
        )
        p1, p2 = _split_act1_for_two_parts(sample_act1)
        self.assertEqual(p1.count("#### 🔄 Trade"), 2)
        self.assertEqual(p2.count("#### 🔄 Trade"), 2)
        self.assertNotIn("DISCORD TRADE DESK", p1)
        self.assertIn("DISCORD TRADE DESK", p2)

        # 2. Pre-TTS audit gate catches Trade-vs-Waiver contradiction, Veteran-called-Rookie, Act 1 dupe, and truncated outro
        sample_payload = (
            sample_act1
            + "\n## 🏟️ ACT 2\n"
            + "- Caleb Williams (CHI) [3rd-Year Player (Drafted 2024)] [QB15 Overall]\n"
        )
        shared_phrase = "charitable donation disguised as roster management and self checkout machine"
        bad_segs = [
            ("seg01a_intro_trades_pt1", f"Chris: {shared_phrase} for sure.\nDave: Truly {shared_phrase}."),
            ("seg01b_intro_trades_pt2", f"Chris: {shared_phrase} again.\nDave: Yes {shared_phrase}."),
            ("seg03_matchup_01", "Chris: Remember Shawn cut bait on Kenneth Walker and Samran scooped him off waivers.\nDave: And Caleb Williams is a rookie quarterback playing in the rain."),
            ("seg12_week_preview_outro", "Chris: Short truncated segment.\nDave: Cut off mid-thought."),
        ]
        issues = audit_podcast_segments(bad_segs, sample_payload)
        self.assertIn("seg01b_intro_trades_pt2", issues)
        self.assertIn("seg03_matchup_01", issues)
        self.assertTrue(any("TRADE vs WAIVER" in e for e in issues["seg03_matchup_01"]))
        self.assertTrue(any("PLAYER TENURE" in e for e in issues["seg03_matchup_01"]))
        self.assertIn("seg12_week_preview_outro", issues)
        self.assertTrue(any("TRUNCATED OUTRO" in e for e in issues["seg12_week_preview_outro"]))

        # 3. Bot/feature meta-feedback ("turn off alerts") is NEVER attributed to a manager's matchup
        meta_msgs = [{
            "id": "m1", "speaker": "Saagar Gupta", "author": "Saagar Gupta",
            "text": "Can we turn off alerts for teams that aren't in the playoff hunt",
            "channel_name": "#trash-talk", "mentioned_owners": [], "reply_to_owner": None,
        }]
        matchups_stub = [{"winner": {"id": 1, "owner": "Saagar Gupta"}, "loser": {"id": 2, "owner": "Blake Whitehouse"}}]
        attr = attribute_discord_chatter_to_matchups(meta_msgs, matchups_stub, {})
        self.assertEqual(sum(len(v) for v in attr.values()), 0)

    def test_three_layer_producer_gate_deterministic_repair_and_circuit_breaker(self):
        from unittest.mock import patch
        from FantasyRecap import gemini_podcast_generator as gpg

        payload = (
            "## 🔄 ACT 1: THIS WEEK'S TRANSACTIONS\nNo trades.\n\n"
            "## 🏈 ACT 2: MATCHUP-BY-MATCHUP DEEP DIVE\n\n"
            "### 🏟️ MATCHUP #1 OF 1: Adam Olen vs Shawn Ullenbrauck\n"
            "**Final Score:** 106.16 to 72.02 (Margin: 34.14)\n"
            "**🏆 Playoff Picture Impact:** **Daniel Kruszewski** moves to #8 (42.9% Playoff Odds, 0.0% #1 Bye)\n"
            "- **rej hoxha Legacy:** ALREADY ELIMINATED BEFORE WEEK 13 (entered at 0.0% PO odds)\n\n"
            "## 🏆 ACT 3: STANDINGS\nStandings here.\n"
        )
        # 1. Layer 1 new checks catch impossible single-game stat, 0% bye claim, already-elim claim, and score typo
        bad_l1 = [
            (
                "seg03_matchup_01",
                "Chris: Adam crushed Thor 106.16 to 70.02 and Bucky Irving had 1,100 rushing yards on Sunday.\n"
                "Dave: Meanwhile Daniel controls his own destiny for a first-round bye, and Ray was eliminated this week!\n",
            ),
            (
                "seg12_week_preview_outro",
                "Chris: " + ("great playoff preview banter " * 80) + "\nDave: Good luck on the waiver wire, BFL!",
            ),
        ]
        issues = gpg.audit_podcast_segments(bad_l1, payload)
        m_errs = issues.get("seg03_matchup_01", [])
        self.assertTrue(any("IMPOSSIBLE SINGLE-GAME STAT" in e for e in m_errs))
        self.assertTrue(any("BYE ODDS" in e for e in m_errs))
        self.assertTrue(any("ELIMINATION TIMING" in e for e in m_errs))
        self.assertTrue(any("SCORE TYPO" in e for e in m_errs))

        # Season-qualified yardage MUST NOT false-positive
        ok_season = [
            ("seg03_matchup_01", "Chris: Bucky Irving crossed 1,100 rushing yards on the season in a 106.16 to 72.02 win."),
            ("seg12_week_preview_outro", "Chris: " + ("clean preview " * 140) + "\nDave: Good luck on the waiver wire, BFL!"),
        ]
        self.assertEqual(gpg.audit_podcast_segments(ok_season, payload), {})

        # 2. Layer 2 + Layer 3 Auto-Repair PASS path (1 critical issue caught -> repaired -> PASS + report saved)
        repaired_seg_text = (
            "Chris: " + ("clean verified football recap " * 40) + "\n"
            "Dave: " + ("accurate stats and standings analysis " * 40) + " Good luck on the waiver wire, BFL!"
        )
        critic_fail_json = json.dumps({
            "pass": False,
            "summary": "Found one quote misattribution in seg03_matchup_01.",
            "issues": [{
                "segment": "seg03_matchup_01",
                "severity": "critical",
                "category": "quote_context",
                "quote": "Saagar begged Nick for a win",
                "fact_error": "Saagar's message was about the Trade Commission.",
                "fix": "Remove the false claim.",
            }],
        })
        critic_pass_json = json.dumps({"pass": True, "summary": "All facts verified.", "issues": []})

        with tempfile.TemporaryDirectory() as td:
            rpt = Path(td) / "audit_report_pass.md"
            calls = [critic_fail_json, repaired_seg_text, critic_pass_json]
            with patch.object(gpg, "_call_gemini", side_effect=calls):
                out_segs, meta = gpg.run_pre_tts_producer_gate(
                    ok_season,
                    payload,
                    2026,
                    13,
                    api_key="test-key",
                    report_path=rpt,
                    max_repair_rounds=2,
                    enable_llm_critic=True,
                    strict_block=True,
                )
            self.assertTrue(meta["passed"])
            self.assertEqual(meta["repair_rounds"], 1)
            self.assertTrue(rpt.exists())
            self.assertIn("PASS", rpt.read_text(encoding="utf-8"))
            self.assertIn("clean verified football recap", out_segs[0][1])

            # 3. Layer 3 Fail-Closed Circuit-Breaker: persistent critical issue halts BEFORE TTS & calls notify_ops
            rpt_block = Path(td) / "audit_report_blocked.md"
            with (
                patch.object(gpg, "_call_gemini", side_effect=[critic_fail_json, repaired_seg_text, critic_fail_json]),
                patch.object(gpg, "notify_ops") as mock_ops,
            ):
                with self.assertRaises(gpg.PodcastAuditBlockedError):
                    gpg.run_pre_tts_producer_gate(
                        ok_season,
                        payload,
                        2026,
                        13,
                        api_key="test-key",
                        report_path=rpt_block,
                        max_repair_rounds=1,
                        enable_llm_critic=True,
                        strict_block=True,
                    )
            mock_ops.assert_called_once()
            self.assertTrue(rpt_block.exists())
            self.assertIn("BLOCKED", rpt_block.read_text(encoding="utf-8"))

    def test_podcast_chapters_id3_embedding_show_notes_and_podcast2_rss(self):
        import shutil
        import subprocess
        from FantasyRecap.gemini_podcast_generator import (
            assemble_packaged_episode,
            build_chapter_title_for_segment,
            build_episode_show_notes,
        )
        from FantasyRecap.podcast_rss_builder import add_episode_to_rss

        sample_payload = (
            "**THIS WEEK'S PODCAST THEME:** The Penultimate Week.\n\n"
            "## 🔄 ACT 1: TRADE DEADLINE FRENZY\n"
            "#### 🔄 Trade (Week 13): A <---> B\n#### 🔄 Trade (Week 13): C <---> D\n"
            "#### 🔄 Trade (Week 13): E <---> F\n#### 🔄 Trade (Week 13): G <---> H\n\n"
            "## 🏈 ACT 2: MATCHUP-BY-MATCHUP DEEP DIVE\n"
            "### 🏟️ MATCHUP #1 OF 2: Samran Mirza vs rej hoxha\n**Final Score:** 96.94 to 93.10\n"
            "### 🏟️ MATCHUP #2 OF 2: Nick Christus vs Dino Davros\n**Final Score:** 81.26 to 68.82\n\n"
            "## 🏆 ACT 3: STANDINGS\n"
        )
        # 1. Chapter titles must be spoiler-free (owner names only, no scores)
        ch1 = build_chapter_title_for_segment("seg01a_intro_trades_pt1", sample_payload, 13)
        ch2 = build_chapter_title_for_segment("seg03_matchup_01", sample_payload, 13)
        self.assertIn("Trade Deadline Frenzy", ch1)
        self.assertEqual(ch2, "Samran Mirza vs. rej hoxha")
        self.assertNotIn("96.94", ch2)

        # 2. Embed real ID3v2 chapters & metadata into MP3 via assemble_packaged_episode + verify with ffprobe
        if shutil.which("ffmpeg") and shutil.which("ffprobe"):
            sr = 24000
            chunk_pcm = b"\x00\x00" * (sr * 2)  # 2 seconds of silence per chunk
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                mp3_out = td_p / "test_chapters.mp3"
                chapters_out = []
                assemble_packaged_episode(
                    [(chunk_pcm, sr), (chunk_pcm, sr)],
                    mp3_out,
                    enable_packaging=False,
                    pause_ms=200,
                    chapter_specs=[(0, ch1), (1, ch2)],
                    chapters_out=chapters_out,
                    id3_tags={"title": "Week 13 Test", "artist": "BFL Studio Desk"},
                )
                self.assertEqual(len(chapters_out), 2)
                self.assertEqual(chapters_out[0]["startTime"], 0.0)
                self.assertGreater(chapters_out[1]["startTime"], 1.5)

                pr = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_chapters", "-of", "json", str(mp3_out)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True,
                )
                probed_chs = json.loads(pr.stdout).get("chapters", [])
                self.assertEqual(len(probed_chs), 2)
                self.assertEqual(probed_chs[1]["tags"]["title"], "Samran Mirza vs. rej hoxha")

                # 3. Show notes + Podlove Simple Chapters + Podcasting 2.0 RSS tags
                sn = build_episode_show_notes(sample_payload, 2026, 13, chapters_out)
                self.assertIn("(00:00) Cold Open & Trade Deadline Frenzy", sn["plain_notes"])
                self.assertIn("(00:00) Cold Open &amp; Trade Deadline Frenzy", sn["html_notes"])
                self.assertNotIn("<strong>00:00</strong>", sn["html_notes"])
                self.assertLess(len(sn["discord_notes"]), 1400)

                rss_res = add_episode_to_rss(
                    season=2026,
                    week=13,
                    audio_path=str(mp3_out),
                    title="Week 13 Test",
                    notes=sn["plain_notes"],
                    notes_html=sn["html_notes"],
                    chapters=chapters_out,
                    transcript_text="Chris: Hello!\nDave: Let's go!",
                    episode_type="gemini",
                    base_url="https://example.com/pod",
                    rss_dir=td_p / "rss",
                )
                feed_xml = Path(rss_res["feed_path"]).read_text(encoding="utf-8")
                self.assertIn("psc:chapters", feed_xml)
                self.assertIn('start="00:00:00"', feed_xml)
                self.assertIn("podcast:chapters", feed_xml)
                self.assertIn("podcast:transcript", feed_xml)
                self.assertIn("content:encoded", feed_xml)
                self.assertIn("itunes:summary", feed_xml)
                # Confirm copied MP3 in rss/episodes preserved embedded ID3 chapters!
                pr2 = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_chapters", "-of", "json", rss_res["mp3_path"]],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True,
                )
                self.assertEqual(len(json.loads(pr2.stdout).get("chapters", [])), 2)


if __name__ == "__main__":
    unittest.main()
