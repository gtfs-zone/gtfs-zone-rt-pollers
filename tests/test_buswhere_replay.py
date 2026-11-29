"""buswhere_replay.py: rt-archive `up` lines replayed into per-device rows."""

import base64
import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path

from test_buswhere import _LOOP_STOPS, _LOOP_TIMES, _LOOP_TRIP, TZ, _write

_MODULE_PATH = Path(__file__).resolve().parent.parent / "scripts" / "buswhere_replay.py"
_spec = importlib.util.spec_from_file_location("buswhere_replay", _MODULE_PATH)
replay_mod = importlib.util.module_from_spec(_spec)
sys.modules["buswhere_replay"] = replay_mod
_spec.loader.exec_module(replay_mod)

# 08:25 local, five minutes past B on the 08:00-09:00 loop.
FIX = int(datetime(2024, 1, 2, 8, 25, tzinfo=TZ).timestamp())


def _snapshot(fix_ts=FIX):
    pos = {"lat": 42.25, "lon": -73.79}
    return {
        "active": True,
        "current": pos,
        "devices": [
            {"device_id": 7, "name": "C7", "position": pos, "updated_at": fix_ts}
        ],
        "stop_eta": {"bwC": 15 * 60 + 180, "bwA": 35 * 60, "bwB": 55 * 60},
    }


def _up(c, name, **fields):
    return {
        "k": "raw",
        "c": c,
        "t": c,
        "feed": "up",
        "name": name,
        "url": f"https://bw/{name}",
        **fields,
    }


def test_polls_replay_to_one_row_per_device(tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCE", "buswhere")
    monkeypatch.setenv("INGEST_TRACKER_ID", "replay")
    src = replay_mod.BuswhereSource(replay_mod.Config())
    (tmp_path / "stops.txt").write_text(_LOOP_STOPS)
    src._set_resolver(_write(tmp_path, _LOOP_TRIP, _LOOP_TIMES))
    src._routes = {"loop": "R", "other": "R"}
    src._stops = {"bwA": "A", "bwB": "B", "bwC": "C"}

    body = base64.b64encode(json.dumps(_snapshot()).encode()).decode()
    lines = [
        {"k": "start", "t": FIX},
        _up(FIX, "loop", status=200, b64=body),
        _up(FIX, "other", status=302),
        {"k": "raw", "c": FIX, "feed": "vp", "url": "http://x/vp", "status": 200},
        _up(FIX + 15, "loop", status=200, same=True),
        _up(FIX + 15, "other", error="ConnectError('refused')"),
    ]

    polls = list(replay_mod.polls(lines))
    assert [(c, sorted(s)) for c, s in polls] == [
        (FIX, ["loop", "other"]),
        (FIX + 15, ["loop"]),
    ]
    assert polls[0][1]["other"] == []

    rows = [row for c, s in polls for row in replay_mod.replay(src, c, s)]
    assert [(r["c"], r["slugs"], r["outcome"]) for r in rows] == [
        (FIX, ["loop"], "published"),
        (FIX + 15, ["loop"], "published"),
    ]
    assert rows[0]["trip_id"] == "LOOP"
    assert rows[0]["start_date"] == "20240102"
    assert rows[0]["n_stu"] == 2  # C and the terminus A; B is next loop
    assert rows[0]["device_id"] == "7"

    # A later poll carrying an older fix is not published.
    older = replay_mod.parse_snapshot(_snapshot(FIX - 60))
    (row,) = replay_mod.replay(src, FIX + 30, {"loop": older})
    assert row["outcome"] == "older"


def test_segments_sort_continuations_after_their_hour():
    paths = [Path("d/13.b.jsonl.zst"), Path("d/14.jsonl.zst"), Path("d/13.jsonl.zst")]
    assert sorted(paths, key=replay_mod._segment_order) == [
        Path("d/13.jsonl.zst"),
        Path("d/13.b.jsonl.zst"),
        Path("d/14.jsonl.zst"),
    ]
