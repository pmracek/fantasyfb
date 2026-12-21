"""MatchupFlow: live points vs projected points for every matchup in the league."""

from __future__ import annotations

from datetime import timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from db import query

ET = ZoneInfo("America/New_York")
# Gaps longer than this between snapshots are dead time between game windows.
GAP = timedelta(minutes=45)
# How much horizontal room a collapsed gap takes, in minutes of "game time".
GAP_WIDTH_MIN = 20

# Categorical slots 1 and 2 (validated reference palette), light / dark steps.
TEAM_COLORS = {"light": ("#257de0", "#f47230"), "dark": ("#338ced", "#e76624")}

st.set_page_config(page_title="MatchupFlow", layout="wide")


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


@st.cache_data(ttl=60)
def load_week(season: int, matchup_period: int) -> pd.DataFrame:
    df = query(
        """
        SELECT s.snapshot_ts, s.matchup_id, s.team_id, s.opponent_team_id, s.home_away,
               s.points, s.projected_live, s.projected_pregame, s.win_probability,
               s.players_yet_to_play, s.players_in_play, s.players_done,
               coalesce(t.name, 'Team ' || s.team_id) AS team_name
        FROM matchupflow.team_snapshots s
        LEFT JOIN matchupflow.teams t USING (season, team_id)
        WHERE s.season = %s AND s.matchup_period = %s
        ORDER BY s.snapshot_ts
        """,
        (season, matchup_period),
    )
    for c in ("points", "projected_live", "projected_pregame", "win_probability"):
        df[c] = pd.to_numeric(df[c])
    df["snapshot_ts"] = pd.to_datetime(df["snapshot_ts"], utc=True).dt.tz_convert(ET)
    return df


# ------------------------------------------------------------------------ x-axis


def slot_label(ts: pd.Timestamp) -> str:
    day = ts.strftime("%a")
    if ts.hour < 12:
        part = "morning"
    elif ts.hour < 16:
        part = "early"
    elif ts.hour < 19:
        part = "late"
    else:
        part = "night"
    return f"{day} {part}"


def game_time_axis(times: pd.Series) -> tuple[dict, list[float], list[str]]:
    """Map each snapshot time to minutes of game time, collapsing dead time.

    Returns (time -> x), tick positions and tick labels (one per game window).
    """
    uniq = sorted(times.unique())
    xmap, ticks, labels = {}, [], []
    x, prev = 0.0, None
    for ts in uniq:
        ts = pd.Timestamp(ts)
        if prev is None or ts - prev > GAP:
            x = x + GAP_WIDTH_MIN if prev is not None else 0.0
            ticks.append(x)
            labels.append(slot_label(ts))
        else:
            x += (ts - prev).total_seconds() / 60
        xmap[ts] = x
        prev = ts
    return xmap, ticks, labels


# ------------------------------------------------------------------------- chart


def matchup_chart(m: pd.DataFrame, xmap: dict, ticks, labels, colors, show_projection: bool):
    fig = go.Figure()
    teams = m.sort_values("home_away", ascending=False)["team_id"].unique()  # home first
    for i, team_id in enumerate(teams):
        t = m[m["team_id"] == team_id].sort_values("snapshot_ts")
        name = t["team_name"].iloc[0]
        color = colors[i % len(colors)]
        x = t["snapshot_ts"].map(lambda ts: xmap[pd.Timestamp(ts)])
        when = t["snapshot_ts"].dt.strftime("%a %-I:%M %p")
        fig.add_trace(
            go.Scatter(
                x=x, y=t["points"], name=f"{name} points", mode="lines+markers",
                line=dict(color=color, width=2),
                # Only the latest point gets a marker, so a fresh week still shows a dot.
                marker=dict(color=color, size=[0] * (len(t) - 1) + [8]),
                customdata=when,
                hovertemplate="%{customdata}<br>Points %{y:.1f}<extra>" + name + "</extra>",
            )
        )
        if show_projection:
            fig.add_trace(
                go.Scatter(
                    x=x, y=t["projected_live"], name=f"{name} projected", mode="lines",
                    line=dict(color=color, width=2, dash="dash"),
                    customdata=when,
                    hovertemplate="%{customdata}<br>Projected %{y:.1f}<extra>" + name + "</extra>",
                )
            )
        # Direct label at the line end so identity is not color alone.
        fig.add_annotation(
            x=x.iloc[-1], y=t["points"].iloc[-1], text=f"{name}  {t['points'].iloc[-1]:.1f}",
            showarrow=False, xanchor="left", xshift=6, font=dict(size=12),
        )
    fig.update_layout(
        height=300, margin=dict(l=10, r=170, t=10, b=10), hovermode="x unified",
        showlegend=False,  # lines are labeled at their ends; the page caption explains dashes
    )
    fig.update_xaxes(tickvals=ticks, ticktext=labels, showgrid=False, zeroline=False)
    fig.update_yaxes(title_text="Points", gridcolor="rgba(128,128,128,0.15)", zeroline=False)
    return fig


