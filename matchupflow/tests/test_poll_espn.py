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


def _m(mid, tier, home, away, period=17):
    return {"id": mid, "matchupPeriodId": period, "playoffTierType": tier,
            "home": {"teamId": home, "totalPoints": 0.0}, "away": {"teamId": away, "totalPoints": 0.0}}


def _groups(rows):
    out = {}
    for r in rows:
        out.setdefault(r["group_id"], {"kind": r["kind"], "label": r["label"], "winners": r["winners"], "teams": []})
        out[r["group_id"]]["teams"].append(r["team_id"])
    return out


def test_build_groups_week1_is_all_play():
    data = {"schedule": [_m(1, "NONE", 1, 2, period=1), _m(2, "NONE", 3, 4, period=1)]}
    g = _groups(pe.build_groups(data, 1, 15, [1, 2, 3, 4]))
    assert g == {"allplay": {"kind": "allplay", "label": "Week 1 all-play: top 2 win", "winners": 2,
                             "teams": [1, 2, 3, 4]}}


def test_build_groups_regular_week_uses_espn_pairings():
    data = {"schedule": [_m(5, "NONE", 1, 2, period=8), _m(6, "NONE", 3, 4, period=8)]}
    g = _groups(pe.build_groups(data, 8, 15, [1, 2, 3, 4]))
    assert {k: v["teams"] for k, v in g.items()} == {"m5": [1, 2], "m6": [3, 4]}


def test_build_groups_playoff_round_one():
    sched = [_m(91, "WINNERS_BRACKET", 6, 11, 16), _m(92, "WINNERS_BRACKET", 8, 1, 16)] + [
        _m(93 + i, "LOSERS_CONSOLATION_LADDER", a, b, 16) for i, (a, b) in enumerate([(12, 9), (7, 5), (4, 3), (2, 10)])
    ]
    g = _groups(pe.build_groups({"schedule": sched}, 16, 15, list(range(1, 13))))
    assert g["m91"]["label"] == "Semifinal" and g["m92"]["label"] == "Semifinal"
    assert g["consolation"]["winners"] == 4 and g["consolation"]["teams"] == [2, 3, 4, 5, 7, 9, 10, 12]


def test_build_groups_championship_week_uses_last_weeks_consolation_scores():
    sched = [_m(97, "WINNERS_BRACKET", 1, 11), _m(98, "WINNERS_CONSOLATION_LADDER", 8, 6)] + [
        _m(99 + i, "LOSERS_CONSOLATION_LADDER", a, b) for i, (a, b) in enumerate([(9, 4), (2, 3), (5, 10), (7, 12)])
    ]
    # Real 2026 Week 16 consolation scores: 3, 2, 9 and 4 advanced.
    prev = {12: 108.6, 9: 121.9, 7: 90.4, 5: 87.7, 4: 114.0, 3: 142.3, 2: 138.5, 10: 87.8}
    g = _groups(pe.build_groups({"schedule": sched}, 17, 15, list(range(1, 13)), lambda: prev))
    assert g["m97"]["label"] == "Championship" and g["m97"]["teams"] == [1, 11]
    assert g["m98"]["label"] == "3rd place game"
    assert g["consolation"] == {"kind": "allplay", "label": "Consolation final: top score wins",
                                "winners": 1, "teams": [2, 3, 4, 9]}
    assert g["other"]["teams"] == [5, 7, 10, 12]


def test_parse_players_skips_bench_and_reads_actuals():
    entries = [player(1, 0, actual=20.5, projected=18.0), player(2, 20, actual=30.0)]
    for i, e in enumerate(entries):
        e["playerPoolEntry"]["player"].update({"id": 100 + i, "fullName": f"P{i}", "defaultPositionId": 1})
    data = {"schedule": [{"id": 1, "matchupPeriodId": 15, "home": {"teamId": 3, "rosterForCurrentScoringPeriod": {"entries": entries}}}]}
    rows = pe.parse_players(data, 2026, 15, 15, GAMES, NOW)
    assert len(rows) == 1
    r = rows[0]
    assert (r.player_id, r.position, r.points, r.projected, r.game_state) == (100, "QB", 20.5, 18.0, "final")
