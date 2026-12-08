"""
Unit tests for authoritative ESPN Activity 244 trade ingestion, multi-hop lineage,
point-in-time per-player status resolution, pre-trade roster surplus & high-leverage
bye-week motive analysis, and Pre-TTS active-player injury guardrails.
"""

import unittest

from FantasyRecap.generate_notebook_payload import (
    analyze_trade_strategic_motives,
    annotate_same_week_multi_hop_chains,
    format_in_depth_trade,
    parse_espn_activity_trades,
    resolve_point_in_time_player_status,
)
from FantasyRecap.gemini_podcast_generator import audit_podcast_segments


class TestAuthoritativeTradeIntelligence(unittest.TestCase):
    def test_parse_espn_activity_trades_and_multi_hop_chains(self):
        teams = {
            6: {"owner": "Shawn Lukose"},
            21: {"owner": "Blake Whitehouse"},
            38: {"owner": "Samran Mirza"},
            39: {"owner": "Nitesh Patel"},
        }
        week_end_ms = {12: 1796100000000, 13: 1796700000000}
        topics = [
            {
                "id": "t1",
                "date": 1796164543860,
                "messages": [
                    {"messageTypeId": 244, "from": 38, "to": 6, "targetId": 4430737},  # Kyren
                    {"messageTypeId": 244, "from": 38, "to": 6, "targetId": 4575131},  # JCM
                    {"messageTypeId": 244, "from": 6, "to": 38, "targetId": 4567048},  # Walker
                ],
            },
            {
                "id": "t2",
                "date": 1796312774573,
                "messages": [
                    {"messageTypeId": 244, "from": 6, "to": 21, "targetId": 4430737},  # Kyren hop 2
                    {"messageTypeId": 244, "from": 6, "to": 21, "targetId": 4575131},  # JCM hop 2
                    {"messageTypeId": 244, "from": 21, "to": 6, "targetId": 4702555},  # Coleman
                ],
            },
            {
                "id": "t3",
                "date": 1796356215383,
                "messages": [
                    {"messageTypeId": 244, "from": 21, "to": 39, "targetId": 4575131},  # JCM hop 3
                    {"messageTypeId": 244, "from": 39, "to": 21, "targetId": 4258173},  # Nico Collins
                ],
            },
        ]
        trades = parse_espn_activity_trades(topics, teams, week_end_ms=week_end_ms, fallback_week=13)
        self.assertEqual(len(trades), 3)
        # Ensure ZERO phantom Samran <-> Blake trade exists
        pairs = {(t["owner_a"], t["owner_b"]) for t in trades}
        self.assertNotIn(("Blake Whitehouse", "Samran Mirza"), pairs)
        self.assertNotIn(("Samran Mirza", "Blake Whitehouse"), pairs)

        names_by_id = {
            4430737: "Kyren Williams",
            4575131: "Jacory Croskey-Merritt",
            4567048: "Kenneth Walker III",
            4702555: "Jonah Coleman",
            4258173: "Nico Collins",
        }
        for tr in trades:
            for side in ("a_sends", "b_sends"):
                for p in tr[side]:
                    p["name"] = names_by_id[p["id"]]
        annotate_same_week_multi_hop_chains(trades)

        # Hop 2 on Kyren & JCM
        self.assertIn("multi_hop_notes", trades[1])
        joined_t2 = " ".join(trades[1]["multi_hop_notes"])
        self.assertIn("Kyren Williams", joined_t2)
        self.assertIn("Samran Mirza -> Shawn Lukose -> Blake Whitehouse", joined_t2)

        # Hop 3 on JCM
        self.assertIn("multi_hop_notes", trades[2])
        joined_t3 = " ".join(trades[2]["multi_hop_notes"])
        self.assertIn("Samran Mirza -> Shawn Lukose -> Blake Whitehouse -> Nitesh Patel", joined_t3)

    def test_point_in_time_player_status_resolution(self):
        # Bye week overrides ESPN's ACTIVE flag
        self.assertEqual(
            resolve_point_in_time_player_status(on_bye=True, wk_proj=0.0, wk_pts=None, raw_injury="ACTIVE"),
            "ON_BYE",
        )
        # Active healthy star with projection > 0 is ACTIVE even if prior slot was IR (e.g. Josh Jacobs returning)
        self.assertEqual(
            resolve_point_in_time_player_status(on_bye=False, wk_proj=12.25, wk_pts=9.2, raw_injury="ACTIVE", prev_slot=21),
            "ACTIVE",
        )
        # Throw-in on IR with 0 proj is IR
        self.assertEqual(
            resolve_point_in_time_player_status(on_bye=False, wk_proj=0.0, wk_pts=0.0, raw_injury="INJURY_RESERVE"),
            "IR",
        )
        # Questionable player with 0.0 proj is OUT/INACTIVE
        self.assertEqual(
            resolve_point_in_time_player_status(on_bye=False, wk_proj=0.0, wk_pts=0.0, raw_injury="QUESTIONABLE"),
            "OUT/INACTIVE",
        )

    def test_abe_dan_qb_surplus_never_calls_josh_allen_injured(self):
        teams = {20: {"owner": "Abe Thomas"}, 28: {"owner": "Daniel Kruszewski"}}
        trajectories = {
            20: {"overall_w": 3, "overall_l": 9, "pf_rank": 15},
            28: {"overall_w": 6, "overall_l": 6, "pf_rank": 7},
        }
        pctx = {
            3918298: {"name": "Josh Allen", "season_avg": 22.3, "pos_rank": 3},
            4880281: {"name": "Jordyn Tyson", "season_avg": 5.6, "pos_rank": 52},
            4371733: {"name": "Kenny Gainwell", "season_avg": 6.2, "pos_rank": 41},
            -16019: {"name": "Giants D/ST", "season_avg": 4.0, "pos_rank": 22},
            4047365: {"name": "Josh Jacobs", "season_avg": 11.9, "pos_rank": 28},
            4682648: {"name": "Malachi Fields", "season_avg": 6.7, "pos_rank": 47},
        }
        tr = {
            "week": 13,
            "timestamp_ct": "Tue Dec 1, 10:10 PM CT",
            "owner_a": "Abe Thomas",
            "owner_b": "Daniel Kruszewski",
            "a_sends": [
                {"id": 3918298, "name": "Josh Allen", "pos": "QB", "status_at_trade": "ACTIVE", "wk_proj": 20.8},
                {"id": 4880281, "name": "Jordyn Tyson", "pos": "WR", "status_at_trade": "ACTIVE", "wk_proj": 6.5},
                {"id": 4371733, "name": "Kenny Gainwell", "pos": "RB", "status_at_trade": "IR", "wk_proj": 0.0},
                {"id": -16019, "name": "Giants D/ST", "pos": "D/ST", "status_at_trade": "ACTIVE", "wk_proj": 3.4},
            ],
            "b_sends": [
                {"id": 4047365, "name": "Josh Jacobs", "pos": "RB", "status_at_trade": "ACTIVE", "wk_proj": 12.25},
                {"id": 4682648, "name": "Malachi Fields", "pos": "WR", "status_at_trade": "ACTIVE", "wk_proj": 8.54},
            ],
        }
        pre_a = {
            "qb_surplus_others": ["Caleb Williams (20.1 PPG)", "Anthony Richardson Sr. (14.8 PPG)"],
            "te_surplus_others": [],
            "qb_room_pre": ["Josh Allen", "Caleb Williams", "Anthony Richardson Sr."],
            "need_summary": "thin RB room pre-trade",
            "pos_snapshot": "QB: Josh Allen, Caleb Williams, Anthony Richardson Sr. | RB: Saquon Barkley, David Montgomery",
        }
        pre_b = {
            "qb_surplus_others": [],
            "te_surplus_others": [],
            "qb_room_pre": ["Kirk Cousins (13.1 PPG)", "Matthew Stafford (12.4 PPG)"],
            "need_summary": "",
            "pos_snapshot": "QB: Kirk Cousins, Matthew Stafford | RB: Rhamondre Stevenson, Tony Pollard, Josh Jacobs",
        }
        entering_po = {
            "Abe Thomas": {"playoff_pct": 0.0, "win_po_pct": 0.0, "loss_po_pct": 0.0, "leverage_swing": 0.0},
            "Daniel Kruszewski": {"playoff_pct": 23.5, "win_po_pct": 35.7, "loss_po_pct": 0.0, "leverage_swing": 35.7},
        }
        an = analyze_trade_strategic_motives(
            tr,
            teams=teams,
            trajectories=trajectories,
            entering_week=13,
            player_context=pctx,
            week_num=13,
            entering_playoff_odds=entering_po,
            pre_trade_ctx_a=pre_a,
            pre_trade_ctx_b=pre_b,
        )
        self.assertIn("Surplus", an["theme"])
        self.assertNotIn("Injured Playoff Stash", an["theme"])
        self.assertIn("Caleb Williams", an["owner_a_why"])
        self.assertIn("100% HEALTHY/ACTIVE", an["owner_a_why"])
        self.assertIn("Kenny Gainwell (IR)", an["owner_a_why"])
        self.assertIn("Kirk Cousins", an["owner_b_why"])

    def test_lukose_samran_high_leverage_bye_absorption(self):
        teams = {6: {"owner": "Shawn Lukose"}, 38: {"owner": "Samran Mirza"}}
        trajectories = {
            6: {"overall_w": 7, "overall_l": 5, "pf_rank": 1},
            38: {"overall_w": 9, "overall_l": 3, "pf_rank": 2},
        }
        pctx = {
            4567048: {"name": "Kenneth Walker III", "season_avg": 22.5, "pos_rank": 8},
            4429615: {"name": "Zay Flowers", "season_avg": 13.8, "pos_rank": 10},
            4871023: {"name": "Carnell Tate", "season_avg": 12.3, "pos_rank": 21},
            4430737: {"name": "Kyren Williams", "season_avg": 13.5, "pos_rank": 14},
            4575131: {"name": "Jacory Croskey-Merritt", "season_avg": 10.4, "pos_rank": 34},
        }
        tr = {
            "week": 13,
            "owner_a": "Shawn Lukose",
            "owner_b": "Samran Mirza",
            "a_sends": [
                {"id": 4567048, "name": "Kenneth Walker III", "pos": "RB", "status_at_trade": "ACTIVE", "wk_proj": 16.6},
                {"id": 4429615, "name": "Zay Flowers", "pos": "WR", "status_at_trade": "ON_BYE", "on_bye": True, "wk_proj": 0.0},
            ],
            "b_sends": [
                {"id": 4871023, "name": "Carnell Tate", "pos": "WR", "status_at_trade": "ACTIVE", "wk_proj": 10.3},
                {"id": 4430737, "name": "Kyren Williams", "pos": "RB", "status_at_trade": "ACTIVE", "wk_proj": 14.3},
                {"id": 4575131, "name": "Jacory Croskey-Merritt", "pos": "RB", "status_at_trade": "ACTIVE", "wk_proj": 11.9},
            ],
        }
        entering_po = {
            "Shawn Lukose": {"playoff_pct": 68.2, "win_po_pct": 98.3, "loss_po_pct": 30.9, "leverage_swing": 67.4},
            "Samran Mirza": {"playoff_pct": 100.0, "win_po_pct": 100.0, "loss_po_pct": 100.0, "leverage_swing": 0.0},
        }
        an = analyze_trade_strategic_motives(
            tr,
            teams=teams,
            trajectories=trajectories,
            entering_week=13,
            player_context=pctx,
            week_num=13,
            entering_playoff_odds=entering_po,
        )
        self.assertIn("High-Leverage", an["theme"])
        self.assertIn("Bye Absorption", an["theme"])
        self.assertIn("Zay Flowers", an["owner_a_why"])
        self.assertIn("67.4%", an["owner_a_why"])
        self.assertIn("100.0%", an["owner_b_why"])

        tr["analysis"] = an
        md = format_in_depth_trade(tr)
        self.assertIn("ON WK 13 BYE", md)
        self.assertIn("Immediate Week 13 Points Impact", md)

    def test_pre_tts_guard_catches_active_traded_player_called_injured(self):
        payload_md = """## 🔄 ACT 1: TRADE DEADLINE FRENZY
#### 🔄 Trade (Week 13, Tue Dec 1, 10:10 PM CT): Abe Thomas <---> Daniel Kruszewski [1-QB Surplus Cash-In]
- **Daniel Kruszewski acquired:** Josh Allen (QB — ACTIVE, Wk 13 Proj: 20.8), Kenny Gainwell (RB — IR, 0.0 proj) (from Abe Thomas)
## 🏈 ACT 2: WEEK 13 MATCHUPS
## 🏆 ACT 3: STANDINGS
"""
        bad_segs = [
            (
                "seg01b_intro_trades_pt2",
                "Chris: Abe ships an injured Josh Allen over to Dan, and Dan takes on the injury discount to stash Allen for December.\n"
                "Dave: See you next week on the Tuesday Morning Hangover! " + ("good stuff " * 130),
            )
        ]
        v_bad = audit_podcast_segments(bad_segs, payload_md)
        self.assertIn("seg01b_intro_trades_pt2", v_bad)
        self.assertTrue(any("POINT-IN-TIME TRADE STATUS" in e for e in v_bad["seg01b_intro_trades_pt2"]))

        good_segs = [
            (
                "seg01b_intro_trades_pt2",
                "Chris: Abe dealt a fully healthy Josh Allen from his three-QB surplus with Caleb Williams and Anthony Richardson to land Josh Jacobs.\n"
                "Dave: Exactly, Josh Allen wasn't injured at all — only throw-in Kenny Gainwell was on IR. See you next Tuesday on the Hangover! "
                + ("great breakdown " * 130),
            )
        ]
        v_good = audit_podcast_segments(good_segs, payload_md)
        self.assertFalse(any("POINT-IN-TIME TRADE STATUS" in e for e in v_good.get("seg01b_intro_trades_pt2", [])))


if __name__ == "__main__":
    unittest.main()