def win_prob_chart(m: pd.DataFrame, xmap: dict, ticks, labels, colors):
    fig = go.Figure()
    home = m[m["home_away"] == "home"].sort_values("snapshot_ts")
    if home.empty or home["win_probability"].isna().all():
        return None
    name = home["team_name"].iloc[0]
    x = home["snapshot_ts"].map(lambda ts: xmap[pd.Timestamp(ts)])
    fig.add_trace(
        go.Scatter(
            x=x, y=home["win_probability"] * 100, mode="lines", name=f"{name} win %",
            line=dict(color=colors[0], width=2),
            hovertemplate="%{y:.0f}%<extra>" + name + " win chance</extra>",
        )
    )
    fig.add_hline(y=50, line=dict(color="rgba(128,128,128,0.5)", width=1, dash="dot"))
    fig.update_layout(height=160, margin=dict(l=10, r=170, t=10, b=10), showlegend=False)
    fig.update_xaxes(tickvals=ticks, ticktext=labels, showgrid=False, zeroline=False)
    fig.update_yaxes(title_text=f"{name} win %", range=[0, 100], gridcolor="rgba(128,128,128,0.15)")
    return fig


# --------------------------------------------------------------------------- page

st.title("MatchupFlow")

weeks = load_weeks()
if weeks.empty:
    st.info("No snapshots yet. The polling job writes data while NFL games are live.")
    st.stop()

seasons = sorted(weeks["season"].unique(), reverse=True)
c1, c2, c3, c4 = st.columns([1, 1, 1, 1])
season = c1.selectbox("Season", seasons)
season_weeks = weeks[weeks["season"] == season]["matchup_period"].tolist()
week = c2.selectbox("Week", season_weeks, format_func=lambda w: f"Week {w}")
show_projection = c3.toggle("Show projections", value=True)
show_wp = c4.toggle("Show win probability", value=False)


@st.fragment(run_every="60s")
def render_week(season: int, week: int, show_projection: bool, show_wp: bool) -> None:
    df = load_week(season, week)
    if df.empty:
        st.info("No snapshots for this week.")
        return
    render_matchups(df, show_projection, show_wp)


def carry_forward(df: pd.DataFrame) -> pd.DataFrame:
    """The job only writes a matchup when its numbers change, so extend each team's
    last value to the newest snapshot. Lines then run to the same point in time."""
    last_ts = df["snapshot_ts"].max()
    latest = df.sort_values("snapshot_ts").groupby("team_id").tail(1)
    stale = latest[latest["snapshot_ts"] < last_ts].assign(snapshot_ts=last_ts)
    return pd.concat([df, stale], ignore_index=True).sort_values("snapshot_ts")


def render_matchups(df: pd.DataFrame, show_projection: bool, show_wp: bool) -> None:
    df = carry_forward(df)
    theme = "dark" if st.context.theme.type == "dark" else "light"
    colors = TEAM_COLORS[theme]
    xmap, ticks, labels = game_time_axis(df["snapshot_ts"])
    last = df["snapshot_ts"].max()
    st.caption(
        f"Solid lines are points scored, dashed lines are ESPN's live projection. "
        f"Last update {last.strftime('%a %b %-d, %-I:%M %p')} ET, refreshes every minute."
    )

    latest = df.sort_values("snapshot_ts").groupby("team_id").tail(1)
    cols = st.columns(2)
    for i, (matchup_id, m) in enumerate(df.groupby("matchup_id", sort=True)):
        lt = latest[latest["matchup_id"] == matchup_id].sort_values("home_away", ascending=False)
        title = "  vs  ".join(
            f"**{r.team_name}** {r.points:.1f}"
            + (f" ({r.projected_live:.1f} proj)" if pd.notna(r.projected_live) else "")
            for r in lt.itertuples()
        )
        with cols[i % 2]:
            st.markdown(title)
            st.plotly_chart(
                matchup_chart(m, xmap, ticks, labels, colors, show_projection),
                width="stretch", key=f"m{matchup_id}",
            )
            if show_wp:
                fig = win_prob_chart(m, xmap, ticks, labels, colors)
                if fig is not None:
                    st.plotly_chart(fig, width="stretch", key=f"wp{matchup_id}")
            players = "  ·  ".join(
                f"{r.team_name}: {r.players_in_play} playing, {r.players_yet_to_play} yet to play"
                for r in lt.itertuples()
            )
            st.caption(players)

    with st.expander("Data table"):
        st.dataframe(
            df.drop(columns=["team_id", "opponent_team_id"]).sort_values(["matchup_id", "snapshot_ts"]),
            width="stretch", hide_index=True,
        )


render_week(int(season), int(week), show_projection, show_wp)
