"""Poll ESPN fantasy football matchups and snapshot live points into Lakebase.

Runs as a Databricks job task (serverless). Each run:
  1. Reads the league's current week from ESPN.
  2. Exits early unless an NFL game is live (or just ended) in that week.
  3. Fetches every matchup's live points, live projection and win probability.
  4. Writes a row per team to matchupflow.team_snapshots when anything changed.

ESPN's fantasy API is unofficial. Every raw response that produced new rows is kept
in matchupflow.raw_snapshots so fields can be re-derived if ESPN changes shape.

Local run (for testing):
    ESPN_S2=... ESPN_SWID=... python poll_espn.py --league-id 111414 --dry-run
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone

import requests

log = logging.getLogger("matchupflow")

ESPN_BASE = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}"
LEAGUE_PATH = "/segments/0/leagues/{league_id}"

# Lineup slots that do not count toward the score.
BENCH_SLOT = 20
IR_SLOT = 21

# A game counts as "live" from a few minutes before kickoff until this long after.
PREGAME_LEAD = timedelta(minutes=10)
GAME_WINDOW = timedelta(hours=4, minutes=30)

SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS matchupflow;

CREATE TABLE IF NOT EXISTS matchupflow.teams (
    season      integer     NOT NULL,
    team_id     integer     NOT NULL,
    name        text        NOT NULL,
    abbrev      text,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (season, team_id)
);

CREATE TABLE IF NOT EXISTS matchupflow.raw_snapshots (
    snapshot_ts     timestamptz NOT NULL,
    season          integer     NOT NULL,
    matchup_period  integer     NOT NULL,
    scoring_period  integer     NOT NULL,
    payload         jsonb       NOT NULL,
    PRIMARY KEY (snapshot_ts)
);

CREATE TABLE IF NOT EXISTS matchupflow.team_snapshots (
    snapshot_ts          timestamptz NOT NULL,
    season               integer     NOT NULL,
    matchup_period       integer     NOT NULL,
    scoring_period       integer     NOT NULL,
    matchup_id           integer     NOT NULL,
    team_id              integer     NOT NULL,
    opponent_team_id     integer,
    home_away            text        NOT NULL,
    points               numeric(8,2) NOT NULL,
    projected_live       numeric(8,2),
    projected_pregame    numeric(8,2),
    win_probability      numeric(6,4),
    players_yet_to_play  integer,
    players_in_play      integer,
    players_done         integer,
    PRIMARY KEY (season, matchup_id, team_id, snapshot_ts)
);

CREATE INDEX IF NOT EXISTS team_snapshots_week_idx
    ON matchupflow.team_snapshots (season, matchup_period, snapshot_ts);
"""


# --------------------------------------------------------------------------- ESPN


class EspnClient:
    def __init__(self, league_id: int, season: int, espn_s2: str | None, swid: str | None):
        self.league_id = league_id
        self.season = season
        self.cookies = {"espn_s2": espn_s2, "SWID": swid} if espn_s2 and swid else None
        self.session = requests.Session()

    def _get(self, url: str, params=None, headers=None, attempts: int = 3) -> dict:
        for attempt in range(1, attempts + 1):
            try:
                r = self.session.get(
                    url, params=params, headers=headers, cookies=self.cookies, timeout=30
                )
                if r.status_code < 500:
                    break
            except (
                requests.ConnectionError,
                requests.Timeout,
                requests.exceptions.ChunkedEncodingError,  # response cut off mid-body
            ) as e:
                if attempt == attempts:
                    raise
                log.warning("ESPN request failed (%s); retrying", e)
            time.sleep(2 * attempt)
        if r.status_code == 401:
            raise RuntimeError(
                "ESPN returned 401. The league is private and the espn_s2/SWID cookies "
                "are missing or expired. Refresh them in the secret scope."
            )
        r.raise_for_status()
        return r.json()

    def league(self, params=None, headers=None) -> dict:
        url = ESPN_BASE.format(season=self.season) + LEAGUE_PATH.format(league_id=self.league_id)
        return self._get(url, params=params, headers=headers)

    def status_and_teams(self) -> dict:
        return self.league(params={"view": ["mStatus", "mTeam", "mSettings"]})

    def pro_schedule(self) -> dict:
        return self._get(ESPN_BASE.format(season=self.season), params={"view": "proTeamSchedules_wl"})

    def matchups(self, matchup_period: int, scoring_period: int) -> dict:
        flt = {"schedule": {"filterMatchupPeriodIds": {"value": [matchup_period]}}}
        return self.league(
            params={"view": ["mMatchupScore", "mScoreboard"], "scoringPeriodId": scoring_period},
            headers={"x-fantasy-filter": json.dumps(flt)},
        )


