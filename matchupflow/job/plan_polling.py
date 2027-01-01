"""Set today's polling hours from the NFL schedule.

Runs as a small Databricks job early each morning. It reads the season's kickoff times
from ESPN and updates the schedule of the polling job:
  - Games today: poll every 5 minutes, only in the hours when a game can be live.
  - No games today: line up the next game day by date, so polling still starts on time if
    that morning's run of this job fails. Pause only when no games are coming up.
  - Schedule unavailable, or a kickoff time still to be announced: poll all day, so a
    problem here costs a few idle runs instead of a missed game.

It also stores the season's kickoff times in matchupflow.nfl_games, which the app uses to
draw the whole week on its charts before the games are played. On game days it redeploys
the app: Databricks Free Edition stops an app 24 hours after its last start or deploy, so a
fresh one each morning lasts through the night game.

Hours are in Pacific time because no NFL game window crosses midnight there, so one cron
expression always covers a whole game day.

    python plan_polling.py --dry-run --date 2026-12-31
"""

from __future__ import annotations

import argparse
import logging
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("matchupflow.plan")

SCHEDULE_URL = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}"
PT = ZoneInfo("America/Los_Angeles")

# Same window poll_espn.py treats as live.
PREGAME_LEAD = timedelta(minutes=10)
GAME_WINDOW = timedelta(hours=4, minutes=30)
# How far ahead to look for the next game day.
LOOKAHEAD_DAYS = 14
# 9am to 1am Eastern, for an upcoming day whose kickoff times are still to be announced.
ALL_DAY_HOURS = list(range(6, 22))


def fetch_games(season: int, attempts: int = 3) -> list[dict]:
    """Every NFL game of the season, once each. The schedule needs no ESPN login."""
    for attempt in range(1, attempts + 1):
        try:
            r = requests.get(
                SCHEDULE_URL.format(season=season), params={"view": "proTeamSchedules_wl"}, timeout=30
            )
            r.raise_for_status()
            games = {
                g["id"]: g
                for team in r.json()["settings"]["proTeams"]
                for week in (team.get("proGamesByScoringPeriod") or {}).values()
                for g in week
            }
            if not games:
                raise ValueError("ESPN returned a schedule with no games")
            return list(games.values())
        except (requests.RequestException, ValueError, KeyError) as e:
            if attempt == attempts:
                raise
            log.warning("Could not read the NFL schedule (%s); retrying", e)
            time.sleep(5 * attempt)
    raise AssertionError("unreachable")


def polling_hours(games: list[dict], day: date) -> list[int] | None:
    """Pacific hours of `day` in which a game can be live. None: a kickoff is still TBD."""
    hours: set[int] = set()
    for g in games:
        start = datetime.fromtimestamp(g["date"] / 1000, tz=timezone.utc)
        if g.get("startTimeTBD"):
            # Placeholder times sit in the small hours, so allow for either date.
            if abs((start.astimezone(PT).date() - day).days) <= 1:
                return None
            continue
        t = (start - PREGAME_LEAD).astimezone(PT).replace(minute=0, second=0, microsecond=0)
        end = (start + GAME_WINDOW).astimezone(PT)
        while t <= end:
            if t.date() == day:
                hours.add(t.hour)
            t += timedelta(hours=1)
    return sorted(hours)


def cron_for(hours: list[int], on: date | None = None) -> str:
    """Every 5 minutes in the given hours, e.g. [17, 18, 19] -> '0 0/5 17-19 ? * *'.

    With `on`, only on that date: '0 0/5 17-19 31 12 ?'."""
    spans: list[list[int]] = []
    for h in hours:
        if spans and h == spans[-1][1] + 1:
            spans[-1][1] = h
        else:
            spans.append([h, h])
    text = ",".join(str(a) if a == b else f"{a}-{b}" for a, b in spans)
    return f"0 0/5 {text} {on.day} {on.month} ?" if on else f"0 0/5 {text} ? * *"


def plan(games: list[dict] | None, day: date, fallback_cron: str) -> tuple[str, bool]:
    """(cron, paused) for the polling job on `day`."""
    hours = None if games is None else polling_hours(games, day)
    if hours is None:
        return fallback_cron, False
    if hours:
        return cron_for(hours), False
    for ahead in range(1, LOOKAHEAD_DAYS + 1):
        next_day = day + timedelta(days=ahead)
        hours = polling_hours(games, next_day)
        if hours is None:
            hours = ALL_DAY_HOURS
        if hours:
            return cron_for(hours, on=next_day), False
    return fallback_cron, True


def apply(job_id: int, cron: str, paused: bool) -> None:
    from databricks.sdk import WorkspaceClient
    from databricks.sdk.service.jobs import CronSchedule, JobSettings, PauseStatus

    WorkspaceClient().jobs.update(
        job_id=job_id,
        new_settings=JobSettings(
            schedule=CronSchedule(
                quartz_cron_expression=cron,
                timezone_id=PT.key,
                pause_status=PauseStatus.PAUSED if paused else PauseStatus.UNPAUSED,
            )
        ),
    )


GAMES_SQL = """
CREATE SCHEMA IF NOT EXISTS matchupflow;

CREATE TABLE IF NOT EXISTS matchupflow.nfl_games (
    season          integer     NOT NULL,
    game_id         bigint      NOT NULL,
    scoring_period  integer     NOT NULL,
    kickoff         timestamptz NOT NULL,
    time_tbd        boolean     NOT NULL DEFAULT false,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (season, game_id)
);

-- Who plays, so the app can tell which game window each starter is in.
ALTER TABLE matchupflow.nfl_games ADD COLUMN IF NOT EXISTS home_team_id integer;
ALTER TABLE matchupflow.nfl_games ADD COLUMN IF NOT EXISTS away_team_id integer;
"""


