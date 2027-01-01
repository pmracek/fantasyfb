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

-- v2: playoff tier per matchup, owner names, player swings, all-play groups
ALTER TABLE matchupflow.team_snapshots ADD COLUMN IF NOT EXISTS tier text;
ALTER TABLE matchupflow.teams ADD COLUMN IF NOT EXISTS owner text;

CREATE TABLE IF NOT EXISTS matchupflow.player_snapshots (
    snapshot_ts     timestamptz NOT NULL,
    season          integer     NOT NULL,
    matchup_period  integer     NOT NULL,
    scoring_period  integer     NOT NULL,
    team_id         integer     NOT NULL,
    player_id       bigint      NOT NULL,
    player_name     text        NOT NULL,
    position        text,
    lineup_slot     integer     NOT NULL,
    points          numeric(7,2) NOT NULL,
    projected       numeric(7,2),
    game_state      text,
    PRIMARY KEY (season, matchup_period, team_id, player_id, snapshot_ts)
);

CREATE INDEX IF NOT EXISTS player_snapshots_week_idx
    ON matchupflow.player_snapshots (season, matchup_period, snapshot_ts);

-- How the app groups teams each week: head-to-head matchups or all-play pools.
CREATE TABLE IF NOT EXISTS matchupflow.groups (
    season          integer NOT NULL,
    matchup_period  integer NOT NULL,
    group_id        text    NOT NULL,
    kind            text    NOT NULL,   -- 'h2h', 'allplay' or 'other'
    label           text,
    sort_order      integer NOT NULL,
    winners         integer,            -- all-play: how many top scores win/advance
    team_id         integer NOT NULL,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (season, matchup_period, group_id, team_id)
);
"""

POSITIONS = {1: "QB", 2: "RB", 3: "WR", 4: "TE", 5: "K", 16: "D/ST"}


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
    tier: str | None = None


@dataclass
class PlayerSnapshot:
    snapshot_ts: datetime
    season: int
    matchup_period: int
    scoring_period: int
    team_id: int
    player_id: int
    player_name: str
    position: str | None
    lineup_slot: int
    points: float
    projected: float | None
    game_state: str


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
                    tier=m.get("playoffTierType"),
                )
            )
    return rows


def parse_players(
    data: dict,
    season: int,
    matchup_period: int,
    scoring_period: int,
    games: dict[int, dict],
    now: datetime,
) -> list[PlayerSnapshot]:
    """One row per starter: actual and pregame projected points for this scoring period."""
    rows: list[PlayerSnapshot] = []
    for m in data.get("schedule", []):
        if m.get("matchupPeriodId") != matchup_period:
            continue
        for side in (m.get("home"), m.get("away")):
            if not side:
                continue
            for entry in side.get("rosterForCurrentScoringPeriod", {}).get("entries", []):
                slot = entry.get("lineupSlotId")
                if slot in (BENCH_SLOT, IR_SLOT):
                    continue
                pool = entry.get("playerPoolEntry", {})
                player = pool.get("player", {})
                stats = {
                    s.get("statSourceId"): s.get("appliedTotal")
                    for s in player.get("stats", [])
                    if s.get("scoringPeriodId") == scoring_period
                }
                actual = stats.get(0, pool.get("appliedStatTotal")) or 0.0
                proj = stats.get(1)
                rows.append(
                    PlayerSnapshot(
                        snapshot_ts=now,
                        season=season,
                        matchup_period=matchup_period,
                        scoring_period=scoring_period,
                        team_id=side["teamId"],
                        player_id=player.get("id") or entry.get("playerId"),
                        player_name=player.get("fullName") or str(entry.get("playerId")),
                        position=POSITIONS.get(player.get("defaultPositionId")),
                        lineup_slot=slot,
                        points=round(float(actual), 2),
                        projected=round(float(proj), 2) if proj is not None else None,
                        game_state=game_state(games.get(player.get("proTeamId")), now),
                    )
                )
    return rows


def parse_teams(status: dict) -> list[dict]:
    members = {m.get("id"): m for m in status.get("members", [])}

    def owner(t: dict) -> str | None:
        names = []
        for oid in t.get("owners", []):
            m = members.get(oid, {})
            name = f"{m.get('firstName', '')} {m.get('lastName', '')}".strip().title()
            if name and name not in names:
                names.append(name)
        return ", ".join(names) or None

    return [
        {
            "team_id": t["id"],
            "name": (t.get("name") or f"{t.get('location', '')} {t.get('nickname', '')}").strip(),
            "abbrev": t.get("abbrev"),
            "owner": owner(t),
        }
        for t in status.get("teams", [])
    ]


# ----------------------------------------------------------------- league format


def build_groups(
    data: dict,
    matchup_period: int,
    regular_season_periods: int,
    team_ids: list[int],
    prev_period_scores: "callable | None" = None,
) -> list[dict]:
    """How this league's week is played, as rows for matchupflow.groups.

    League format (set by the commissioner, not ESPN):
      - Week 1 is all-play: the top half of scores get a win.
      - Other regular-season weeks are ESPN's head-to-head matchups.
      - Playoff round 1: two semifinals (ESPN WINNERS_BRACKET); the 8 other teams
        (LOSERS_CONSOLATION_LADDER) play all-play and the top 4 advance.
      - Playoff round 2: championship (WINNERS_BRACKET), 3rd place game
        (WINNERS_CONSOLATION_LADDER), and the 4 consolation teams that advanced play a
        final all-play for one winner. ESPN still pairs consolation teams; those
        pairings are ignored.
    """
    rows: list[dict] = []

    def add(group_id, kind, label, order, teams, winners=None):
        for t in teams:
            rows.append(
                {"group_id": group_id, "kind": kind, "label": label, "sort_order": order,
                 "winners": winners, "team_id": t}
            )

    schedule = [m for m in data.get("schedule", []) if m.get("matchupPeriodId") == matchup_period]

    def teams_of(m):
        return [s["teamId"] for s in (m.get("home"), m.get("away")) if s]

    if matchup_period == 1:
        add("allplay", "allplay", f"Week 1 all-play: top {len(team_ids) // 2} win", 0,
            sorted(team_ids), winners=len(team_ids) // 2)
        return rows

    if matchup_period <= regular_season_periods:
        for i, m in enumerate(sorted(schedule, key=lambda m: m["id"])):
            add(f"m{m['id']}", "h2h", None, i, teams_of(m))
        return rows

    playoff_round = matchup_period - regular_season_periods
    winners_bracket = [m for m in schedule if m.get("playoffTierType") == "WINNERS_BRACKET"]
    third_place = [m for m in schedule if m.get("playoffTierType") == "WINNERS_CONSOLATION_LADDER"]
    consolation = sorted(
        {t for m in schedule if m.get("playoffTierType") == "LOSERS_CONSOLATION_LADDER" for t in teams_of(m)}
    )
    order = 0
    for m in winners_bracket:
        add(f"m{m['id']}", "h2h", "Championship" if len(winners_bracket) == 1 else "Semifinal",
            order, teams_of(m))
        order += 1
    for m in third_place:
        add(f"m{m['id']}", "h2h", "3rd place game", order, teams_of(m))
        order += 1
    if not consolation:
        return rows
    if playoff_round == 1:
        add("consolation", "allplay", f"Consolation all-play: top 4 advance", order,
            consolation, winners=4)
        return rows

    # Round 2: the 4 consolation teams with the best scores last week advance.
    finalists: list[int] = []
    if prev_period_scores is not None:
        prev = prev_period_scores()
        finalists = sorted(
            sorted(consolation, key=lambda t: prev.get(t, 0.0), reverse=True)[:4]
        )
    if finalists:
        add("consolation", "allplay", "Consolation final: top score wins", order, finalists, winners=1)
        order += 1
    others = [t for t in consolation if t not in finalists]
    if others:
        add("other", "other", "Season over", order, others)
    return rows


def period_scores(data: dict, matchup_period: int) -> dict[int, float]:
    """Final points per team for a past matchup period."""
    scores: dict[int, float] = {}
    for m in data.get("schedule", []):
        if m.get("matchupPeriodId") != matchup_period:
            continue
        for side in (m.get("home"), m.get("away")):
            if side:
                scores[side["teamId"]] = float(side.get("totalPoints") or 0.0)
    return scores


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
            INSERT INTO matchupflow.teams (season, team_id, name, abbrev, owner, updated_at)
            VALUES (%(season)s, %(team_id)s, %(name)s, %(abbrev)s, %(owner)s, now())
            ON CONFLICT (season, team_id)
            DO UPDATE SET name = EXCLUDED.name, abbrev = EXCLUDED.abbrev,
                          owner = EXCLUDED.owner, updated_at = now()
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


def replace_groups(conn, season: int, matchup_period: int, groups: list[dict]) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM matchupflow.groups WHERE season = %s AND matchup_period = %s",
            (season, matchup_period),
        )
        cur.executemany(
            """
            INSERT INTO matchupflow.groups
                (season, matchup_period, group_id, kind, label, sort_order, winners, team_id)
            VALUES (%(season)s, %(matchup_period)s, %(group_id)s, %(kind)s, %(label)s,
                    %(sort_order)s, %(winners)s, %(team_id)s)
            """,
            [{**g, "season": season, "matchup_period": matchup_period} for g in groups],
        )


def changed_players(conn, rows: list[PlayerSnapshot]) -> list[PlayerSnapshot]:
    """Starters whose points, projection or lineup slot differ from their last stored row."""
    if not rows:
        return []
    first = rows[0]
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (team_id, player_id) team_id, player_id, points, projected, lineup_slot
            FROM matchupflow.player_snapshots
            WHERE season = %s AND matchup_period = %s
            ORDER BY team_id, player_id, snapshot_ts DESC
            """,
            (first.season, first.matchup_period),
        )
        latest = {(r[0], r[1]): r[2:] for r in cur.fetchall()}

    def norm(v):
        return None if v is None else round(float(v), 2)

    out = []
    for r in rows:
        prev = latest.get((r.team_id, r.player_id))
        if prev is None or (norm(prev[0]), norm(prev[1]), prev[2]) != (
            norm(r.points), norm(r.projected), r.lineup_slot
        ):
            out.append(r)
    return out