def current_periods(status: dict) -> tuple[int, int]:
    """Return (matchup_period, scoring_period) for the league's current week."""
    scoring_period = status.get("scoringPeriodId") or status["status"]["latestScoringPeriod"]
    matchup_period = status.get("status", {}).get("currentMatchupPeriod")
    # Playoff matchups can span several scoring periods; settings map one to the other.
    periods = status.get("settings", {}).get("scheduleSettings", {}).get("matchupPeriods", {})
    for mp, sps in periods.items():
        if scoring_period in sps:
            matchup_period = int(mp)
            break
    return int(matchup_period), int(scoring_period)


def pro_games_for_period(pro: dict, scoring_period: int) -> dict[int, dict]:
    """Map NFL team id -> its game in the scoring period (bye teams are absent)."""
    games: dict[int, dict] = {}
    for team in pro.get("settings", {}).get("proTeams", []):
        for g in (team.get("proGamesByScoringPeriod") or {}).get(str(scoring_period), []):
            games[team["id"]] = g
    return games


def kickoff(game: dict) -> datetime:
    return datetime.fromtimestamp(game["date"] / 1000, tz=timezone.utc)


def game_state(game: dict | None, now: datetime) -> str:
    """'none' (bye), 'pre', 'live' or 'final'."""
    if not game:
        return "none"
    if now < kickoff(game):
        return "pre"
    if game.get("statsOfficial") or now > kickoff(game) + GAME_WINDOW:
        return "final"
    return "live"


def any_game_active(games: dict[int, dict], now: datetime) -> bool:
    """True from just before the first kickoff until a while after each game starts.

    Uses the kickoff window rather than statsOfficial alone, so the run right after a
    game ends still captures final numbers.
    """
    for g in games.values():
        start = kickoff(g)
        if start - PREGAME_LEAD <= now <= start + GAME_WINDOW:
            return True
    return False


@dataclass
class TeamSnapshot:
    snapshot_ts: datetime
    season: int
    matchup_period: int
    scoring_period: int
    matchup_id: int
    team_id: int
    opponent_team_id: int | None
    home_away: str
    points: float
    projected_live: float | None
    projected_pregame: float | None
    win_probability: float | None
    players_yet_to_play: int
    players_in_play: int
    players_done: int


def _starter_states(side: dict, games: dict[int, dict], now: datetime) -> dict[str, int]:
    counts = {"pre": 0, "live": 0, "final": 0, "none": 0}
    for entry in side.get("rosterForCurrentScoringPeriod", {}).get("entries", []):
        if entry.get("lineupSlotId") in (BENCH_SLOT, IR_SLOT):
            continue
        player = entry.get("playerPoolEntry", {}).get("player", {})
        counts[game_state(games.get(player.get("proTeamId")), now)] += 1
    return counts


def _projected_from_players(side: dict, scoring_period: int) -> float | None:
    """Fallback when ESPN leaves out totalProjectedPointsLive: actual + projected per starter."""
    total, found = 0.0, False
    for entry in side.get("rosterForCurrentScoringPeriod", {}).get("entries", []):
        if entry.get("lineupSlotId") in (BENCH_SLOT, IR_SLOT):
            continue
        stats = entry.get("playerPoolEntry", {}).get("player", {}).get("stats", [])
        by_source = {
            s.get("statSourceId"): s.get("appliedTotal", 0.0)
            for s in stats
            if s.get("scoringPeriodId") == scoring_period
        }
        if 0 in by_source:
            total += by_source[0]
            found = True
        elif 1 in by_source:
            total += by_source[1]
            found = True
    return round(total, 2) if found else None