def store_games(games: list[dict], season: int, endpoint: str, database: str, app_role: str) -> None:
    """Save the season's kickoff times, following any games the NFL has moved."""
    import psycopg
    from databricks.sdk import WorkspaceClient
    from psycopg import sql

    w = WorkspaceClient()
    with psycopg.connect(
        host=w.postgres.get_endpoint(name=endpoint).status.hosts.host,
        dbname=database,
        user=w.current_user.me().user_name,
        password=w.postgres.generate_database_credential(endpoint=endpoint).token,
        sslmode="require",
    ) as conn, conn.cursor() as cur:
        cur.execute(GAMES_SQL)
        cur.executemany(
            """
            INSERT INTO matchupflow.nfl_games (season, game_id, scoring_period, kickoff, time_tbd,
                                               home_team_id, away_team_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (season, game_id) DO UPDATE
            SET scoring_period = EXCLUDED.scoring_period, kickoff = EXCLUDED.kickoff,
                time_tbd = EXCLUDED.time_tbd, home_team_id = EXCLUDED.home_team_id,
                away_team_id = EXCLUDED.away_team_id, updated_at = now()
            """,
            [
                (
                    season,
                    g["id"],
                    g["scoringPeriodId"],
                    datetime.fromtimestamp(g["date"] / 1000, tz=timezone.utc),
                    bool(g.get("startTimeTBD")),
                    g.get("homeProTeamId"),
                    g.get("awayProTeamId"),
                )
                for g in games
            ],
        )
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (app_role,))
        if cur.fetchone():
            role = sql.Identifier(app_role)
            cur.execute(sql.SQL("GRANT USAGE ON SCHEMA matchupflow TO {}").format(role))
            cur.execute(sql.SQL("GRANT SELECT ON matchupflow.nfl_games TO {}").format(role))
    log.info("Stored %d kickoff times.", len(games))


def refresh_app(name: str) -> None:
    """Start the app if it is stopped, then redeploy its current code."""
    from databricks.sdk import WorkspaceClient
    from databricks.sdk.errors import OperationFailed
    from databricks.sdk.service.apps import AppDeployment, AppDeploymentMode, AppDeploymentState, ComputeState

    w = WorkspaceClient()
    app = w.apps.get(name)
    source = app.active_deployment.source_code_path if app.active_deployment else app.default_source_code_path
    state = app.compute_status.state if app.compute_status else None
    if state == ComputeState.STARTING:
        app = w.apps.wait_get_app_active(name, timeout=timedelta(minutes=8))
    elif state != ComputeState.ACTIVE:
        app = w.apps.start(name).result(timeout=timedelta(minutes=8))
    # Starting an app also redeploys its last version, and a second deployment is rejected
    # until that one finishes. If it fails, ours replaces it.
    for d in (app.active_deployment, app.pending_deployment):
        if d and d.status and d.status.state == AppDeploymentState.IN_PROGRESS:
            try:
                w.apps.wait_get_deployment_app_succeeded(name, d.deployment_id, timeout=timedelta(minutes=4))
            except OperationFailed as e:
                log.warning("Earlier deployment failed (%s); deploying again", e)
    w.apps.deploy(
        name, AppDeployment(source_code_path=source, mode=AppDeploymentMode.SNAPSHOT)
    ).result(timeout=timedelta(minutes=5))
    log.info("App %s is running.", name)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--poll-job-id", type=int, default=0)
    p.add_argument("--fallback-cron", default="0 0/5 6-21 ? * *", help="All-day schedule, Pacific time")
    p.add_argument("--endpoint", default="projects/matchupflow/branches/production/endpoints/primary")
    p.add_argument("--database", default="databricks_postgres")
    p.add_argument("--app-role", default="", help="Postgres role of the app's service principal")
    p.add_argument("--app-name", default="", help="App to start on game days")
    p.add_argument("--date", type=date.fromisoformat, help="Plan this day instead of today")
    p.add_argument("--dry-run", action="store_true", help="Print the plan without applying it")
    args = p.parse_args(argv)
    if not args.dry_run and not args.poll_job_id:
        p.error("--poll-job-id is required unless --dry-run is set")

    day = args.date or datetime.now(PT).date()
    # The NFL season runs Sep-Feb, so January and February belong to last year's season.
    season = day.year if day.month >= 3 else day.year - 1
    try:
        games = fetch_games(season)
    except Exception as e:
        log.warning("NFL schedule unavailable (%s); polling all day to be safe", e)
        games = None

    cron, paused = plan(games, day, args.fallback_cron)
    log.info("%s: %s", day, "no games coming up, polling paused" if paused else f"polling on '{cron}' ({PT.key})")
    game_day = games is None or polling_hours(games, day) != []  # unknown counts as a game day
    log.info("App: %s", "start for today's games" if game_day else "no games today, leave as is")
    if args.dry_run:
        return
    # Schedule first: a database or app problem must not cost us the day's polling.
    apply(args.poll_job_id, cron, paused)
    try:
        if games:
            store_games(games, season, args.endpoint, args.database, args.app_role)
    finally:
        if game_day and args.app_name:
            refresh_app(args.app_name)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
