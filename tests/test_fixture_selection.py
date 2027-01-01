import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from fetch_predictions import select_fixtures


def fixture(fid, league, country, kickoff, home=None):
    return {
        "fixture": {"id": fid, "date": kickoff, "status": {"short": "NS"}},
        "league": {"name": league, "country": country},
        "teams": {
            "home": {"name": home or f"Home {fid}"},
            "away": {"name": f"Away {fid}"},
        },
    }


class FixtureSelectionTests(unittest.TestCase):
    def test_prefers_major_competitions_over_earlier_minor_games(self):
        games = [
            fixture(1, "Regional Cup", "Unknown", "2027-01-02T09:00:00+02:00"),
            fixture(2, "Premier League", "England", "2027-01-02T20:00:00+02:00"),
            fixture(3, "UEFA Champions League", "World", "2027-01-02T21:00:00+02:00"),
        ]
        selected = select_fixtures(games, limit=2)
        self.assertEqual({g["fixture"]["id"] for g in selected}, {2, 3})

    def test_limits_initial_shortlist_to_three_per_league(self):
        games = [
            fixture(i, "Premier League", "England", f"2027-01-02T{10+i:02d}:00:00+02:00")
            for i in range(1, 7)
        ]
        games += [
            fixture(20+i, f"League {i}", f"Country {i}", f"2027-01-02T{15+i:02d}:00:00+02:00")
            for i in range(1, 4)
        ]
        selected = select_fixtures(games, limit=6)
        premier_count = sum(g["league"]["name"] == "Premier League" for g in selected)
        self.assertLessEqual(premier_count, 3)
        self.assertEqual(len(selected), 6)

    def test_fills_full_limit_when_only_one_league_is_available(self):
        games = [
            fixture(i, "Premier League", "England", f"2027-01-02T{(i % 12)+8:02d}:00:00+02:00")
            for i in range(1, 6)
        ]
        self.assertEqual(len(select_fixtures(games, limit=5)), 5)

    def test_returns_empty_for_non_positive_limit(self):
        self.assertEqual(select_fixtures([fixture(1, "Premier League", "England", "2027-01-02T20:00:00+02:00")], 0), [])


if __name__ == "__main__":
    unittest.main()
