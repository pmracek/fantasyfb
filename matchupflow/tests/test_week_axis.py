import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from week_axis import ET, week_axis  # noqa: E402

# Week 16 of 2026: games on five straight days.
WEEK16 = [pd.Timestamp(t, tz=ET) for t in (
    "2026-12-24 20:15", "2026-12-25 13:00", "2026-12-25 16:30", "2026-12-25 20:15",
    "2026-12-26 16:30", "2026-12-26 20:00", "2026-12-27 13:00", "2026-12-27 16:05",
    "2026-12-27 16:25", "2026-12-27 20:20", "2026-12-28 20:15",
)]


def test_labels_name_the_game_windows():
    ticks, labels = week_axis(WEEK16, []).ticks(small=False)
    assert labels == ["TNF", "Fri<br>1pm", "Fri<br>4pm", "Fri<br>8pm", "Sat<br>4pm", "Sat<br>8pm",
                      "Sun<br>1pm", "Sun<br>4pm", "SNF", "MNF"]
    assert ticks == sorted(ticks)


def test_small_charts_label_days_in_a_crowded_week():
    assert week_axis(WEEK16, []).ticks(small=True)[1] == ["Thu", "Fri", "Sat", "Sun", "Mon"]


def test_axis_does_not_depend_on_snapshots():
    early = week_axis(WEEK16, WEEK16[:1])
    late = week_axis(WEEK16, WEEK16)
    assert (early.width, early.ticks(False)) == (late.width, late.ticks(False))


def test_times_only_move_right_and_stay_on_the_axis():
    axis = week_axis(WEEK16, [])
    xs = [axis[t] for t in pd.date_range("2026-12-22", "2026-12-30", freq="5min", tz=ET)]
    assert xs == sorted(xs)
    assert xs[0] == 0 and xs[-1] == axis.width


def test_without_a_schedule_the_snapshots_set_the_axis():
    snaps = [pd.Timestamp(t, tz=ET) for t in ("2026-12-24 20:15", "2026-12-24 20:20", "2026-12-27 13:00")]
    axis = week_axis([], snaps)
    assert axis.ticks(False)[1] == ["TNF", "Sun<br>1pm"]
    assert axis[snaps[1]] == 5


def test_kickoffs_map_to_their_window():
    axis = week_axis(WEEK16, [])
    names = [axis.ticks(False)[1][axis.window_of(k)] for k in WEEK16]
    assert names[0] == "TNF" and names[-1] == "MNF"
    assert names[7] == names[8] == "Sun<br>4pm"  # 4:05 and 4:25 share a window
