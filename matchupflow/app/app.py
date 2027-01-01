"""MatchupFlow: how every matchup in the league is unfolding, live."""

from __future__ import annotations

from dataclasses import dataclass
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from db import query
from week_axis import WeekAxis, week_axis

ET = ZoneInfo("America/New_York")
# A starter gaining (or losing) at least this much between polls is a swing worth a callout.
SWING_UP = 4.0
SWING_DOWN = -2.0

# Categorical slots of the validated reference palette, light / dark steps, fixed order.
PALETTE = {
    "light": ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"],
    "dark": ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"],
}
# The .mf-lane styles below repeat these numbers.
CHART_MARGIN = dict(l=56, r=12, t=8, b=48)
MUTED = {"light": "#b5b5b5", "dark": "#5c5c5c"}

st.set_page_config(page_title="MatchupFlow", layout="wide")
st.markdown(
    """
    <style>
      .mf-card { margin: 0 0 .25rem 0; }
      .mf-teams { display: flex; justify-content: space-between; gap: 1rem; flex-wrap: wrap; }
      .mf-team { min-width: 9rem; }
      .mf-team .name { font-weight: 600; }
      .mf-team .owner { opacity: .65; font-size: .85em; }
      .mf-team .nums { font-size: 1.5rem; font-variant-numeric: tabular-nums; line-height: 1.2; }
      .mf-team .nums small { font-size: .8rem; opacity: .7; }
      .mf-big .mf-team .nums { font-size: 2.1rem; }
      .mf-label { text-transform: uppercase; letter-spacing: .06em; font-size: .75rem; opacity: .7; }
      .mf-need { font-size: .9rem; margin-top: .25rem; }
      .mf-swatch { display: inline-block; width: .7em; height: .7em; border-radius: 2px;
                   margin-right: .35em; vertical-align: baseline; }
      /* Who plays when: names drawn over the lower part of the chart, each window's block
         starting at its grid line. The blocks share a top edge and the tallest one rests on
         the axis, which keeps them under the projection lines. The offsets match the
         chart's margins (CHART_MARGIN). */
      .mf-lane-box { container-type: inline-size; position: relative; height: 0; pointer-events: none; }
      .mf-lane { position: absolute; left: 56px; right: 12px; bottom: calc(1rem + 58px);
                 display: grid; align-items: start; font-size: 11.5px; line-height: 1.3; }
      .mf-win { grid-row: 1; padding: 0 4px 0 5px; }
      .mf-win .who { opacity: .6; }
      .mf-win .who span { white-space: nowrap; }
      /* Phones: one name per line, with neighboring windows on two levels so that names can
         run past the next grid line. */
      @container (max-width: 700px) {
        .mf-lane { font-size: 9.5px; line-height: 1.2; }
        .mf-win { padding: 0 0 2px 3px; }
        .mf-win.low { grid-row: 2; }
        .mf-win .who { opacity: .75; }
        .mf-win .who span { display: block; }
        .mf-win .who i { display: none; }
      }
    </style>
    """,
    unsafe_allow_html=True,
)


# --------------------------------------------------------------------------- data


@st.cache_data(ttl=60)
def load_weeks() -> pd.DataFrame:
    return query(
        """
        SELECT season, matchup_period, max(snapshot_ts) AS last_ts
        FROM matchupflow.team_snapshots
        GROUP BY season, matchup_period
        ORDER BY season DESC, matchup_period DESC
        """
    )


@st.cache_data(ttl=300)
def load_teams(season: int) -> pd.DataFrame:
    return query(
        "SELECT team_id, name, owner FROM matchupflow.teams WHERE season = %s ORDER BY name",
        (season,),
    )


