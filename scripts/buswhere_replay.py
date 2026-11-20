#!/usr/bin/env python3
"""Replay archived buswhere snapshots through BuswhereSource, one row per device.

Input is rt-archive raw segments for columbia-county: each poll's `up` lines
hold the buswhere route snapshots, keyed by slug in `name`. Each poll is run
through the same attribution, trip resolution and one-per-trip steps as the live
poller, and every device seen becomes one JSON line on stdout:

    c, slug, device_id, vehicle_name, lat, lon, fix_ts,
    owner_slug, trip_id, start_date, n_stu, outcome

`outcome` is one of:
    published    kept; n_stu is the number of stop time updates it carried
    not_owned    attributed to `owner_slug` instead (an echo from another route)
    no_trip      no scheduled trip on the route matched the fix time
    dropped_dup  resolved to a trip another device on the route won

A slug missing from a poll's rows had no bus: dormant (302), inactive, or no
devices.

Segments live in the raw bucket under raw/columbia-county/<YYYY-MM-DD>/, e.g.

    rclone copy garage:rt-archive/raw/columbia-county/2026-11-24/ seg/

Usage:
    uv run --with zstandard python scripts/buswhere_replay.py gtfs.zip seg/* >rows.jsonl
    duckdb -c "select slug, outcome, count(*) from 'rows.jsonl' group by all"
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from gtfs_zone_rt_pollers.config import Config
from gtfs_zone_rt_pollers.gtfs import GtfsResolver
from gtfs_zone_rt_pollers.sources.buswhere.client import parse_snapshot
from gtfs_zone_rt_pollers.sources.buswhere.source import BuswhereSource, _attribute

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
    src._resolver = GtfsResolver(gtfs)
    return src


def replay(src: BuswhereSource, c: float, snapshots: dict) -> list[dict[str, Any]]:
    """Rows for one poll, following `BuswhereSource.fetch` step by step."""
    owned = _attribute(snapshots)
    owner_of: dict[int, str] = {}
    for slug, observations in owned.items():
        for o in observations:
            if o.device_id is not None:
                owner_of.setdefault(o.device_id, slug)

    rows: list[dict[str, Any]] = []
    built: list[tuple[dict[str, Any], VehicleUpdate]] = []
    for slug, observations in snapshots.items():
        mine = {id(o) for o in owned[slug]}
        for obs in observations:
            row = _row(c, slug, obs)
            rows.append(row)
            if id(obs) not in mine:
                row.update(outcome="not_owned", owner_slug=owner_of.get(obs.device_id))
                continue
            now = (
                datetime.fromtimestamp(obs.timestamp, tz=UTC)
                if obs.timestamp
                else datetime.fromtimestamp(c, tz=UTC)
            )
            update = src._build(slug, obs, now)
            if update is None:
                row["outcome"] = "no_trip"
                continue
            row.update(trip_id=update.trip_id, start_date=update.start_date)
            built.append((row, update))

    kept = {id(u) for u in src._one_per_trip([u for _, u in built])}
    for row, update in built:
        if id(update) in kept:
            row.update(outcome="published", n_stu=len(update.stop_time_updates))
        else:
            row["outcome"] = "dropped_dup"
    return rows


def _row(c: float, slug: str, obs: BuswhereObservation) -> dict[str, Any]:
    return {
        "c": c,
        "slug": slug,
        "device_id": obs.device_id,
        "vehicle_name": obs.vehicle_name,
        "lat": obs.lat,
        "lon": obs.lon,
        "fix_ts": obs.timestamp,
        "owner_slug": slug,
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