def insert_players(conn, rows: list[PlayerSnapshot]) -> None:
    cols = list(asdict(rows[0]).keys())
    with conn.cursor() as cur:
        cur.executemany(
            f"INSERT INTO matchupflow.player_snapshots ({', '.join(cols)}) "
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
    players = parse_players(raw, season, matchup_period, scoring_period, games, now)
    teams = parse_teams(status)
    regular = status.get("settings", {}).get("scheduleSettings", {}).get("matchupPeriodCount", 99)

    def prev_scores() -> dict[int, float]:
        prev = matchup_period - 1
        prev_sp = max(
            status.get("settings", {}).get("scheduleSettings", {}).get("matchupPeriods", {})
            .get(str(prev), [scoring_period - 1])
        )
        return period_scores(espn.matchups(prev, prev_sp), prev)

    groups = build_groups(raw, matchup_period, regular, [t["team_id"] for t in teams], prev_scores)
    log.info(
        "Week %s: %d team rows, %d starters, %d groups",
        scoring_period, len(rows), len(players), len({g["group_id"] for g in groups}),
    )

    if args.dry_run:
        names = {t["team_id"]: t["name"] for t in teams}
        for r in rows:
            print(
                f"{r.matchup_id:>4} {r.home_away:<4} {names.get(r.team_id, r.team_id):<30} "
                f"pts={r.points:>7} proj={r.projected_live!s:>7} pregame={r.projected_pregame!s:>7} "
                f"wp={r.win_probability!s:>6} ytp={r.players_yet_to_play} ip={r.players_in_play} "
                f"done={r.players_done} tier={r.tier}"
            )
        for gid in dict.fromkeys(g["group_id"] for g in groups):
            g = [x for x in groups if x["group_id"] == gid]
            print(f"group {gid:<12} {g[0]['kind']:<8} {g[0]['label']!s:<40} "
                  f"{[names.get(x['team_id'], x['team_id']) for x in g]}")
        print(f"{len(players)} starters, e.g. {players[0] if players else None}")
        return 0

    with connect_lakebase(args.endpoint, args.database) as conn:
        ensure_schema(conn, args.app_role or None)
        upsert_teams(conn, season, teams)
        replace_groups(conn, season, matchup_period, groups)
        changed = changed_matchups(conn, rows)
        new_rows = [r for r in rows if r.matchup_id in changed]
        if new_rows:
            insert_snapshots(conn, new_rows, raw)
        new_players = changed_players(conn, players)
        if new_players:
            insert_players(conn, new_players)
        conn.commit()
    log.info(
        "Wrote %d team rows (%d matchups changed) and %d player rows.",
        len(new_rows), len(changed), len(new_players),
    )
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # Databricks marks a task failed on any SystemExit, even exit code 0, so only exit
    # explicitly when something went wrong.
    code = run(parse_args())
    if code:
        sys.exit(code)