@st.cache_data(ttl=60)
def load_week(season: int, matchup_period: int) -> pd.DataFrame:
    df = query(
        """
        SELECT s.snapshot_ts, s.matchup_id, s.team_id, s.opponent_team_id, s.home_away,
               s.points, s.projected_live, s.projected_pregame, s.win_probability,
               s.players_yet_to_play, s.players_in_play, s.players_done,
               coalesce(t.name, 'Team ' || s.team_id) AS team_name, t.owner
        FROM matchupflow.team_snapshots s
        LEFT JOIN matchupflow.teams t USING (season, team_id)
        WHERE s.season = %s AND s.matchup_period = %s
        ORDER BY s.snapshot_ts
        """,
        (season, matchup_period),
    )
    for c in ("points", "projected_live", "projected_pregame", "win_probability"):
        df[c] = pd.to_numeric(df[c])
    df["projected_live"] = df["projected_live"].fillna(df["points"])
    df["snapshot_ts"] = pd.to_datetime(df["snapshot_ts"], utc=True).dt.tz_convert(ET)
    return df


@st.cache_data(ttl=60)
def load_groups(season: int, matchup_period: int) -> pd.DataFrame:
    try:
        return query(
            """
            SELECT group_id, kind, label, sort_order, winners, team_id
            FROM matchupflow.groups
            WHERE season = %s AND matchup_period = %s
            ORDER BY sort_order, team_id
            """,
            (season, matchup_period),
        )
    except Exception:  # table not created yet by an older job version
        return pd.DataFrame(columns=["group_id", "kind", "label", "sort_order", "winners", "team_id"])


@st.cache_data(ttl=60)
def load_players(season: int, matchup_period: int) -> pd.DataFrame:
    try:
        df = query(
            """
            SELECT snapshot_ts, team_id, player_id, player_name, position, points
            FROM matchupflow.player_snapshots
            WHERE season = %s AND matchup_period = %s
            ORDER BY team_id, player_id, snapshot_ts
            """,
            (season, matchup_period),
        )
    except Exception:
        return pd.DataFrame(columns=["snapshot_ts", "team_id", "player_id", "player_name", "position", "points"])
    df["points"] = pd.to_numeric(df["points"])
    df["snapshot_ts"] = pd.to_datetime(df["snapshot_ts"], utc=True).dt.tz_convert(ET)
    return df


@st.cache_data(ttl=300)
def load_kickoffs(season: int, matchup_period: int) -> list:
    """Kickoff times of every NFL game in the week, played or not."""
    try:
        df = query(
            """
            SELECT DISTINCT kickoff FROM matchupflow.nfl_games
            WHERE season = %s AND NOT time_tbd AND scoring_period IN (
                SELECT scoring_period FROM matchupflow.team_snapshots
                WHERE season = %s AND matchup_period = %s
            )
            """,
            (season, season, matchup_period),
        )
    except Exception:  # table not created yet: the axis falls back to the snapshots
        return []
    return df["kickoff"].tolist()


@st.cache_data(ttl=60)
def load_lineups(season: int, matchup_period: int) -> pd.DataFrame:
    """Each team's current starters with their kickoff, from the newest ESPN response."""
    try:
        return query(
            """
            WITH latest AS (
                SELECT scoring_period, payload FROM matchupflow.raw_snapshots
                WHERE season = %s AND matchup_period = %s
                ORDER BY snapshot_ts DESC LIMIT 1
            ), starters AS (
                SELECT l.scoring_period, (side ->> 'teamId')::int AS team_id,
                       e -> 'playerPoolEntry' -> 'player' AS player
                FROM latest l,
                     jsonb_array_elements(l.payload -> 'schedule') m,
                     LATERAL (VALUES (m -> 'home'), (m -> 'away')) s(side),
                     jsonb_array_elements(side -> 'rosterForCurrentScoringPeriod' -> 'entries') e
                WHERE (m ->> 'matchupPeriodId')::int = %s
                  AND (e ->> 'lineupSlotId')::int NOT IN (20, 21)  -- bench, IR
            )
            SELECT p.team_id, p.player ->> 'fullName' AS player_name,
                   (p.player ->> 'defaultPositionId')::int = 16 AS is_defense, g.kickoff
            FROM starters p
            JOIN matchupflow.nfl_games g
              ON g.season = %s AND g.scoring_period = p.scoring_period AND NOT g.time_tbd
             AND (p.player ->> 'proTeamId')::int IN (g.home_team_id, g.away_team_id)
            ORDER BY g.kickoff, (p.player ->> 'defaultPositionId')::int, player_name
            """,
            (season, matchup_period, matchup_period, season),
        )
    except Exception:  # the planner has not stored who plays in each game yet
        return pd.DataFrame(columns=["team_id", "player_name", "is_defense", "kickoff"])


