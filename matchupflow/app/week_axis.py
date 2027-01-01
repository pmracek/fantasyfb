"""A chart x-axis that covers the whole NFL week and stays the same from Tuesday to Monday.

Each stretch of the week with games on is drawn to scale. The dead time between stretches
is collapsed. Labels mark the game windows: TNF, Sat 4pm, Sun 1pm, SNF, MNF and so on.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from zoneinfo import ZoneInfo

import pandas as pd

ET = ZoneInfo("America/New_York")
PREGAME = timedelta(minutes=10)
GAME_LENGTH = timedelta(hours=4)
# Kickoffs this close together share a label (the Sunday 4:05 and 4:25 games).
SAME_WINDOW = timedelta(minutes=60)
# Without a stored NFL schedule: a longer gap between snapshots separates two stretches.
SNAPSHOT_GAP = timedelta(minutes=45)
# Width of the collapsed dead time, in minutes of game time.
GAP_WIDTH_MIN = 25
# Small charts with more windows than this get one label per day.
MAX_SMALL_LABELS = 7

PRIMETIME = {"Thu": "TNF", "Sun": "SNF", "Mon": "MNF"}


def minutes(delta) -> float:
    return delta.total_seconds() / 60


def window_label(ts: pd.Timestamp) -> str:
    day = ts.strftime("%a")
    if ts.hour >= 19 and day in PRIMETIME:
        return PRIMETIME[day]
    return f"{day}<br>{ts.strftime('%-I%p').lower()}"


@dataclass
class WeekAxis:
    blocks: list[tuple[pd.Timestamp, pd.Timestamp, float]]  # start, end, x at start
    windows: list[pd.Timestamp]  # first kickoff of each game window

    def __getitem__(self, ts) -> float:
        """x position of a moment. Times between stretches sit at the end of the earlier one."""
        ts = pd.Timestamp(ts)
        x = 0.0
        for start, end, x0 in self.blocks:
            if ts < start:
                break
            x = x0 + minutes(min(ts, end) - start)
        return x

    def window_of(self, kick) -> int:
        """Index of the game window a kickoff belongs to."""
        kick = pd.Timestamp(kick)
        return max(sum(w <= kick for w in self.windows) - 1, 0)

    @property
    def width(self) -> float:
        start, end, x0 = self.blocks[-1]
        return max(x0 + minutes(end - start), 1.0)

    def ticks(self, small: bool) -> tuple[list[float], list[str]]:
        if small and len(self.windows) > MAX_SMALL_LABELS:
            firsts = {}
            for w in self.windows:
                firsts.setdefault(w.date(), w)
            return [self[w] for w in firsts.values()], [w.strftime("%a") for w in firsts.values()]
        return [self[w] for w in self.windows], [window_label(w) for w in self.windows]


def week_axis(kickoffs, snapshots) -> WeekAxis:
    """Axis for a week from its NFL kickoffs, or from the snapshots if those are unknown."""
    kicks = sorted({pd.Timestamp(k).tz_convert(ET) for k in kickoffs})
    if kicks:
        spans = [(k - PREGAME, k + GAME_LENGTH) for k in kicks]
        windows: list[pd.Timestamp] = []
        for k in kicks:
            if not windows or k - windows[-1] > SAME_WINDOW:
                windows.append(k)
        gap = timedelta(0)
    else:
        spans = [(t, t) for t in sorted({pd.Timestamp(t).tz_convert(ET) for t in snapshots})]
        windows, gap = [], SNAPSHOT_GAP

    merged: list[list[pd.Timestamp]] = []
    for start, end in spans:
        if merged and start - merged[-1][1] <= gap:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])

    blocks, x = [], 0.0
    for start, end in merged:
        blocks.append((start, end, x))
        x += minutes(end - start) + GAP_WIDTH_MIN
    return WeekAxis(blocks, windows or [b[0] for b in blocks])
