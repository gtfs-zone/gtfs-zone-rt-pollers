#!/usr/bin/env python3
"""Replay archived buswhere snapshots through BuswhereSource, one row per device.

Input is rt-archive raw segments for columbia-county: each poll's `up` lines
hold the buswhere route snapshots, keyed by slug in `name`. Each poll is run
through `BuswhereSource._cycle` (device dedup, position-based trip assignment,
update building) with the clock at the poll time, and every device seen becomes
one JSON line on stdout:

    c, device_id, slugs, vehicle_name, lat, lon, fix_ts,
    trip_id, start_date, n_stu, outcome

`outcome` is one of:
    published    assigned to trip_id; n_stu stop time updates; fix_ts is the
                 newest fix across `slugs`
    no_trip      no trip fit the fix
    stale        the fix was older than the assigner accepts
    older        the fix was older than one already published

A dormant (302), inactive or empty slug adds no rows.

Segments live in the raw bucket under raw/columbia-county/<YYYY-MM-DD>/, e.g.

    rclone copy garage:rt-archive/raw/columbia-county/2026-11-20/ seg/

Usage:
    uv run --with zstandard python scripts/buswhere_replay.py gtfs.zip seg/* >rows.jsonl
    duckdb -c "select trip_id, outcome, count(*) from 'rows.jsonl' group by all"
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from gtfs_zone_rt_pollers.config import Config
from gtfs_zone_rt_pollers.gtfs import GtfsResolver
from gtfs_zone_rt_pollers.sources.buswhere.assign import _STALE
from gtfs_zone_rt_pollers.sources.buswhere.client import parse_snapshot
from gtfs_zone_rt_pollers.sources.buswhere.source import BuswhereSource, _device_key

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from gtfs_zone_rt_pollers.sources.base import VehicleUpdate
    from gtfs_zone_rt_pollers.sources.buswhere.client import BuswhereObservation

# rt-archive compresses with window_log=27.
_MAX_WINDOW = 1 << 27


def read_lines(path: Path) -> Iterator[dict[str, Any]]:
    """A segment's JSON lines; `.zst` files are decompressed."""
    with path.open("rb") as fh:
        if path.suffix == ".zst":
            import zstandard

            dctx = zstandard.ZstdDecompressor(max_window_size=_MAX_WINDOW)
            texts = io.TextIOWrapper(dctx.stream_reader(fh), encoding="utf-8")
        else:
            texts = io.TextIOWrapper(fh, encoding="utf-8")
        for text in texts:
            try:
                yield json.loads(text)
            except ValueError:
                continue  # a line cut off by a crash


def polls(lines: Iterable[dict[str, Any]]) -> Iterator[tuple[float, dict]]:
    """(c, {slug: observations}) per poll, from its `up` lines.

    A 302 or non-JSON body is an empty route, as in `fetch_route`; a request
    error or other status leaves the slug out, as a failed fetch does.
    """
    last_b64: dict[str, str] = {}
    current: tuple[float, dict] | None = None
    for line in lines:
        if line.get("k") != "raw" or line.get("feed") != "up":
            continue
        if line.get("same"):
            line["b64"] = last_b64.get(line["url"], "")
        elif "b64" in line:
            last_b64[line["url"]] = line["b64"]
        if current is None or line["c"] != current[0]:
            if current is not None:
                yield current
            current = (line["c"], {})
        status = line.get("status")
        if status in (301, 302, 303, 307, 308):
            current[1][line["name"]] = []
        elif status == 200:
            try:
                data = json.loads(base64.b64decode(line.get("b64", "")))
            except ValueError:
                data = None
            current[1][line["name"]] = parse_snapshot(data) if data else []
    if current is not None:
        yield current


def _source(gtfs: Path) -> BuswhereSource:
    os.environ.setdefault("SOURCE", "buswhere")
    os.environ.setdefault("INGEST_TRACKER_ID", "replay")
    src = BuswhereSource(Config())
    src._set_resolver(GtfsResolver(gtfs))
    return src


def replay(src: BuswhereSource, c: float, snapshots: dict) -> list[dict[str, Any]]:
    """Rows for one poll, run through `BuswhereSource._cycle` at time `c`."""
    devices: dict[str, tuple[BuswhereObservation, set[str]]] = {}
    for slug, observations in snapshots.items():
        for obs in observations:
            key = _device_key(slug, obs)
            best, slugs = devices.get(key, (obs, set()))
            slugs.add(slug)
            if obs.timestamp > best.timestamp:
                best = obs
            devices[key] = (best, slugs)
    last_sent = dict(src._last_sent)

    src._clock = lambda: c
    published: dict[str, VehicleUpdate] = {
        u.vehicle_id: u for u in src._cycle(snapshots)
    }

    rows: list[dict[str, Any]] = []
    for key, (obs, slugs) in devices.items():
        row = _row(c, key, sorted(slugs), obs)
        update = published.get(key)
        if update is not None:
            row.update(
                trip_id=update.trip_id,
                start_date=update.start_date,
                fix_ts=update.timestamp,
                n_stu=len(update.stop_time_updates),
                outcome="published",
            )
        elif obs.timestamp < last_sent.get(key, 0):
            row["outcome"] = "older"
        elif c - obs.timestamp > _STALE:
            row["outcome"] = "stale"
        else:
            row["outcome"] = "no_trip"
        rows.append(row)
    return rows


def _row(
    c: float, key: str, slugs: list[str], obs: BuswhereObservation
) -> dict[str, Any]:
    return {
        "c": c,
        "device_id": key,
        "slugs": slugs,
        "vehicle_name": obs.vehicle_name,
        "lat": obs.lat,
        "lon": obs.lon,
        "fix_ts": obs.timestamp,
        "trip_id": None,
        "start_date": None,
        "n_stu": None,
        "outcome": None,
    }


def _segment_order(path: Path) -> tuple[str, str, str]:
    """Time order: HH.jsonl.zst before its continuations HH.b..., HH.c..."""
    parts = path.name.split(".")
    suffix = parts[1] if len(parts) > 2 and parts[1] != "jsonl" else ""
    return str(path.parent), parts[0], suffix


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("gtfs", type=Path, help="Columbia County GTFS zip")
    parser.add_argument("segments", type=Path, nargs="+", help="raw segment files")
    args = parser.parse_args(argv)

    src = _source(args.gtfs)
    paths = sorted(args.segments, key=_segment_order)
    lines = (line for path in paths for line in read_lines(path))
    out = sys.stdout
    for c, snapshots in polls(lines):
        for row in replay(src, c, snapshots):
            out.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    main()