def carry_forward(df: pd.DataFrame) -> pd.DataFrame:
    """The job only writes a matchup when its numbers change, so extend each team's
    last value to the newest snapshot. Lines then run to the same point in time."""
    last_ts = df["snapshot_ts"].max()
    latest = df.sort_values("snapshot_ts").groupby("team_id").tail(1)
    stale = latest[latest["snapshot_ts"] < last_ts].assign(snapshot_ts=last_ts)
    return pd.concat([df, stale], ignore_index=True).sort_values("snapshot_ts")


def short_name(full: str, position: str | None) -> str:
    if position == "D/ST" or not full:
        return full
    parts = [p for p in full.split() if p.rstrip(".").lower() not in {"jr", "sr", "ii", "iii", "iv", "v"}]
    return parts[-1] if parts else full


def find_swings(players: pd.DataFrame) -> pd.DataFrame:
    """Big jumps in a starter's points between consecutive polls."""
    if players.empty:
        return pd.DataFrame(columns=["snapshot_ts", "team_id", "label", "delta"])
    p = players.sort_values(["team_id", "player_id", "snapshot_ts"]).copy()
    p["delta"] = p.groupby(["team_id", "player_id"])["points"].diff()
    s = p[(p["delta"] >= SWING_UP) | (p["delta"] <= SWING_DOWN)].copy()
    s["label"] = [
        f"{short_name(n, pos)} {d:+.1f}" for n, pos, d in zip(s["player_name"], s["position"], s["delta"])
    ]
    return s[["snapshot_ts", "team_id", "label", "delta"]]


# ----------------------------------------------------------------------- groups


@dataclass
class Group:
    group_id: str
    kind: str  # h2h, allplay or other
    label: str | None
    winners: int | None
    team_ids: list[int]


def week_groups(groups: pd.DataFrame, df: pd.DataFrame) -> list[Group]:
    if not groups.empty:
        out = []
        for gid, g in groups.groupby("group_id", sort=False):
            out.append(
                Group(gid, g["kind"].iloc[0], g["label"].iloc[0],
                      None if pd.isna(g["winners"].iloc[0]) else int(g["winners"].iloc[0]),
                      g["team_id"].astype(int).tolist())
            )
        return out
    # Data written before the job knew about league formats: ESPN's pairings.
    return [
        Group(f"m{mid}", "h2h", None, None, m.sort_values("home_away", ascending=False)["team_id"].unique().tolist())
        for mid, m in df.groupby("matchup_id", sort=True)
    ]


# ----------------------------------------------------------------- text helpers


def latest_rows(df: pd.DataFrame, team_ids: list[int]) -> pd.DataFrame:
    last = df.sort_values("snapshot_ts").groupby("team_id").tail(1).set_index("team_id")
    return last.loc[[t for t in team_ids if t in last.index]]


