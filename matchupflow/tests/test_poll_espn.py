import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "job"))

import poll_espn as pe  # noqa: E402

NOW = datetime(2026, 12, 21, 2, 0, tzinfo=timezone.utc)


def game(start, official=False):
    return {"date": int(start.timestamp() * 1000), "statsOfficial": official}


def player(pro_team, slot, actual=None, projected=None, period=15):
    stats = []
    if actual is not None:
        stats.append({"scoringPeriodId": period, "statSourceId": 0, "appliedTotal": actual})
    if projected is not None:
        stats.append({"scoringPeriodId": period, "statSourceId": 1, "appliedTotal": projected})
    return {"lineupSlotId": slot, "playerPoolEntry": {"player": {"proTeamId": pro_team, "stats": stats}}}


GAMES = {
    1: game(NOW - timedelta(hours=6), official=True),  # final
    2: game(NOW - timedelta(hours=1)),  # live
    3: game(NOW + timedelta(hours=20)),  # Monday night
}


def test_game_state():
    assert pe.game_state(GAMES[1], NOW) == "final"
    assert pe.game_state(GAMES[2], NOW) == "live"
    assert pe.game_state(GAMES[3], NOW) == "pre"
    assert pe.game_state(None, NOW) == "none"


def test_any_game_active():
    assert pe.any_game_active(GAMES, NOW)
    assert not pe.any_game_active({1: GAMES[1], 3: GAMES[3]}, NOW)


def test_current_periods_maps_playoff_weeks():
    status = {
        "scoringPeriodId": 16,
        "status": {"currentMatchupPeriod": 15},
        "settings": {"scheduleSettings": {"matchupPeriods": {"15": [15, 16]}}},
    }
    assert pe.current_periods(status) == (15, 16)


def test_parse_matchups_live_fields_and_player_counts():
    data = {
        "schedule": [
            {
                "id": 85,
                "matchupPeriodId": 15,
                "home": {
                    "teamId": 3,
                    "totalPointsLive": 74.4,
                    "totalProjectedPointsLive": 108.55871844,
                    "totalProjectedPoints": 128.9,
                    "winProbability": 0.12,
                    "rosterForCurrentScoringPeriod": {
                        "entries": [player(1, 0), player(2, 2), player(3, 4), player(3, 20)]
                    },
                },
                "away": {
                    "teamId": 12,
                    "totalPoints": 0.0,
                    "rosterForCurrentScoringPeriod": {
                        "entries": [player(1, 0, actual=20.5), player(3, 2, projected=11.0)]
                    },
                },
            },
            {"id": 99, "matchupPeriodId": 14, "home": {"teamId": 1}, "away": {"teamId": 2}},
        ]
    }
    rows = pe.parse_matchups(data, 2026, 15, 15, GAMES, NOW)
    assert [r.team_id for r in rows] == [3, 12]
    home, away = rows
    assert home.points == 74.4 and home.projected_live == 108.56
    assert home.win_probability == 0.12 and home.opponent_team_id == 12
    # Bench player (slot 20) is ignored: one final, one live, one yet to play.
    assert (home.players_done, home.players_in_play, home.players_yet_to_play) == (1, 1, 1)
    # Without live totals: points fall back to totalPoints, projection to the starters.
    assert away.points == 0.0 and away.projected_live == 31.5


def test_default_season():
    assert pe.default_season(datetime(2027, 1, 10)) == 2026
    assert pe.default_season(datetime(2026, 9, 10)) == 2026
