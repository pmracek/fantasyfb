import sys
from datetime import date, datetime
from pathlib import Path
from unittest.mock import Mock, create_autospec
from zoneinfo import ZoneInfo

import pytest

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


def refresh_calls(monkeypatch, state, start_deployment="IN_PROGRESS", earlier_fails=False):
    """Run refresh_app against a mocked Databricks client and list the calls that matter."""
    sdk = pytest.importorskip("databricks.sdk")
    from databricks.sdk.errors import OperationFailed
    from databricks.sdk.service import apps as a

    def app(state, pending=None):
        return a.App(
            name="app", compute_status=a.ComputeStatus(state=a.ComputeState(state)),
            active_deployment=a.AppDeployment(source_code_path="/src"),
            pending_deployment=pending,
        )

    pending = a.AppDeployment(
        deployment_id="d1", status=a.AppDeploymentStatus(state=a.AppDeploymentState(start_deployment))
    )
    api = create_autospec(a.AppsAPI, instance=True)
    api.get.return_value = app(state)
    api.start.return_value.result.return_value = app("ACTIVE", pending)
    api.wait_get_app_active.return_value = app("ACTIVE", pending)
    if earlier_fails:
        api.wait_get_deployment_app_succeeded.side_effect = OperationFailed("bad deploy")
    monkeypatch.setattr(sdk, "WorkspaceClient", lambda: Mock(apps=api))
    pp.refresh_app("app")
    assert api.deploy.call_args.args[1].source_code_path == "/src"
    return [c[0] for c in api.method_calls if c[0] != "get"]


def test_stopped_app_waits_for_its_own_redeploy_before_deploying(monkeypatch):
    steps = ["start", "wait_get_deployment_app_succeeded", "deploy"]
    assert refresh_calls(monkeypatch, "STOPPED") == steps
    assert refresh_calls(monkeypatch, "STOPPED", earlier_fails=True) == steps
    assert refresh_calls(monkeypatch, "STOPPED", "SUCCEEDED") == ["start", "deploy"]


def test_running_or_starting_app_is_not_started_again(monkeypatch):
    assert refresh_calls(monkeypatch, "ACTIVE") == ["deploy"]
    assert refresh_calls(monkeypatch, "STARTING") == [
        "wait_get_app_active", "wait_get_deployment_app_succeeded", "deploy"]


def test_live_window_matches_poll_job():
    assert (pp.PREGAME_LEAD, pp.GAME_WINDOW) == (pe.PREGAME_LEAD, pe.GAME_WINDOW)