def players_left(r) -> int:
    return int((r.players_yet_to_play or 0) + (r.players_in_play or 0))


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def what_they_need(a, b) -> str:
    """One line on the state of a head-to-head matchup, from the trailing team's side."""
    lead, trail = (a, b) if a.points >= b.points else (b, a)
    gap = lead.points - trail.points
    left_t, left_l = players_left(trail), players_left(lead)
    proj_margin = abs(a.projected_live - b.projected_live)
    proj_leader = a if a.projected_live >= b.projected_live else b
    if left_t == 0 and left_l == 0:
        return f"Final: **{lead.team_name}** wins by {gap:.1f}."
    if gap == 0:
        msg = f"Tied, with {plural(left_t, 'player')} and {plural(left_l, 'player')} left."
    elif left_t == 0:
        msg = f"**{trail.team_name}** trails by {gap:.1f} with nobody left. Needs {lead.team_name} to stall."
    else:
        need_avg = gap / left_t
        msg = (
            f"**{trail.team_name}** trails by {gap:.1f} with {plural(left_t, 'player')} left "
            f"(about {need_avg:.1f} each to catch up). {lead.team_name} has {left_l} left."
        )
    return msg + f" Projected: {proj_leader.team_name} by {proj_margin:.1f}."


def team_block(r, color: str, show_wp: bool) -> str:
    wp = f" · {r.win_probability * 100:.0f}% to win" if show_wp and pd.notna(r.win_probability) else ""
    owner = f"<div class='owner'>{st_escape(r.owner)}</div>" if isinstance(r.owner, str) else ""
    return (
        f"<div class='mf-team'><div class='name'><span class='mf-swatch' style='background:{color}'></span>"
        f"{st_escape(r.team_name)}</div>{owner}"
        f"<div class='nums'>{r.points:.1f} <small>pts · proj {r.projected_live:.1f}{wp}</small></div>"
        f"<div class='owner'>{plural(players_left(r), 'player')} left</div></div>"
    )


