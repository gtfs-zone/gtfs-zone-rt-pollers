"""Amtrak live-tracker source.

Wraps the encrypted getTrainsData client (`client.py`) and the shared
`GtfsResolver`, resolving each train to its GTFS trip instance and turning
Amtrak's own per-stop predictions into neutral `StopTimeUpdate`s.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from gtfs_zone_rt_pollers.gtfs import GtfsResolver, fetch_gtfs
from gtfs_zone_rt_pollers.sources.base import Source, StopTimeUpdate, VehicleUpdate

from .client import fetch_trains

if TYPE_CHECKING:
    import httpx

    from gtfs_zone_rt_pollers.config import Config

    from .models import StopTime, Train

log = logging.getLogger(__name__)

_HEADING_DEGREES: dict[str, int] = {
    "N": 0,
    "NE": 45,
    "E": 90,
    "SE": 135,
    "S": 180,
    "SW": 225,
    "W": 270,
    "NW": 315,
}

_MPH_TO_MS = 0.44704


def _heading_to_degrees(heading: str) -> int | None:
    return _HEADING_DEGREES.get(heading.upper())


def _origin_scheduled(train: Train) -> datetime | None:
    """Scheduled datetime of the train's origin; its stops are origin-first."""
    for stop in train.stops:
        dt = stop.departure.scheduled or stop.arrival.scheduled
        if dt is not None:
            return dt
    return None


def _best_epoch(st: StopTime) -> int | None:
    """Actual time if the train has already passed the stop, else the estimate."""
    dt = st.actual or st.estimated
    return int(dt.timestamp()) if dt is not None else None


def _delay_seconds(st: StopTime) -> int | None:
    """Lateness against Amtrak's own scheduled time; positive means late.

    Uses the same actual-then-estimated precedence as `_best_epoch`, so the delay
    always describes the timestamp being published alongside it.
    """
    dt = st.actual or st.estimated
    if dt is None or st.scheduled is None:
        return None
    return int((dt - st.scheduled).total_seconds())


def _build_stop_time_updates(
    train: Train, stop_seqs: dict[str, int]
) -> list[StopTimeUpdate]:
    """Amtrak's own per-stop predictions → neutral StopTimeUpdate list.

    Station codes not present in the resolved trip's GTFS stop list are skipped
    (Amtrak occasionally reports stops the static feed doesn't carry).
    """
    updates: list[StopTimeUpdate] = []
    for stop in train.stops:
        seq = stop_seqs.get(stop.station_code)
        if seq is None:
            continue
        arrival = _best_epoch(stop.arrival)
        departure = _best_epoch(stop.departure)
        if arrival is None and departure is None:
            continue  # scheduled-only stop carries no realtime information
        update = StopTimeUpdate(stop_id=stop.station_code, stop_sequence=seq)
        # Publish the absolute prediction *and* the delay against schedule:
        # GTFS-RT allows both in one StopTimeEvent, and consumers need the delay
        # to show lateness without carrying the static schedule themselves.
        if arrival is not None:
            update.arrival_time = arrival
            update.arrival_delay = _delay_seconds(stop.arrival)
        if departure is not None:
            update.departure_time = departure
            update.departure_delay = _delay_seconds(stop.departure)
        updates.append(update)
    return updates


def _current_stop(
    train: Train, stop_seqs: dict[str, int]
) -> tuple[int, str, str] | None:
    """Where the train is now → (stop_sequence, stop_id, VehicleStopStatus).

    Reuses the per-stop statuses `client.py` already derives from Amtrak's
    postarr/postdep flags. A stop the train has arrived at but not departed is
    where it is standing; otherwise the single `enroute` stop is the one it is
    running towards. The client guarantees these never coexist; it demotes
    `enroute` to `scheduled` as soon as anything is `arrived`.

    None when the train has not started, has finished, or reports a station the
    resolved trip does not carry, the same skip `_build_stop_time_updates`
    makes. Nothing is inferred from position: an unplaceable train is published
    as unplaceable.
    """
    arrived = [s for s in train.stops if s.status == "arrived"]
    if arrived:
        stop, status = arrived[-1], "STOPPED_AT"
    else:
        enroute = next((s for s in train.stops if s.status == "enroute"), None)
        if enroute is None:
            return None
        stop, status = enroute, "IN_TRANSIT_TO"

    seq = stop_seqs.get(stop.station_code)
    if seq is None:
        return None
    return seq, stop.station_code, status


class AmtrakSource(Source):
    name = "amtrak"

    def __init__(self, config: Config) -> None:
        self._config = config
        self._resolver: GtfsResolver | None = None

    async def startup(self, http: httpx.AsyncClient) -> None:
        gtfs_path = await fetch_gtfs(
            self._config.gtfs_url, Path(self._config.gtfs_path), http
        )
        self._resolver = GtfsResolver(gtfs_path)

    @property
    def resolver(self) -> GtfsResolver:
        """The GTFS index built in `startup()`, reused by the alerts poll loop."""
        assert self._resolver is not None, "startup() must run before resolver"
        return self._resolver

    async def fetch(self, http: httpx.AsyncClient) -> list[VehicleUpdate]:
        assert self._resolver is not None, "startup() must run before fetch()"
        resolver = self._resolver
        config = self._config

        trains = await fetch_trains(http)
        if config.route_filter:
            trains = [t for t in trains if t.route in config.route_filter]

        updates: list[VehicleUpdate] = []
        unresolved: list[str] = []
        for train in trains:
            resolved = resolver.resolve(
                train.train_num,
                train.timestamp or datetime.now(UTC),
                origin=_origin_scheduled(train),
            )
            if resolved is None:
                unresolved.append(train.train_num)
                continue
            trip_id, start_date = resolved
            stop_seqs = resolver.stop_sequences(trip_id)
            current = _current_stop(train, stop_seqs)
            updates.append(
                VehicleUpdate(
                    tracker_id=config.tracker_id,
                    # train_num alone is not unique: a >24h daily train has
                    # several concurrent instances of one train_num live at once,
                    # exactly what start_date disambiguates. Pair them for a
                    # unique, stable-per-run, rider-readable vehicle id; the label
                    # stays the bare train number riders recognise.
                    vehicle_id=(
                        f"{train.train_num}:{start_date}"
                        if start_date
                        else train.train_num
                    ),
                    vehicle_label=train.train_num,
                    trip_id=trip_id,
                    start_date=start_date,
                    timestamp=(
                        int(train.timestamp.timestamp()) if train.timestamp else None
                    ),
                    lat=train.lat,
                    lon=train.lon,
                    speed_mps=round(train.speed_mph * _MPH_TO_MS, 4),
                    bearing=_heading_to_degrees(train.heading),
                    route_id=resolver.route_for(trip_id),
                    current_stop_sequence=current[0] if current else None,
                    current_stop_id=current[1] if current else None,
                    current_status=current[2] if current else None,
                    stop_time_updates=_build_stop_time_updates(train, stop_seqs),
                )
            )

        if unresolved:
            # One line for the batch; this used to be one WARNING per train,
            # which buried everything else in the log.
            log.warning(
                "no trip_id for %d/%d trains (e.g. %s)",
                len(unresolved),
                len(trains),
                ", ".join(unresolved[:10]),
            )
        return updates
