from __future__ import annotations

import json
import tempfile
import shutil
import unittest
from datetime import datetime, timezone
from pathlib import Path

from dirtiq_model.card import build

NOW = datetime(2026, 11, 12, 15, 0, tzinfo=timezone.utc)  # 10 AM Eastern


def game(game_id, margin, spread, start="2026-11-13T00:00:00Z", aware=None, observed="2026-11-12T14:30:00Z", **extra):
    row = {"gameId": game_id, "home": "H" + game_id, "away": "A" + game_id, "startsAt": start,
           "projectedHomeMargin": margin, "marketHomeSpread": spread, "marketHomePrice": -110, "marketAwayPrice": -110,
           "stackedMarketHomeMargin": aware, "lineObservedAt": observed, "homeCoverProb": 0.6, "awayCoverProb": 0.4}
    row.update(extra)
    return row


def report(sport, games, threshold=3.0):
    return {"sport": sport, "label": sport.upper(), "generatedAt": "2026-11-12T14:35:00Z",
            "backtest": {"selectionThreshold": threshold, "seasons": [2019, 2025],
                         "selections": {"rule": "r", "n": 100, "wins": 49, "losses": 51, "roi": -0.06}},
            "upcoming": games}


class CardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sports = Path(self.tmp.name) / "sports"
        self.archive = Path(self.tmp.name) / "cards"
        self.sports.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, sport, games, threshold=3.0):
        (self.sports / ("%s.json" % sport)).write_text(json.dumps(report(sport, games, threshold)))

    def card(self, now=NOW, results=None):
        return build.build_card(now=now, sports_dir=self.sports, archive_dir=self.archive, results=results or {}, ledger_rows=[])

    def test_qualification_side_and_stake(self):
        self.write("nfl", [
            game("1", 2.0, -9.5, aware=10.0),   # model likes the away side by 7.5; market-aware model is on the home side
            game("2", 8.0, -3.5, aware=4.5),    # home by 4.5, market-aware agrees
            game("3", 4.0, -3.5),               # only 0.5 of disagreement
            game("4", 9.0, -3.5, start="2026-11-14T00:00:00Z"),   # tomorrow
            game("5", 9.0, -3.5, start="2026-11-12T15:10:00Z"),   # starts in ten minutes
            game("6", 9.0, -3.5, observed="2026-11-12T09:00:00Z"),  # six-hour-old line
            game("7", 9.0, None),               # no spread
            game("8", 16.0, -3.5, aware=4.5),   # 12.5 of disagreement: too wide to be anything but a rating error
        ])
        picks = {p["gameId"]: p for p in self.card()["picks"]}
        self.assertEqual(sorted(picks), ["1", "2"])
        self.assertEqual((picks["1"]["pick"], picks["1"]["line"], picks["1"]["stakeUnits"]), ("A1", 9.5, 0.0))
        self.assertEqual((picks["2"]["pick"], picks["2"]["line"], picks["2"]["stakeUnits"]), ("H2", -3.5, 0.0))
        self.assertEqual(picks["2"]["rank"], 1)
        self.assertEqual(picks["1"]["record"]["winRate"], 0.49)

    def test_all_sports_listed_but_unstaked_and_bulk_risk_zero(self):
        for sport in build.CARD_SPORTS:
            self.write(sport, [game("2", 8.0, -3.5, aware=4.5)])
        card = self.card()
        self.assertEqual(set(p["sport"] for p in card["picks"]), set(build.CARD_SPORTS))
        self.assertEqual(card["totalUnits"], 0)
        self.assertTrue(all(p["stakingStatus"] == "unstaked" for p in card["picks"]))

    def test_sport_off_the_card_is_not_listed_and_unstarted_locked_pick_is_removed(self):
        self.assertNotIn("ncaaf", build.CARD_SPORTS)
        self.assertIn("ncaaf", build.GRADED_SPORTS)
        self.write("ncaaf", [game("2", 8.0, -3.5, aware=4.5)])
        self.write("nfl", [game("3", 8.0, -3.5, aware=4.5)])
        self.assertEqual([p["sport"] for p in self.card()["picks"]], ["nfl"])
        # a college football pick locked earlier today: not started comes off, already started stays with its stake
        path = self.archive / "2026-11-12.json"
        card = json.loads(path.read_text())
        base = dict(card["picks"][0], sport="ncaaf", stakeUnits=0.5)
        card["picks"] += [dict(base, id="ncaaf:later", gameId="later", startsAt="2026-11-13T00:00:00Z"),
                          dict(base, id="ncaaf:started", gameId="started", startsAt="2026-11-12T14:00:00Z")]
        path.write_text(json.dumps(card))
        picks = {p["id"]: p for p in self.card()["picks"]}
        self.assertNotIn("ncaaf:later", picks)
        self.assertEqual(picks["ncaaf:started"]["stakeUnits"], 0.5)

    def test_caps(self):
        self.write("ncaab", [game(str(i), 7.0 + i * 0.5, -3.5, aware=5.0) for i in range(10)])
        self.write("nfl", [game("n%d" % i, 7.0 + i * 0.5, -3.5, aware=5.0) for i in range(10)])
        card = self.card()
        by_sport = {}
        for p in card["picks"]:
            by_sport[p["sport"]] = by_sport.get(p["sport"], 0) + 1
        self.assertLessEqual(max(by_sport.values()), build.MAX_PER_SPORT)
        self.assertLessEqual(card["totalUnits"], build.MAX_UNITS)
        self.assertLessEqual(len(card["picks"]), build.MAX_PICKS)

    def test_top_ten_basketball_then_top_ten_other_card_sports(self):
        for sport, prefix in (("nba", "nba"), ("ncaab", "college"), ("nfl", "football")):
            self.write(sport, [game("%s-%02d" % (prefix, i), 7.0 + i * 0.5, -3.5, aware=5.0) for i in range(12)])
        card = self.card()
        ranked = sorted(card["picks"], key=lambda p: p["rank"])
        basketball = [p for p in ranked if p["sport"] in build.BASKETBALL_SPORTS]
        other = [p for p in ranked if p["sport"] not in build.BASKETBALL_SPORTS]
        self.assertEqual((len(basketball), len(other), len(ranked)), (10, 10, 20))
        self.assertTrue(all(p["sport"] in build.BASKETBALL_SPORTS for p in ranked[:10]))
        self.assertTrue(all(p["sport"] not in build.BASKETBALL_SPORTS for p in ranked[10:]))

    def test_pick_is_locked_then_graded_at_its_line(self):
        self.write("nfl", [game("1", 8.0, -3.5, aware=4.5)])
        self.card()
        # The line moves to -7.5: the edge is gone, but the locked terms stay.
        self.write("nfl", [game("1", 8.0, -7.5, aware=7.6, observed="2026-11-12T15:30:00Z")])
        later = datetime(2026, 11, 12, 16, 0, tzinfo=timezone.utc)
        pick = self.card(now=later)["picks"][0]
        self.assertEqual((pick["line"], pick["status"], pick["current"]["line"]), (-3.5, "edge-gone", -7.5))
        self.assertEqual(pick["lockedAt"], "2026-11-12T15:00:00Z")
        # Next day: home wins by 5, covering -3.5 (it would not have covered -7.5).
        results = {"nfl:1": {"eventId": "nfl:1", "homeScore": 105, "awayScore": 100}}
        self.write("nfl", [])
        tomorrow = datetime(2026, 11, 13, 15, 0, tzinfo=timezone.utc)
        card = self.card(now=tomorrow, results=results)
        self.assertEqual(card["picks"], [])
        self.assertEqual((card["record"]["wins"], card["record"]["losses"], card["record"]["units"]), (1, 0, 0.0))
        graded = json.loads((self.archive / "2026-11-12.json").read_text())["picks"][0]
        self.assertEqual(graded["result"]["outcome"], "win")

    def test_real_archive_next_day_locked_lines_and_missing_results(self):
        fixtures = Path(__file__).parent / "fixtures" / "card"
        self.archive.mkdir()
        archive = self.archive / "2026-11-12.json"
        shutil.copy2(fixtures / archive.name, archive)
        original = json.loads(archive.read_text())
        # Deliberately make the latest quote a losing number; grading must use +9.5.
        original["picks"][0]["current"]["line"] = 8.5
        archive.write_text(json.dumps(original))
        results = json.loads((fixtures / "results.json").read_text())
        tomorrow = datetime(2026, 11, 13, 15, 0, tzinfo=timezone.utc)
        card = self.card(now=tomorrow, results=results)
        graded = json.loads(archive.read_text())["picks"]
        self.assertEqual([p.get("result", {}).get("outcome") for p in graded[:4]],
                         ["win", "loss", "loss", None])
        for before, after in zip(original["picks"], graded):
            for key in ("line", "price", "stakeUnits", "lockedAt"):
                self.assertEqual(before[key], after[key])
        # Null scores (postponed) and events missing entirely remain ungraded.
        self.assertTrue(all(not p.get("result") for p in graded[3:]))
        self.assertEqual((card["record"]["wins"], card["record"]["losses"]), (1, 2))
        self.assertEqual(card["record"]["staked"], sum(p["stakeUnits"] for p in graded[:3]))
        again = self.card(now=tomorrow, results=results)
        self.assertEqual(card["record"], again["record"])

    def test_push_and_away_loss(self):
        home_pick = {"id": "nfl:1", "side": "home", "line": -5.0, "price": -110, "stakeUnits": 1.0}
        away_pick = {"id": "nfl:2", "side": "away", "line": 4.5, "price": -110, "stakeUnits": 0.5}
        results = {"nfl:1": {"homeScore": 105, "awayScore": 100}, "nfl:2": {"homeScore": 105, "awayScore": 100}}
        build.grade(home_pick, results)
        build.grade(away_pick, results)
        self.assertEqual((home_pick["result"]["outcome"], home_pick["result"]["units"]), ("push", 0.0))
        self.assertEqual((away_pick["result"]["outcome"], away_pick["result"]["units"]), ("loss", -0.5))


if __name__ == "__main__":
    unittest.main()