def st_escape(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&#39;"))


# ------------------------------------------------------------------------ charts


def initial_name(full: str, is_defense: bool) -> str:
    """"Ja'Kobi Lane" -> "J. Lane". Initials keep the league's many Allens apart."""
    last = short_name(full, "D/ST" if is_defense else None)
    return last if is_defense or last == full else f"{full[0]}. {last}"


def lineup_lane(lineups: pd.DataFrame, team_ids: list[int], colors: list[str], axis: WeekAxis) -> str:
    """Each team's starters by game window, as HTML columns laid over the chart."""
    lineups = lineups[lineups["team_id"].isin(team_ids)]
    if lineups.empty:
        return ""
    window = lineups["kickoff"].map(axis.window_of)
    # Column edges are the window lines, plus the chart's 1% of padding at both ends.
    edges = [-axis.width * 0.01, *(axis[w] for w in axis.windows), axis.width * 1.01]
    columns = " ".join(f"minmax(0,{b - a:.1f}fr)" for a, b in zip(edges, edges[1:]))
    # On phones the longest block and every second window from it take the lower level.
    longest = window.value_counts().idxmax()
    cells = []
    for i in range(len(axis.windows)):
        who = ""
        for team_id, color in zip(team_ids, colors):
            p = lineups[(window == i) & (lineups["team_id"] == team_id)]
            names = [f"<span>{st_escape(initial_name(r.player_name, r.is_defense))}</span>" for r in p.itertuples()]
            if names:
                who += f"<div class='who' style='color:{color}'>{'<i>, </i>'.join(names)}</div>"
        if who:
            level = " low" if (i - longest) % 2 == 0 else ""
            cells.append(f"<div class='mf-win{level}' style='grid-column:{i + 2}'>{who}</div>")
    return (f"<div class='mf-lane-box'><div class='mf-lane' style='grid-template-columns:{columns}'>"
            f"{''.join(cells)}</div></div>")


def base_layout(fig: go.Figure, height: int, axis: WeekAxis, y_range, right_margin: int, small: bool):
    fig.update_layout(
        height=height, margin=dict(l=8, r=right_margin, t=8, b=8), hovermode="x unified",
        showlegend=False, font=dict(size=11 if small else 12),
        # No drag-to-zoom: on a phone it swallows the swipe that should scroll the page.
        dragmode=False,
    )
    ticks, labels = axis.ticks(small)
    # The range is fixed, so the chart fills in from left to right as the week goes on.
    fig.update_xaxes(range=[-axis.width * 0.01, axis.width * 1.01], tickvals=ticks, ticktext=labels,
                     showgrid=True, gridcolor="rgba(128,128,128,0.15)", zeroline=False, tickangle=0,
                     fixedrange=True)
    fig.update_yaxes(range=y_range, gridcolor="rgba(128,128,128,0.15)", zeroline=False,
                     title_text=None if small else "Points", fixedrange=True)
    return fig


def add_swings(fig, swings: pd.DataFrame, team_df: pd.DataFrame, axis: WeekAxis, color, limit: int, small: bool,
               shown: list):
    """Mark the biggest swings on the team's projection line.

    `shown` holds x positions already labeled on this chart, shared across teams."""
    if swings.empty or limit == 0:
        return
    s = swings.reindex(swings["delta"].abs().sort_values(ascending=False).index).head(limit)
    td = team_df.set_index("snapshot_ts")["projected_live"].sort_index()
    xs, ys, texts, positions = [], [], [], []
    for r in s.itertuples():
        x = axis[r.snapshot_ts]
        prior = td[td.index <= r.snapshot_ts]
        if prior.empty:
            continue
        xs.append(x)
        ys.append(float(prior.iloc[-1]))
        texts.append(r.label)
        # Label only swings with room around them; the rest keep their dot and hover text.
        room = all(abs(x - sx) > axis.width * 0.09 for sx in shown)
        positions.append("top center" if len(shown) % 2 == 0 else "bottom center")
        if room and not small:
            shown.append(x)
        else:
            positions[-1] = "none"
    fig.add_trace(
        go.Scatter(
            x=xs, y=ys, mode="markers+text", text=[t if p != "none" else "" for t, p in zip(texts, positions)],
            hovertext=texts, textposition=[p if p != "none" else "top center" for p in positions],
            textfont=dict(size=10),
            marker=dict(color=color, size=9, line=dict(width=2, color="rgba(255,255,255,0.9)")),
            hovertemplate="%{hovertext}<extra></extra>",
        )
    )


def h2h_chart(df, team_ids, colors, axis, y_range, swings, size: str):
    small = size == "small"
    fig = go.Figure()
    shown: list = []
    latest = latest_rows(df, team_ids)["projected_live"]
    trailing = latest.index[-1] if latest.iloc[-1] <= latest.iloc[0] else latest.index[0]
    for team_id, color in zip(team_ids, colors):
        t = df[df["team_id"] == team_id].sort_values("snapshot_ts")
        if t.empty:
            continue
        name = t["team_name"].iloc[0]
        x = [axis[ts] for ts in t["snapshot_ts"]]
        when = t["snapshot_ts"].dt.strftime("%a %-I:%M %p")
        # Actual points: lighter, thinner. Projection: the main line.
        fig.add_trace(go.Scatter(
            x=x, y=t["points"], mode="lines", name=f"{name} points", opacity=0.45,
            line=dict(color=color, width=1.5), customdata=when,
            hovertemplate="Points %{y:.1f}<extra>" + st_escape(name) + "</extra>",
        ))
        fig.add_trace(go.Scatter(
            x=x, y=t["projected_live"], mode="lines+markers", name=f"{name} projected",
            line=dict(color=color, width=3),
            marker=dict(color=color, size=[0] * (len(t) - 1) + [9]),
            customdata=when,
            hovertemplate="%{customdata}<br>Projected %{y:.1f}<extra>" + st_escape(name) + "</extra>",
        ))
        add_swings(fig, swings[swings["team_id"] == team_id], t, axis, color,
                   limit=2 if small else 4, small=small, shown=shown)
        if not small:
            fig.add_annotation(
                x=x[-1], y=t["projected_live"].iloc[-1], text=f"{st_escape(name)} {t['projected_live'].iloc[-1]:.1f}",
                showarrow=False, xanchor="left" if x[-1] < axis.width / 2 else "right",
                # Trailing team's label goes below its line, so close projections stay readable.
                yanchor="top" if team_id == trailing else "bottom",
                yshift=-6 if team_id == trailing else 6, font=dict(size=12),
                bgcolor="rgba(128,128,128,0.08)",
            )
    height = {"large": 430, "medium": 340, "small": 220}[size]
    base_layout(fig, height, axis, y_range, 12, small)
    if not small:  # fixed margins, which the names over the chart are lined up with
        fig.update_layout(margin=CHART_MARGIN)
        fig.update_xaxes(automargin=False)
        fig.update_yaxes(automargin=False)
    return fig


def allplay_chart(df, team_ids, color_of, axis, swings, winners, muted):
    fig = go.Figure()
    shown: list = []
    last = latest_rows(df, team_ids).sort_values("projected_live", ascending=False)
    # The line to beat: the projection of the last team in (or the leader, when one wins).
    if winners:
        cut = (
            df[df["team_id"].isin(team_ids)]
            .pivot_table(index="snapshot_ts", columns="team_id", values="projected_live")
            .sort_index().ffill()
        )
        kth = cut.apply(lambda r: r.dropna().sort_values(ascending=False).iloc[min(winners, len(r.dropna())) - 1]
                        if r.notna().any() else None, axis=1)
        fig.add_trace(go.Scatter(
            x=[axis[ts] for ts in kth.index], y=kth.values, mode="lines",
            line=dict(color=muted, width=1.5, dash="dot"),
            name="Leader" if winners == 1 else f"Cut ({winners}th)",
            hovertemplate=("Leader" if winners == 1 else f"Cut line ({winners}th)") + " %{y:.1f}<extra></extra>",
        ))
    for team_id in team_ids:
        t = df[df["team_id"] == team_id].sort_values("snapshot_ts")
        if t.empty:
            continue
        name = t["team_name"].iloc[0]
        color = color_of(team_id)
        x = [axis[ts] for ts in t["snapshot_ts"]]
        fig.add_trace(go.Scatter(
            x=x, y=t["projected_live"], mode="lines+markers", name=name,
            line=dict(color=color, width=2.5),
            marker=dict(color=color, size=[0] * (len(t) - 1) + [9]),
            hovertemplate="Projected %{y:.1f}<extra>" + st_escape(name) + "</extra>",
        ))
        add_swings(fig, swings[swings["team_id"] == team_id], t, axis, color, limit=3, small=False,
                   shown=shown)
        fig.add_annotation(
            x=x[-1], y=t["projected_live"].iloc[-1],
            text=f"{st_escape(name)} {t['projected_live'].iloc[-1]:.1f}",
            showarrow=False, xanchor="left" if x[-1] < axis.width / 2 else "right",
            yanchor="bottom", yshift=6, font=dict(size=12),
            bgcolor="rgba(128,128,128,0.08)",
        )
    ys = df[df["team_id"].isin(team_ids)]["projected_live"]
    pad = max(3.0, (ys.max() - ys.min()) * 0.08)
    return base_layout(fig, 460, axis, [ys.min() - pad, ys.max() + pad * 2], 12, False), last


# -------------------------------------------------------------------- renderers


def render_h2h(g: Group, df, ctx, size: str):
    team_ids = g.team_ids[:2]
    rows = latest_rows(df, team_ids)
    if len(rows) < 2:
        return
    a, b = rows.iloc[0], rows.iloc[1]
    colors = ctx["palette"][:2]
    title = f"<div class='mf-label'>{st_escape(g.label)}</div>" if g.label else ""
    big = " mf-big" if size == "large" else ""
    st.markdown(
        f"<div class='mf-card{big}'>{title}<div class='mf-teams'>"
        f"{team_block(row_tuple(a), colors[0], True)}{team_block(row_tuple(b), colors[1], True)}"
        f"</div></div>",
        unsafe_allow_html=True,
    )
    st.markdown(f"<div class='mf-need'>{md_bold(what_they_need(row_tuple(a), row_tuple(b)))}</div>",
                unsafe_allow_html=True)
    st.plotly_chart(
        h2h_chart(df, team_ids, colors, ctx["axis"], ctx["y_range"],
                  ctx["swings"], size),
        width="stretch", key=f"h2h-{g.group_id}-{size}",
        config={"displayModeBar": False},
    )
    lane = lineup_lane(ctx["lineups"], team_ids, colors, ctx["axis"]) if size != "small" else ""
    if lane:
        st.markdown(lane, unsafe_allow_html=True)


def row_tuple(r: pd.Series):
    d = r.to_dict()
    d["team_id"] = r.name
    return pd.Series(d)


def md_bold(text: str) -> str:
    """Escape text, then turn **x** into <b>x</b> (for HTML blocks)."""
    parts = st_escape(text).split("**")
    return "".join(f"<b>{p}</b>" if i % 2 else p for i, p in enumerate(parts))


def render_allplay(g: Group, df, ctx):
    team_ids = g.team_ids
    pal, muted = ctx["palette"], ctx["muted"]
    order = sorted(team_ids)
    if len(team_ids) <= len(pal):
        color_of = lambda t: pal[order.index(t)]  # noqa: E731  color follows the team, not its rank
    else:  # too many teams for distinct colors: highlight yours
        color_of = lambda t: pal[0] if t == ctx["my_team"] else muted  # noqa: E731
    st.markdown(f"<div class='mf-label'>{st_escape(g.label or 'All-play')}</div>", unsafe_allow_html=True)
    fig, last = allplay_chart(df, team_ids, color_of, ctx["axis"],
                              ctx["swings"], g.winners, muted)
    st.plotly_chart(fig, width="stretch", key=f"ap-{g.group_id}", config={"displayModeBar": False})
    k = g.winners or 0
    ranked = last.reset_index()
    rows = []
    for i, r in enumerate(ranked.itertuples(), start=1):
        if k == 1:
            best = ranked["projected_live"].iloc[0]
            second = ranked["projected_live"].iloc[1] if len(ranked) > 1 else best
            status = f"Leads by {best - second:.1f}" if i == 1 else f"{best - r.projected_live:.1f} back"
        elif k:
            cut_in = ranked["projected_live"].iloc[k - 1]
            cut_out = ranked["projected_live"].iloc[k] if len(ranked) > k else cut_in
            status = (f"In by {r.projected_live - cut_out:.1f}" if i <= k
                      else f"Out by {cut_in - r.projected_live:.1f}")
        else:
            status = ""
        rows.append({
            "": "●",
            "Team": r.team_name, "Owner": r.owner, "Proj": round(r.projected_live, 1),
            "Pts": round(r.points, 1), "Left": players_left(r), "Status": status,
        })
    table = pd.DataFrame(rows)
    st.dataframe(
        table.style.apply(
            lambda col: [f"color: {color_of(t)}" for t in ranked["team_id"]] if col.name == "" else [""] * len(col),
            axis=0,
        ),
        hide_index=True, width="stretch",
        column_config={
            "Proj": st.column_config.NumberColumn(format="%.1f"),
            "Pts": st.column_config.NumberColumn(format="%.1f"),
        },
    )
    st.caption("Ranked by ESPN's live projection. Proj = points so far plus what's left.")


def render_tiles(groups: list[Group], df, ctx):
    cols = st.columns(3)
    for i, g in enumerate(groups):
        with cols[i % 3]:
            with st.container(border=True):
                render_h2h(g, df, ctx, "small")


# --------------------------------------------------------------------------- page

st.title("MatchupFlow")

weeks = load_weeks()
if weeks.empty:
    st.info("No snapshots yet. The polling job writes data while NFL games are live.")
    st.stop()

seasons = sorted(weeks["season"].unique(), reverse=True)
c1, c2, c3 = st.columns([1, 1, 2])
season = int(c1.selectbox("Season", seasons))
season_weeks = weeks[weeks["season"] == season]["matchup_period"].tolist()
qp_week = st.query_params.get("week")
week_index = season_weeks.index(int(qp_week)) if qp_week and qp_week.isdigit() and int(qp_week) in season_weeks else 0
week = int(c2.selectbox("Week", season_weeks, index=week_index, format_func=lambda w: f"Week {w}"))

teams = load_teams(season)
team_options = [None] + teams["team_id"].astype(int).tolist()
team_label = {int(r.team_id): f"{r.name} ({r.owner})" if r.owner else r.name for r in teams.itertuples()}
qp_team = st.query_params.get("team")
default_team = int(qp_team) if qp_team and qp_team.isdigit() and int(qp_team) in team_label else None
my_team = c3.selectbox(
    "My team", team_options, index=team_options.index(default_team),
    format_func=lambda t: "Pick your team" if t is None else team_label.get(t, str(t)),
)
if my_team is None:
    st.query_params.pop("team", None)
else:
    st.query_params["team"] = str(my_team)


@st.fragment(run_every="60s")
def render_week(season: int, week: int, my_team: int | None) -> None:
    raw = load_week(season, week)
    if raw.empty:
        st.info("No snapshots for this week.")
        return
    df = carry_forward(raw)
    groups = week_groups(load_groups(season, week), df)
    theme = "dark" if st.context.theme.type == "dark" else "light"
    axis = week_axis(load_kickoffs(season, week), df["snapshot_ts"])
    # One points scale for every head-to-head chart, so a 3-point gap never looks like 30.
    h2h_ids = [t for g in groups if g.kind == "h2h" for t in g.team_ids]
    h2h_df = df[df["team_id"].isin(h2h_ids)]
    top = max(h2h_df["projected_live"].max(), h2h_df["points"].max()) if not h2h_df.empty else 100
    ctx = {
        "palette": PALETTE[theme], "muted": MUTED[theme], "axis": axis,
        "y_range": [0, top * 1.08], "swings": find_swings(load_players(season, week)),
        "my_team": my_team, "lineups": load_lineups(season, week),
    }
    last = df["snapshot_ts"].max()
    st.caption(
        "Thick lines are ESPN's live projection, thin lines are points scored, dots mark big player swings. "
        "Names show each team's starters by game window. "
        f"Updated {last.strftime('%a %b %-d, %-I:%M %p')} ET."
    )

    h2h = [g for g in groups if g.kind == "h2h"]
    allplay = [g for g in groups if g.kind == "allplay"]
    other = [g for g in groups if g.kind == "other"]
    championship = any((g.label or "").lower() == "championship" for g in h2h)

    if championship:
        # Championship week: title game big, then 3rd place, then the consolation final.
        for i, g in enumerate(h2h):
            render_h2h(g, df, ctx, "large" if i == 0 else "medium")
            st.divider()
        for g in allplay:
            render_allplay(g, df, ctx)
    else:
        for g in allplay:
            render_allplay(g, df, ctx)
        mine = [g for g in h2h if my_team in g.team_ids]
        rest = [g for g in h2h if my_team not in g.team_ids]
        for g in mine:
            render_h2h(g, df, ctx, "large")
        if rest:
            if mine:
                st.subheader("Around the league")
            render_tiles(rest, df, ctx)

    for g in other:
        with st.expander(f"{g.label or 'Other teams'}: {len(g.team_ids)} teams"):
            o = latest_rows(df, g.team_ids)
            st.dataframe(
                o[["team_name", "owner", "points", "projected_live"]].rename(
                    columns={"team_name": "Team", "owner": "Owner", "points": "Pts", "projected_live": "Proj"}),
                hide_index=True, width="stretch",
            )

    with st.expander("Data table"):
        st.dataframe(
            raw.drop(columns=["team_id", "opponent_team_id"]).sort_values(["matchup_id", "snapshot_ts"]),
            width="stretch", hide_index=True,
        )


render_week(season, week, my_team)