def parse_matchups(
    data: dict,
    season: int,
    matchup_period: int,
    scoring_period: int,
    games: dict[int, dict],
    now: datetime,
) -> list[TeamSnapshot]:
    rows: list[TeamSnapshot] = []
    for m in data.get("schedule", []):
        if m.get("matchupPeriodId") != matchup_period:
            continue
        home, away = m.get("home"), m.get("away")
        for side_name, side, other in (("home", home, away), ("away", away, home)):
            if not side:
                continue  # bye in the playoffs
            points = side.get("totalPointsLive", side.get("totalPoints", 0.0))
            projected = side.get("totalProjectedPointsLive")
            if projected is None:
                projected = _projected_from_players(side, scoring_period)
            states = _starter_states(side, games, now)
            wp = side.get("winProbability")
            rows.append(
                TeamSnapshot(
                    snapshot_ts=now,
                    season=season,
                    matchup_period=matchup_period,
                    scoring_period=scoring_period,
                    matchup_id=m["id"],
                    team_id=side["teamId"],
                    opponent_team_id=other["teamId"] if other else None,
                    home_away=side_name,
                    points=round(float(points), 2),
                    projected_live=round(float(projected), 2) if projected is not None else None,
                    projected_pregame=(
                        round(float(side["totalProjectedPoints"]), 2)
                        if side.get("totalProjectedPoints") is not None
                        else None
                    ),
                    win_probability=round(float(wp), 4) if wp is not None else None,
                    players_yet_to_play=states["pre"],
                    players_in_play=states["live"],
                    players_done=states["final"] + states["none"],
                )
            )
    return rows


def parse_teams(status: dict) -> list[dict]:
    return [
        {
            "team_id": t["id"],
            "name": (t.get("name") or f"{t.get('location', '')} {t.get('nickname', '')}").strip(),
            "abbrev": t.get("abbrev"),
        }
        for t in status.get("teams", [])
    ]


# ------------------------------------------------------------------------ Lakebase


def connect_lakebase(endpoint_name: str, database: str):
    """Connect to Lakebase as the identity running this job, with a fresh OAuth token."""
    import psycopg

    if os.environ.get("MATCHUPFLOW_DSN"):  # local Postgres for testing
        return psycopg.connect(os.environ["MATCHUPFLOW_DSN"], autocommit=False)

    from databricks.sdk import WorkspaceClient

    w = WorkspaceClient()
    endpoint = w.postgres.get_endpoint(name=endpoint_name)
    cred = w.postgres.generate_database_credential(endpoint=endpoint_name)
    user = w.current_user.me().user_name
    return psycopg.connect(
        host=endpoint.status.hosts.host,
        dbname=database,
        user=user,
        password=cred.token,
        sslmode="require",
        autocommit=False,
    )


def ensure_schema(conn, app_role: str | None) -> None:
    with conn.cursor() as cur:
        cur.execute(SCHEMA_SQL)
        if app_role:
            # The app's service principal gets its Postgres role when the app is deployed
            # with the Lakebase resource. Give it read access to everything we write.
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (app_role,))
            if cur.fetchone():
                from psycopg import sql

                role = sql.Identifier(app_role)
                cur.execute(sql.SQL("GRANT USAGE ON SCHEMA matchupflow TO {}").format(role))
                cur.execute(
                    sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA matchupflow TO {}").format(role)
                )
                cur.execute(
                    sql.SQL(
                        "ALTER DEFAULT PRIVILEGES IN SCHEMA matchupflow GRANT SELECT ON TABLES TO {}"
                    ).format(role)
                )
            else:
                log.warning("App role %s not found yet; deploy the app, then rerun the job.", app_role)
    conn.commit()


def upsert_teams(conn, season: int, teams: list[dict]) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO matchupflow.teams (season, team_id, name, abbrev, updated_at)
            VALUES (%(season)s, %(team_id)s, %(name)s, %(abbrev)s, now())
            ON CONFLICT (season, team_id)
            DO UPDATE SET name = EXCLUDED.name, abbrev = EXCLUDED.abbrev, updated_at = now()
            """,
            [{**t, "season": season} for t in teams],
        )


COMPARE_FIELDS = ("points", "projected_live", "win_probability", "players_in_play", "players_yet_to_play")


def changed_matchups(conn, rows: list[TeamSnapshot]) -> set[int]:
    """Matchup ids where any team's numbers differ from its latest stored snapshot."""
    if not rows:
        return set()
    season = rows[0].season
    ids = sorted({r.matchup_id for r in rows})
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT DISTINCT ON (matchup_id, team_id)
                   matchup_id, team_id, {", ".join(COMPARE_FIELDS)}
            FROM matchupflow.team_snapshots
            WHERE season = %s AND matchup_id = ANY(%s)
            ORDER BY matchup_id, team_id, snapshot_ts DESC
            """,
            (season, ids),
        )
        latest = {(r[0], r[1]): r[2:] for r in cur.fetchall()}

    def norm(v):
        return None if v is None else round(float(v), 4)

    changed = set()
    for r in rows:
        prev = latest.get((r.matchup_id, r.team_id))
        cur_vals = tuple(norm(getattr(r, f)) for f in COMPARE_FIELDS)
        if prev is None or tuple(norm(v) for v in prev) != cur_vals:
            changed.add(r.matchup_id)
    return changed


def insert_snapshots(conn, rows: list[TeamSnapshot], raw: dict) -> None:
    first = rows[0]
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO matchupflow.raw_snapshots
                (snapshot_ts, season, matchup_period, scoring_period, payload)
            VALUES (%s, %s, %s, %s, %s::jsonb)
            ON CONFLICT DO NOTHING
            """,
            (first.snapshot_ts, first.season, first.matchup_period, first.scoring_period, json.dumps(raw)),
        )
        cols = list(asdict(first).keys())
        cur.executemany(
            f"INSERT INTO matchupflow.team_snapshots ({', '.join(cols)}) "
            f"VALUES ({', '.join('%(' + c + ')s' for c in cols)}) ON CONFLICT DO NOTHING",
            [asdict(r) for r in rows],
        )


