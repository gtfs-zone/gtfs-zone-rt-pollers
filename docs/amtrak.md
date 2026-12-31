# amtrak source

Decrypts Amtrak's getTrainsData feed (`maps.amtrak.com`) and resolves each
train by train number and origin departure (`GtfsResolver.resolve()`).

## Upstream quirks

- getTrainsData can freeze: it keeps answering 200 with the same snapshot, so
  no train's `LastValTS` or position changes. On 2026-11-22 this lasted from
  07:27 to 08:56 UTC. The poller republishes the frozen snapshot and reports
  the upstream healthy. TIDES dedupes pings by vehicle and fix time, so the
  freeze shows as zero vehicles there.
- Fixes arrive in batches (most trains share a few `LastValTS` values), so
  fresh pings per minute swing between roughly all trains and half of them
  even when the feed is healthy.
- A train is listed as `TrainState: Predeparture` before it leaves, usually
  from about 30 minutes ahead and for hours when it is delayed or starts
  partway. `LastValTS` is then the planned departure minus 15 minutes, the
  position is the origin station's and `Velocity` is null. None of it is a
  measurement, so the poller publishes the train's trip update with a null
  timestamp and no vehicle position until it departs.
- A short body sometimes decrypts to an empty string; `fetch_trains` retries
  up to 5 times.

## Static GTFS

The default `GTFS_URL` is gtfs-zone/amtrak-gtfs, Amtrak's feed with fixes
applied. Amtrak starts every calendar on its publish day, so a train that left
its origin the day before has no active service on its service date and
`resolve()` falls through to the next day's instance, colliding with it. The
mirror moves those calendars back. trip_ids are Amtrak's.

## Rider alerts

`sources/amtrak/alerts.py` scrapes www.amtrak.com/service-alerts-and-notices
hourly. Akamai answers 403 to clients without a browser TLS fingerprint
(headers alone are not enough), so the scrape uses curl_cffi impersonating
Firefox. Detail pages are fetched one at a time and reused for 6 hours.
Each scrape reports to the Gatus endpoint `GATUS_ALERTS_ENDPOINT_KEY`: failure
when the list page cannot be fetched or parses to zero alerts.
