import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "job"))

import plan_polling as pp  # noqa: E402
import poll_espn as pe  # noqa: E402

ET = ZoneInfo("America/New_York")
ALL_DAY = "0 0/5 6-21 ? * *"


def game(*et, tbd=False):
    return {"date": int(datetime(*et, tzinfo=ET).timestamp() * 1000), "startTimeTBD": tbd}


def test_thursday_night_only():
    # 8:15 PM ET kickoff: 5 PM to 9:59 PM Pacific, i.e. 8 PM to 12:59 AM Eastern.
    assert pp.plan([game(2026, 12, 31, 20, 15)], date(2026, 12, 31), ALL_DAY) == ("0 0/5 17-21 ? * *", False)


def test_sunday_covers_london_through_night_game():
    games = [game(2026, 10, 4, 9, 30), game(2026, 10, 4, 13, 0), game(2026, 10, 4, 20, 20)]
    assert pp.plan(games, date(2026, 10, 4), ALL_DAY) == ("0 0/5 6-14,17-21 ? * *", False)


def test_day_without_games_lines_up_the_next_game_day():
    games = [game(2026, 12, 31, 20, 15), game(2027, 1, 2, 16, 30)]
    assert pp.plan(games, date(2026, 12, 30), ALL_DAY) == ("0 0/5 17-21 31 12 ?", False)
    assert pp.plan(games, date(2027, 1, 1), ALL_DAY) == ("0 0/5 13-18 2 1 ?", False)


def test_no_games_coming_up_pauses():
    assert pp.plan([game(2026, 12, 31, 20, 15)], date(2027, 1, 5), ALL_DAY) == (ALL_DAY, True)


def test_unknown_schedule_or_kickoff_polls_all_day():
    assert pp.plan(None, date(2026, 12, 31), ALL_DAY) == (ALL_DAY, False)
    tbd = [game(2027, 1, 10, 3, 1, tbd=True)]
    assert pp.plan(tbd, date(2027, 1, 9), ALL_DAY) == (ALL_DAY, False)
    assert pp.plan(tbd, date(2027, 1, 10), ALL_DAY) == (ALL_DAY, False)
    # Days earlier, unknown times only claim their own date.
    assert pp.plan(tbd, date(2027, 1, 5), ALL_DAY) == ("0 0/5 6-21 9 1 ?", False)


def run_main(monkeypatch, day, games, store_fails=False):
    calls = []

    def store(*a):
        calls.append("store")
        if store_fails:
            raise RuntimeError("db down")

    monkeypatch.setattr(pp, "fetch_games", lambda season: games)
    monkeypatch.setattr(pp, "apply", lambda *a: calls.append("schedule"))
    monkeypatch.setattr(pp, "store_games", store)
    monkeypatch.setattr(pp, "refresh_app", lambda name: calls.append(name))
    try:
        pp.main(["--poll-job-id", "1", "--app-name", "app", "--date", day])
    except RuntimeError:
        calls.append("failed")
    return calls


def test_app_starts_only_on_game_days(monkeypatch):
    games = [game(2026, 12, 31, 20, 15)]
    assert run_main(monkeypatch, "2026-12-31", games) == ["schedule", "store", "app"]
    assert run_main(monkeypatch, "2026-12-30", games) == ["schedule", "store"]


def test_app_starts_even_if_the_database_fails(monkeypatch):
    games = [game(2026, 12, 31, 20, 15)]
    assert run_main(monkeypatch, "2026-12-31", games, True) == ["schedule", "store", "app", "failed"]


def test_live_window_matches_poll_job():
    assert (pp.PREGAME_LEAD, pp.GAME_WINDOW) == (pe.PREGAME_LEAD, pe.GAME_WINDOW)
