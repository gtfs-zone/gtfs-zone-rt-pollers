"""Assign buswhere devices to GTFS trips by position.

A device is scored against every trip on the routes whose snapshots list it:
the distance from the device to where the trip's schedule puts it at some time
tau, plus `_COST_PER_MIN` for each minute between tau and the fix, minimised
over tau within the trip and [fix - `_MAX_LATE`, fix + `_LEAD`]. A trip the bus
already holds may be up to `_HELD_LEAD` ahead. Pairs are then
taken greedily by cost, one device per trip and one trip per device.

State carried between cycles keeps the result stable: a device stays on its
trip while it still fits and has not reached the end, a trip run to its last
stop or released near its end is not handed out again that day (so a bus at a
loop terminus takes the next loop), and a parked bus only takes a trip it is
waiting to start. A loop is only taken at its first stop, or by a bus that has
followed it for `_FOLLOW_TIME`.

A trip held `_DONE_SERVED` stays with its bus through a gap: while the bus is
stale, missing or off the trip, no other bus takes it until the bus takes
another trip or has not been seen for `_HOLD_GONE`. It is run once its bus
stops listing its route for `_LOGOUT`, or for `_OVERRUN` from its scheduled
end on. Until then the bus stays on it. No other bus picks a trip up more than
`_BACKTRACK` behind where it was run to. A parked bus keeps its trip only while
no moving bus fits it better.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from gtfs_zone_rt_pollers.gtfs import distance_m

if TYPE_CHECKING:
    from gtfs_zone_rt_pollers.gtfs import GtfsResolver, TripPath

_MAX_LATE = 75 * 60  # seconds a bus may run behind its trip
_LEAD = 20 * 60  # seconds ahead a laying-over bus may take its next trip
_HELD_LEAD = 35 * 60  # seconds a bus may run ahead on a trip it already holds
_COST_PER_MIN = 50.0  # metres of cost per minute between tau and the fix
_MAX_DIST = 600.0  # metres from the trip's scheduled position
_KEEP_BONUS = 400.0  # metres of cost waived for last cycle's pair
_STEP = 30  # seconds between sampled taus
_STALE = 180  # seconds; older fixes are not assigned
# A device that moved less than _PARK_DIST over _PARK_WINDOW is parked.
_PARK_WINDOW = 600
_PARK_DIST = 150.0
# An earlier fix this far back and this far away fixes the direction of travel.
_BACK_MIN, _BACK_MAX, _BACK_DIST = 60, 300, 150.0
_BACK_SPAN = 1800  # seconds before tau the earlier fix must fit within
# A trip released after this long assigned, within _DONE_NEAR_END of its last
# stop, has been run and is not reassigned.
_DONE_SERVED = 300  # also seconds into its schedule before a logout ends a trip
_DONE_NEAR_END = 600
_KEEP_UNTIL_END = 60  # a kept trip is no longer held this close to its end
_END_DIST = 200.0  # metres from the last stop at which a served trip is done
_HOLD_GONE = 600  # seconds a held trip waits for its bus after its last fix
_LOGOUT = 120  # seconds off the trip's route after which a held trip is run
_BACKTRACK = 600  # seconds behind its furthest tau a trip may be picked up
# buswhere stops listing a route at its last trip's scheduled end, wherever the
# bus is: a route dropped from then on is no logout for `_OVERRUN`.
_OVERRUN = 1800
_LOOP_DIST = 300.0  # metres between the first and last stop of a loop
_START_DIST = 300.0  # metres from its first stop at which a loop is started
# A bus first seen part way round a loop gets it after following it this long,
# over this much of its schedule.
_FOLLOW_TIME, _FOLLOW_TAU = 600, 480
_FOLLOW_OFF = 1200  # seconds off schedule at which that no longer counts

TripKey = tuple[str, str]  # (trip_id, start_date)


@dataclass(frozen=True)
class Fix:
    """One device's newest position this cycle."""

    key: str
    lat: float
    lon: float
    timestamp: int
    route_ids: frozenset[str]


@dataclass(frozen=True)
class _Fit:
    cost: float
    distance: float
    tau: float  # seconds since service midnight


