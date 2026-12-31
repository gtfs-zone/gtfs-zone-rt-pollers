## v0.10.2 (2026-12-31)

### Fix

- **amtrak**: publish no position before a train departs

## v0.10.1 (2026-12-26)

### Fix

- **buswhere**: keep buses on their trip and off loops they only cross

## v0.10.0 (2026-12-05)

### Feat

- **buswhere**: resume trips at startup and tighten trip handover

## v0.9.0 (2026-11-30)

### Feat

- **amtrak**: report the rider alerts scrape to its own Gatus endpoint

## v0.8.1 (2026-11-30)

### Fix

- **amtrak**: fetch rider alerts with a browser TLS fingerprint

## v0.8.0 (2026-11-30)

### Feat

- **amtrak**: resolve against the gtfs-zone/amtrak-gtfs mirror

## v0.7.0 (2026-11-29)

### Feat

- **buswhere**: replay archived route snapshots per device

### Fix

- **buswhere**: hand a bus at a loop terminus to the next trip

### Refactor

- **buswhere**: port the replay script to the position assigner

## v0.6.0 (2026-11-25)

### Feat

- **buswhere**: assign buses to trips by position
- **buswhere**: map stops for A AM, Philmont, Copake and Saturday shopping

## v0.5.0 (2026-11-22)

### Feat

- TRIP_UPDATES=off posts positions only

## v0.4.5 (2026-11-13)

### Fix

- **amtrak**: read LastValTS in the train's local zone

## v0.4.4 (2026-10-31)

### Fix

- **buswhere**: keep one device per trip
- **buswhere**: resolve a bus between trips to the route's next trip

## v0.4.3 (2026-10-31)

### Fix

- **buswhere**: poll the A AM, Saturday shopping, Philmont and Copake routes

## v0.4.2 (2026-10-26)

### Fix

- **amtrak**: retry getTrainsData bodies that decrypt to an empty payload
- **deps**: upgrade packages with published security advisories

## v0.4.1 (2026-10-16)

### Fix

- **hudsonlink**: keep a reused journey id on every date it runs
- **buswhere**: use raw.githubusercontent.com for the default Columbia County GTFS URL

## v0.4.0 (2026-10-06)

### Feat

- report upstream health to Gatus heartbeats

## v0.3.1 (2026-10-06)

### Fix

- **hudsonlink**: warn once per trip on upstream 5xx status errors

## v0.3.0 (2026-10-06)

### Feat

- **hudsonlink**: add Hudson Link source

## v0.2.2 (2026-10-02)

### Fix

- **deps**: bump anyio past CVE-2026-63374

## v0.2.1 (2026-10-01)

## v0.2.0 (2026-10-01)

### BREAKING CHANGE

- the module is now gtfs_zone_rt_pollers

### Feat

- **publish**: batch the ingest calls and require a vehicle_id
- **amtrak**: fetch full alert detail pages for descriptions
- **amtrak**: scrape rider alerts and sync them to cafe-car
- **sources**: publish where the vehicle is along its trip
- **ingest**: publish a public per-vehicle id, distinct from the credential
- map the Albany commuter D PM run
- replace --wait with a --watch loop that captures routes as they wake
- map the Albany commuter PM run stops
- map the Albany commuter PM run
- add --wait to the buswhere map builder
- add BuswhereSource (Columbia County)
- add buswhere→GTFS ID map generator and fixture
- add route-window trip resolution to GtfsResolver
- resolve trip instances by start_date, emit route_id
- emit Amtrak per-stop trip-updates via ingest; drop MQTT
- publish Amtrak positions to cafe-car ingest API over HTTP
- wire GtfsResolver into publish pipeline
- add GtfsResolver to map train_num to trip_id
- implement main polling loop with MQTT reconnect (phase 4)
- implement MQTT publisher (phase 3)
- implement Amtrak API client and data models (phase 2)
- add dependencies and project skeleton (phase 1)
- copier copy

### Fix

- **buswhere**: map the Albany Greenport and Columbiaville timepoints
- **buswhere**: correct guessed slug for the Albany A AM candidate route
- **buswhere**: attribute each device to the route it is running
- possibly fix buswhere stop matching
- **buswhere**: stop treating buswhere's device name as a unique vehicle id
- fix buswhere up a bit
- **amtrak**: read Velocity for speed and parse 12-hour LastValTS
- tolerate non-numeric stop_eta values and isolate buswhere route failures
- anchor GTFS service day in agency timezone, publish delays
- fix date cmp
- username in topics

### Refactor

- rename the package to gtfs-zone-rt-pollers
- extract Source abstraction, thin publish layer