# ---------------------------------------------------------------------------- main


def read_cookies(secret_scope: str | None) -> tuple[str | None, str | None]:
    s2, swid = os.environ.get("ESPN_S2"), os.environ.get("ESPN_SWID")
    if s2 and swid:
        return s2, swid
    if not secret_scope:
        return None, None
    from databricks.sdk import WorkspaceClient

    dbutils = WorkspaceClient().dbutils
    return dbutils.secrets.get(secret_scope, "espn_s2"), dbutils.secrets.get(secret_scope, "swid")


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--league-id", type=int, required=True)
    p.add_argument("--season", type=int, default=0, help="0 = the NFL season in progress")
    p.add_argument("--secret-scope", default="matchupflow")
    p.add_argument("--endpoint", default="projects/matchupflow/branches/production/endpoints/primary")
    p.add_argument("--database", default="databricks_postgres")
    p.add_argument("--app-role", default="", help="Postgres role of the app's service principal")
    p.add_argument("--force", action="store_true", help="Snapshot even if no NFL game is live")
    p.add_argument("--dry-run", action="store_true", help="Print rows instead of writing")
    # Databricks passes bundle parameters as strings; tolerate "true"/"false".
    args, _ = p.parse_known_args(argv)
    return args


def default_season(now: datetime) -> int:
    # The NFL season runs Sep-Feb, so January and February belong to last year's season.
    return now.year if now.month >= 3 else now.year - 1


def run(args: argparse.Namespace) -> int:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    season = args.season or default_season(now)
    espn = EspnClient(args.league_id, season, *read_cookies(args.secret_scope))

    status = espn.status_and_teams()
    matchup_period, scoring_period = current_periods(status)
    games = pro_games_for_period(espn.pro_schedule(), scoring_period)
    if not args.force and not any_game_active(games, now):
        log.info("No NFL game live in week %s; nothing to do.", scoring_period)
        return 0

    raw = espn.matchups(matchup_period, scoring_period)
    rows = parse_matchups(raw, season, matchup_period, scoring_period, games, now)
    teams = parse_teams(status)
    log.info("Week %s: %d team rows from %d matchups", scoring_period, len(rows), len(rows) // 2)

    if args.dry_run:
        names = {t["team_id"]: t["name"] for t in teams}
        for r in rows:
            print(
                f"{r.matchup_id:>4} {r.home_away:<4} {names.get(r.team_id, r.team_id):<30} "
                f"pts={r.points:>7} proj={r.projected_live!s:>7} pregame={r.projected_pregame!s:>7} "
                f"wp={r.win_probability!s:>6} ytp={r.players_yet_to_play} ip={r.players_in_play} "
                f"done={r.players_done}"
            )
        return 0

    with connect_lakebase(args.endpoint, args.database) as conn:
        ensure_schema(conn, args.app_role or None)
        upsert_teams(conn, season, teams)
        changed = changed_matchups(conn, rows)
        new_rows = [r for r in rows if r.matchup_id in changed]
        if new_rows:
            insert_snapshots(conn, new_rows, raw)
        conn.commit()
    log.info("Wrote %d team rows (%d matchups changed).", len(new_rows), len(changed))
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(run(parse_args()))