def _fit(
    path: TripPath,
    pos: tuple[float, float],
    t: float,
    back: tuple[float, tuple[float, float]] | None,
    lead: float = _LEAD,
) -> _Fit | None:
    """Best tau for a fix at `t` (seconds since service midnight), or None.

    With `back` (an earlier fix as (t, position)), that fix must lie on the
    trip in the half hour before tau, which rules out a bus running the same
    roads the other way.
    """
    lo, hi = max(path.start, t - _MAX_LATE), min(path.end, t + lead)
    if lo > hi:
        return None
    best: _Fit | None = None
    n = max(1, int((hi - lo) // _STEP))
    for i in range(n + 1):
        tau = lo + (hi - lo) * i / n
        d = distance_m(pos, path.position(tau))
        cost = d + _COST_PER_MIN * abs(t - tau) / 60
        if best is None or cost < best.cost:
            best = _Fit(cost, d, tau)
    assert best is not None
    if best.distance > _MAX_DIST:
        return None
    if back is not None:
        blo = max(path.start, best.tau - _BACK_SPAN)
        m = max(1, int((best.tau - blo) // _STEP))
        nearest = min(
            distance_m(back[1], path.position(blo + (best.tau - blo) * i / m))
            for i in range(m + 1)
        )
        if nearest > _MAX_DIST:
            return None
    return best


def _held_fit(
    path: TripPath,
    pos: tuple[float, float],
    t: float,
    back: tuple[float, tuple[float, float]] | None,
) -> _Fit | None:
    """`_fit` for the trip a bus holds: further ahead only if it fits nowhere else."""
    return _fit(path, pos, t, back) or _fit(path, pos, t, back, _HELD_LEAD)


def _is_loop(path: TripPath) -> bool:
    ends = path.position(path.start), path.position(path.end)
    return distance_m(*ends) <= _LOOP_DIST


class TripAssigner:
    def __init__(self, resolver: GtfsResolver) -> None:
        self._resolver = resolver
        self._history: dict[str, list[tuple[int, tuple[float, float]]]] = {}
        self._prev: dict[str, TripKey] = {}
        self._served: dict[TripKey, float] = {}  # seconds assigned so far
        self._near_end: dict[TripKey, bool] = {}
        self._done: set[TripKey] = set()
        self._finished: dict[str, int] = {}  # device -> fix ts it ended a trip
        self._seen: dict[str, int] = {}  # device -> newest fresh fix ts
        # trip -> (furthest tau assigned, device it was assigned to)
        self._reached: dict[TripKey, tuple[float, str]] = {}
        self._away: dict[str, int] = {}  # device -> first fix off its trip's route
        self._started: set[tuple[str, TripKey]] = set()  # loops begun at their start
        # (device, loop) -> (fix ts, tau) since which the device has followed it
        self._following: dict[tuple[str, TripKey], tuple[int, float]] = {}
        self._last_cycle: float | None = None

    def _observe(self, fix: Fix) -> tuple[bool, tuple[int, tuple[float, float]] | None]:
        """Record the fix; (parked, an earlier (ts, pos) for the direction check)."""
        pos = (fix.lat, fix.lon)
        h = self._history.setdefault(fix.key, [])
        if not h or fix.timestamp > h[-1][0]:
            h.append((fix.timestamp, pos))
        while h and h[0][0] < fix.timestamp - _PARK_WINDOW:
            h.pop(0)
        parked = h[-1][0] - h[0][0] >= _PARK_WINDOW - 120 and all(
            distance_m(p, pos) < _PARK_DIST for _, p in h
        )
        back = next(
            (
                (ts, p)
                for ts, p in reversed(h)
                if _BACK_MIN <= fix.timestamp - ts <= _BACK_MAX
                and distance_m(p, pos) > _BACK_DIST
            ),
            None,
        )
        return parked, back

    def resume(self, held: list[tuple[str, str, str]]) -> None:
        """Take up the (device key, trip_id, start_date) a previous process
        last published.

        Each device keeps its trip as if held since before the restart, at any
        delay. An earlier trip on the same route and shape that ends by the
        time a resumed trip starts was run ahead of it, and is not handed out
        again.
        """
        resolver = self._resolver
        resumed = {(t, d) for _, t, d in held}
        for key, trip_id, start_date in held:
            trip = (trip_id, start_date)
            self._prev[key] = trip
            self._served[trip] = max(self._served.get(trip, 0.0), _DONE_SERVED)
        for trip_id, start_date in resumed:
            route_id = resolver.route_for(trip_id)
            shape_id = resolver.shape_for(trip_id)
            path = resolver.trip_path(trip_id)
            if route_id is None or shape_id is None or path is None:
                continue
            for other in resolver.route_trips_on(route_id, start_date):
                if other == trip_id or (other, start_date) in resumed:
                    continue
                if resolver.shape_for(other) != shape_id:
                    continue
                other_path = resolver.trip_path(other)
                if other_path is not None and other_path.end <= path.start:
                    self._done.add((other, start_date))

    def assign(self, fixes: list[Fix], now: float) -> dict[str, tuple[str, str, str]]:
        """device key -> (trip_id, start_date, route_id) for this cycle."""
        resolver = self._resolver
        now_dt = datetime.fromtimestamp(now, UTC)
        paths: dict[str, TripPath | None] = {}
        bases: dict[str, float] = {}

        def path_of(trip_id: str) -> TripPath | None:
            if trip_id not in paths:
                paths[trip_id] = resolver.trip_path(trip_id)
            return paths[trip_id]

        def base_of(start_date: str) -> float:
            if start_date not in bases:
                bases[start_date] = resolver.service_day_start(start_date)
            return bases[start_date]

        sticky: dict[str, tuple[str, str, str]] = {}
        near_end: dict[tuple[str, TripKey], bool] = {}
        taus: dict[tuple[str, TripKey], float] = {}
        pairs: list[tuple[float, str, str, str, str]] = []
        for fix in fixes:
            if now - fix.timestamp > _STALE:
                continue
            parked, back = self._observe(fix)
            self._seen[fix.key] = max(self._seen.get(fix.key, 0), fix.timestamp)
            pos = (fix.lat, fix.lon)
            prev = self._prev.get(fix.key)
            if prev is not None and self._logged_out(fix, prev):
                # Logged out of the trip's route: whatever is left of it was
                # not run by this bus, and no other bus takes it up late. A
                # trip barely begun was a wrong login, and stays open.
                path = path_of(prev[0])
                tau, _ = self._reached.get(prev, (math.inf, fix.key))
                if path is None or tau >= path.start + _DONE_SERVED:
                    self._done.add(prev)
                del self._prev[fix.key]
                prev = None
            if prev is not None and self._served.get(prev, 0.0) >= _DONE_SERVED:
                path = path_of(prev[0])
                base = base_of(prev[1])
                b = back and (back[0] - base, back[1])
                f = _fit(path, pos, fix.timestamp - base, b) if path else None
                if (
                    path
                    and f
                    and f.tau >= path.end - _KEEP_UNTIL_END
                    and distance_m(pos, path.position(path.end)) <= _END_DIST
                ):
                    # Reached the last stop: the trip is run, and a bus
                    # starting the next loop from here takes that one.
                    self._done.add(prev)
                    self._finished[fix.key] = fix.timestamp
            if back is not None and back[0] < self._finished.get(fix.key, 0):
                back = None  # from the trip the bus has finished
            route_ids = set(fix.route_ids)
            if prev is not None and self._served.get(prev, 0.0) >= _DONE_SERVED:
                route_ids |= {resolver.route_for(prev[0])} - {None}
            for route_id in sorted(route_ids):
                for trip_id, start_date in resolver.route_trips(route_id, now_dt):
                    path = path_of(trip_id)
                    if path is None:
                        continue
                    base = base_of(start_date)
                    trip = (trip_id, start_date)
                    kept = prev == trip
                    if trip in self._done:
                        continue
                    if route_id not in fix.route_ids and not kept:
                        continue
                    t = fix.timestamp - base
                    b = back and (back[0] - base, back[1])
                    f = (_held_fit if kept else _fit)(path, pos, t, b)
                    if not kept and not self._may_start(fix, trip, path, t, f):
                        continue
                    if f is None:
                        continue
                    delay = t - f.tau
                    if parked and not kept and delay > 0:
                        continue  # a parked bus only waits to start a trip
                    reached, by = self._reached.get(trip, (f.tau, fix.key))
                    if by != fix.key and f.tau < reached - _BACKTRACK:
                        continue  # another bus has run that part of the trip
                    taus[(fix.key, trip)] = f.tau
                    # A parked bus holds its trip only against no better fit.
                    hold = kept and not parked
                    if hold and f.tau < path.end - _KEEP_UNTIL_END:
                        sticky[fix.key] = (trip_id, start_date, route_id)
                    near_end[(fix.key, trip)] = f.tau >= path.end - _DONE_NEAR_END
                    cost = f.cost - (_KEEP_BONUS if hold else 0.0)
                    pairs.append((cost, fix.key, trip_id, start_date, route_id))

        # A held trip whose bus fits nothing this cycle waits for it while the
        # bus has been seen in the last `_HOLD_GONE`.
        candidates = {(key, (t, d)) for _, key, t, d, _ in pairs}
        reserved = {
            key: trip
            for key, trip in self._prev.items()
            if (key, trip) not in candidates
            and trip not in self._done
            and self._served.get(trip, 0.0) >= _DONE_SERVED
            and now - self._seen.get(key, 0) <= _HOLD_GONE
        }

        chosen: dict[str, tuple[str, str, str]] = dict(sticky)
        used = {(t, d) for t, d, _ in sticky.values()} | set(reserved.values())
        for _, key, trip_id, start_date, route_id in sorted(pairs):
            if key in chosen or (trip_id, start_date) in used:
                continue
            chosen[key] = (trip_id, start_date, route_id)
            used.add((trip_id, start_date))

        for key in chosen:
            reserved.pop(key, None)  # moved on to another trip
        for key, (trip_id, start_date, _) in chosen.items():
            trip = (trip_id, start_date)
            tau = taus[(key, trip)]
            if tau >= self._reached.get(trip, (tau, key))[0]:
                self._reached[trip] = (tau, key)

        self._account(chosen, reserved, near_end, now)
        self._prune(fixes, now_dt)
        return chosen

    def _may_start(
        self, fix: Fix, trip: TripKey, path: TripPath, t: float, f: _Fit | None
    ) -> bool:
        """Whether the device may take a trip it does not hold.

        Every road a loop uses fits it at some time, so position alone does not
        tell a bus running the loop from one passing through: the bus must have
        been at the first stop, or have followed the loop for a while.
        """
        if not _is_loop(path):
            return True
        key = (fix.key, trip)
        if -_LEAD <= t - path.start <= _MAX_LATE and (
            distance_m((fix.lat, fix.lon), path.position(path.start)) <= _START_DIST
        ):
            self._started.add(key)
        if f is None or abs(t - f.tau) > _FOLLOW_OFF:
            self._following.pop(key, None)
            return f is not None and key in self._started
        since, tau = self._following.setdefault(key, (fix.timestamp, f.tau))
        return key in self._started or (
            fix.timestamp - since >= _FOLLOW_TIME and f.tau - tau >= _FOLLOW_TAU
        )

    def _logged_out(self, fix: Fix, prev: TripKey) -> bool:
        """Whether the device has been off `prev`'s route for `_LOGOUT`."""
        route_id = self._resolver.route_for(prev[0])
        if route_id is None or route_id in fix.route_ids:
            self._away.pop(fix.key, None)
            return False
        since = self._away.setdefault(fix.key, fix.timestamp)
        path = self._resolver.trip_path(prev[0])
        over = path.end + self._resolver.service_day_start(prev[1]) if path else since
        grace = _OVERRUN if since >= over - _KEEP_UNTIL_END else _LOGOUT
        if fix.timestamp - since < grace:
            return False
        del self._away[fix.key]
        return True

    def _account(
        self,
        chosen: dict[str, tuple[str, str, str]],
        reserved: dict[str, TripKey],
        near_end: dict[tuple[str, TripKey], bool],
        now: float,
    ) -> None:
        """Mark released trips done, and carry the pairs to the next cycle."""
        running = {(t, d) for t, d, _ in chosen.values()} | set(reserved.values())
        for trip in set(self._served) - running:
            if self._served.pop(trip) >= _DONE_SERVED and self._near_end.get(trip):
                self._done.add(trip)
        elapsed = now - self._last_cycle if self._last_cycle is not None else 0.0
        for key, (trip_id, start_date, _) in chosen.items():
            trip = (trip_id, start_date)
            self._near_end[trip] = near_end.get((key, trip), False)
            self._served[trip] = self._served.get(trip, 0.0) + elapsed
        self._last_cycle = now
        self._prev = {k: (t, d) for k, (t, d, _) in chosen.items()}
        self._prev.update(reserved)

    def _prune(self, fixes: list[Fix], now_dt: datetime) -> None:
        """Drop state for devices gone quiet and service days already over."""
        seen = {f.key for f in fixes}
        cutoff = now_dt.timestamp() - _PARK_WINDOW
        for key in [k for k in self._history if k not in seen]:
            h = self._history[key]
            if not h or h[-1][0] < cutoff:
                del self._history[key]
                self._finished.pop(key, None)
                self._away.pop(key, None)
        for key in [k for k, ts in self._seen.items() if ts < cutoff - _HOLD_GONE]:
            del self._seen[key]
        oldest = (
            now_dt.astimezone(self._resolver.timezone).date() - timedelta(days=1)
        ).strftime("%Y%m%d")
        self._done = {t for t in self._done if t[1] >= oldest}
        self._near_end = {t: v for t, v in self._near_end.items() if t[1] >= oldest}
        self._reached = {t: v for t, v in self._reached.items() if t[1] >= oldest}
        self._started = {k for k in self._started if k[1][1] >= oldest}
        self._following = {
            k: v for k, v in self._following.items() if k[1][1] >= oldest
        }
