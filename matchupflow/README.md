# MatchupFlow on Databricks

Live trend lines of points scored and projected points for every matchup in the
ESPN fantasy league, rebuilt from the old `MatchupPointFlow_*` Lambdas.

```
ESPN fantasy API ──► poll_espn job (serverless, every 5 min while games are live)
                          │
                          ▼
                 Lakebase Postgres: matchupflow.team_snapshots / teams / raw_snapshots
                          │
                          ▼
                 Databricks App (Streamlit) ◄── league owners sign in
```

| Piece | Where |
|---|---|
| Polling job | `job/poll_espn.py`, job `matchupflow-poll-espn` |
| Daily planner | `job/plan_polling.py`, job `matchupflow-plan-polling` |
| Database | Lakebase Autoscaling project `matchupflow`, branch `production`, database `databricks_postgres`, schema `matchupflow` |
| App | `app/`, Databricks App `matchupflow` |
| Everything above | `databricks.yml` (one Asset Bundle) |

## What the job collects

Each poll calls ESPN's (unofficial) v3 API at
`lm-api-reads.fantasy.espn.com/.../leagues/{league}?view=mMatchupScore&view=mScoreboard`
and stores, per team per matchup:

- `points`: `totalPointsLive`, the live score
- `projected_live`: `totalProjectedPointsLive`, points so far plus the remaining projection
- `projected_pregame`: `totalProjectedPoints`
- `win_probability`: ESPN's live win probability
- starters in play, yet to play and done, from the NFL schedule

A run exits after two small ESPN calls unless an NFL game in the current week is
within its kickoff-to-4.5-hours window. Rows are written only when a matchup's numbers
changed, and the raw ESPN response is kept in `raw_snapshots` (as `jsonb`) for those
polls, so fields can be re-derived if ESPN changes its shape.

It also stores every starter's points (`player_snapshots`), which the app uses to mark
big swings such as "Gibbs +7.4", and how the week is played (`groups`):

| Week | Format |
|---|---|
| 1 | All-play: top half of scores win |
| 2 to 15 | ESPN's head-to-head matchups |
| Playoff round 1 | Two semifinals; the other 8 teams play all-play and the top 4 advance |
| Playoff round 2 | Championship, 3rd place game, and a 4-team all-play consolation final |

ESPN still pairs the consolation teams, so the job ignores those pairings and picks the
4 finalists from the previous week's scores. The rules live in `build_groups()` in
`job/poll_espn.py`.

ESPN keeps no history of how projections moved during a week, so trend lines start
when polling starts, and a stretch the job missed shows as a straight segment.

## The app

- **Championship week** opens on the title game, then the 3rd place game, then the
  consolation final.
- **Other weeks** open on your matchup (pick your team once; it is saved in the URL as
  `?team=<id>`, so bookmark that), with the rest of the league as small tiles.
- **Matchup cards** lead with points, projection, win probability and what the trailing
  team needs ("trails by 7.8 with 2 players left").
- **Charts** draw ESPN's live projection as the main line and points scored as a thin
  line, on one points scale for the whole week, with dots on big player swings.
- **Names on each head-to-head chart** are both teams' starters, starting at the grid line of
  the game window they play in and kept under the projection lines. They come from the newest
  stored ESPN response and the matchups `plan_polling` saves in `nfl_games`.
- **All-play groups** show one projection line per team, the leader or cut line, and a
  standings table with each team's gap.

## First-time setup

You need the Databricks CLI (v1.0 or later) logged in to the workspace:
`databricks auth login --host https://dbc-33e4d251-df4c.cloud.databricks.com --profile fantasyfb`,
then `export DATABRICKS_CONFIG_PROFILE=fantasyfb`.

1. **Create the league group** (the app is shared with it). Put the owners' emails in
   a file, one per line, or start with just yours:

   ```bash
   pip install databricks-sdk
   python scripts/add_league_members.py owners.txt
   ```

2. **Deploy** from this folder:

   ```bash
   databricks bundle deploy
   ```

   This creates the Lakebase project, the `matchupflow` secret scope, the app and the
   scheduled job. Lakebase support in bundles is Beta. If the first deploy stops
   partway, run it again.

3. **Store the ESPN cookies** (the league is private):

   ```bash
   scripts/setup_secrets.sh
   ```

4. **Start the app and run the job once**:

   ```bash
   databricks bundle run dashboard          # starts the app and prints its URL
   databricks bundle run poll_espn          # creates the tables and grants the app read access
   databricks bundle run plan_polling       # sets today's polling hours, stores the NFL schedule
   ```

   The first job run creates the `matchupflow` schema and grants the app's service
   principal `SELECT` on it. If the app was deployed after that run, just run the job
   again.

## Sharing with the league

Owners need to be users in the workspace and members of `matchupflow-league`.
`scripts/add_league_members.py` does both. They open the app URL and sign in with
their email. They need no other permissions. To keep them out of notebooks and SQL,
remove the "Workspace access" and "Databricks SQL access" entitlements from them in
Settings > Identity and access.

## Updating

After pulling new code: `databricks bundle deploy`, then `databricks bundle run dashboard`
to restart the app on it. The job adds any new tables and columns on its next run.

Deploying resets the polling job to its all-day schedule. Run
`databricks bundle run plan_polling` afterwards, or let the next morning's run narrow it.

## Day to day

- **Cookies expired** (the job fails with "ESPN returned 401"): sign in to ESPN in a
  browser, then rerun `scripts/setup_secrets.sh`.
- **Offseason**: `databricks bundle deploy --var poll_pause_status=PAUSED` stops both jobs.
- **When it polls**: `plan_polling` runs at 6am and 8am Eastern. It limits polling to the
  hours when that day's NFL games can be live. On days without games it lines up the next
  game day, and it pauses polling when none are coming up. If it can't read the NFL
  schedule, it polls all day. `python job/plan_polling.py --dry-run --date 2026-12-31`
  prints the plan for a day.
- **When the app runs**: on game days `plan_polling` also starts and redeploys the app,
  because Free Edition stops apps after 24 hours. On other days, start it yourself with
  `databricks bundle run dashboard`.
- **Different cadence**: override `poll_cron`, the all-day schedule (Quartz syntax, US
  Pacific). The 5-minute interval on game days is set in `cron_for()` in `plan_polling.py`.
- **Cost**: each idle poll is a few seconds of serverless compute and Lakebase scales to
  zero after 5 idle minutes. Check `system.billing.usage` after the first game day.

## Local development

```bash
# Print the current week's matchups without writing anything
ESPN_S2=... ESPN_SWID='{...}' python job/poll_espn.py --league-id 111414 --dry-run --force

# Write to a local Postgres instead of Lakebase
MATCHUPFLOW_DSN=postgresql://user:pw@localhost/db ESPN_S2=... ESPN_SWID=... \
  python job/poll_espn.py --league-id 111414 --force

# Run the app against the same database
cd app && MATCHUPFLOW_DSN=postgresql://user:pw@localhost/db streamlit run app.py
```

`tests/` has unit tests for the ESPN parsing: `pip install pytest requests && pytest tests`.
