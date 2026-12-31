import asyncio
import hashlib
import json
import logging
import re
from base64 import b64decode
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7
from tzfpy import get_tz

from gtfs_zone_rt_pollers.sources.base import UpstreamError

from .models import StopTime, Train, TrainStop

log = logging.getLogger(__name__)

_ROUTES_URL = "https://maps.amtrak.com/rttl/js/RoutesList.json"
_ROUTES_V_URL = "https://maps.amtrak.com/rttl/js/RoutesList.v.json"
_TRAINS_URL = "https://maps.amtrak.com/services/MapDataService/trains/getTrainsData"

_MASTER_SEGMENT = 88

# getTrainsData sometimes returns a short body that decrypts to "".
_EMPTY_ATTEMPTS = 5
_EMPTY_RETRY_DELAY = 1.0

_crypto_cache: dict | None = None

_TZ_MAP = {
    "P": "America/Los_Angeles",
    "M": "America/Denver",
    "C": "America/Chicago",
    "E": "America/New_York",
}

# Slack for clock skew when rejecting LastValTS readings that land after the poll.
_FUTURE_SLACK = timedelta(seconds=120)

# LastValTS is 12-hour with an AM/PM suffix ("8/2/2026 9:45:39 AM"); the Station*
# sub-JSON dates are 24-hour zero-padded ("07/31/2026 08:25:00").
_DATE_FORMATS = ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y %H:%M:%S")


async def _get_crypto_initializers(client: httpx.AsyncClient) -> dict:
    global _crypto_cache
    if _crypto_cache is not None:
        return _crypto_cache

    routes = (await client.get(_ROUTES_URL)).json()
    master_zoom = sum(r.get("ZoomLevel", 0) or 0 for r in routes)

    crypto_data = (await client.get(_ROUTES_V_URL)).json()
    public_key: str = crypto_data["arr"][master_zoom]
    salt = bytes.fromhex(crypto_data["s"][len(crypto_data["s"][0])])
    iv = bytes.fromhex(crypto_data["v"][len(crypto_data["v"][0])])

    _crypto_cache = {"public_key": public_key, "salt": salt, "iv": iv}
    return _crypto_cache


def _derive_key(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha1", password.encode(), salt, 1000, dklen=16)


def _aes_decrypt(ciphertext_b64: str, key: bytes, iv: bytes) -> str:
    ciphertext = b64decode(ciphertext_b64)
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    unpadder = PKCS7(128).unpadder()
    return (unpadder.update(padded) + unpadder.finalize()).decode()


def _zone_at(lon: float, lat: float) -> str:
    """IANA zone at a point; Eastern when the point is outside any land zone."""
    name = get_tz(lon, lat)
    if not name or name.startswith("Etc/"):
        return "America/New_York"
    return name


def _fix_time(
    last_val: str, lon: float, lat: float, stops: list[TrainStop], now: datetime
) -> datetime | None:
    """Read LastValTS, whose zone Amtrak does not state.

    It is usually the zone at the train's position, but some trains stamp
    Eastern, and near a zone line the zone of the last or next stop. Each
    candidate is tried and the latest reading not after the poll wins; when
    all land in the future, the zone at the position is used.
    """
    geo = _zone_at(lon, lat)
    zones = [geo, "America/New_York"]
    passed = [s for s in stops if s.status in ("departed", "arrived")]
    upcoming = [s for s in stops if s.status not in ("departed", "arrived")]
    zones += [s.timezone for s in passed[-1:] + upcoming[:1]]
    readings = [_parse_local(last_val, z) for z in dict.fromkeys(zones)]
    past = [r for r in readings if r is not None and r <= now + _FUTURE_SLACK]
    return max(past) if past else readings[0]


def _parse_date(ugly_date: str | None, tz: str) -> datetime | None:
    return _parse_local(ugly_date, _TZ_MAP.get(tz.upper(), "America/New_York"))


def _parse_local(ugly_date: str | None, zone_name: str) -> datetime | None:
    if not ugly_date:
        return None
    zone = ZoneInfo(zone_name)
    for fmt in _DATE_FORMATS:
        try:
            local = datetime.strptime(ugly_date, fmt).replace(tzinfo=zone)
        except ValueError:
            continue
        return local.astimezone(ZoneInfo("UTC"))
    raise ValueError(f"unrecognized date format: {ugly_date!r}")


def _parse_stop(station_json: str, tz_hint: str = "E") -> TrainStop | None:
    data = json.loads(station_json)
    code: str = data.get("code", "")
    if code == "CBN":
        return None
    tz = data.get("tz", tz_hint)

    arrival = StopTime(
        scheduled=_parse_date(data.get("scharr"), tz),
        estimated=_parse_date(data.get("estarr"), tz),
        actual=_parse_date(data.get("postarr"), tz),
    )
    departure = StopTime(
        scheduled=_parse_date(data.get("schdep"), tz),
        estimated=_parse_date(data.get("estdep"), tz),
        actual=_parse_date(data.get("postdep"), tz),
    )

    return TrainStop(
        station_code=code,
        timezone=_TZ_MAP.get(tz.upper(), "America/New_York"),
        status="",
        arrival=arrival,
        departure=departure,
    )


def _parse_feature(feature: dict, now: datetime) -> Train | None:
    geometry = feature.get("geometry")
    if not geometry or not geometry.get("coordinates"):
        return None

    lon, lat = geometry["coordinates"]
    props = feature["properties"]

    # Parse stops from Station1..N keys
    station_keys = sorted(
        [k for k in props if re.match(r"^Station\d{1,2}$", k) and props[k]],
        key=lambda k: int(re.sub(r"\D", "", k)),
    )
    stops: list[TrainStop] = []
    for key in station_keys:
        stop = _parse_stop(props[key])
        if stop is not None:
            stops.append(stop)

    # Infer stop statuses (mirror JS logic)
    if stops and stops[0].status == "":
        for i, stop in enumerate(stops):
            data = json.loads(props[station_keys[i]])
            first = i == 0
            if first and not data.get("postdep"):
                stop.status = "scheduled"
            elif data.get("postdep"):
                stop.status = "departed"
            elif data.get("postarr"):
                stop.status = "arrived"
            else:
                stop.status = "enroute"

    if stops and stops[0].status == "scheduled":
        for s in stops:
            s.status = "scheduled"

    if any(s.status == "arrived" for s in stops):
        for s in stops:
            if s.status == "enroute":
                s.status = "scheduled"

    enroute_idx = next((i for i, s in enumerate(stops) if s.status == "enroute"), -1)
    if enroute_idx >= 0:
        for s in stops[enroute_idx + 1 :]:
            s.status = "scheduled"

    last_val = props.get("LastValTS")
    if props.get("TrainState") == "Predeparture":
        # LastValTS is the planned departure minus 15 minutes and the position
        # is the origin station's, so there is no fix to date.
        timestamp = None
    elif last_val:
        try:
            timestamp = _fix_time(last_val, lon, lat, stops, now) or now
        except ValueError:
            timestamp = now
    else:
        timestamp = now

    return Train(
        train_num=str(props.get("TrainNum", "")),
        route=str(props.get("RouteName", "")),
        heading=str(props.get("Heading", "")),
        lat=lat,
        lon=lon,
        speed_mph=float(props.get("Velocity") or 0),
        timestamp=timestamp,
        stops=stops,
    )


class EmptyTrainsData(UpstreamError):
    """getTrainsData decrypted to an empty payload on every attempt."""


async def _fetch_plaintext(client: httpx.AsyncClient, crypto: dict) -> str:
    salt: bytes = crypto["salt"]
    iv: bytes = crypto["iv"]

    blob: str = (await client.get(_TRAINS_URL)).text

    private_key_cipher = blob[-_MASTER_SEGMENT:]
    ciphertext = blob[:-_MASTER_SEGMENT]

    key1 = _derive_key(crypto["public_key"], salt)
    private_key = _aes_decrypt(private_key_cipher, key1, iv).split("|")[0]

    key2 = _derive_key(private_key, salt)
    return _aes_decrypt(ciphertext, key2, iv)


async def fetch_trains(client: httpx.AsyncClient) -> list[Train]:
    crypto = await _get_crypto_initializers(client)

    for attempt in range(1, _EMPTY_ATTEMPTS + 1):
        plaintext = await _fetch_plaintext(client, crypto)
        if plaintext.strip():
            break
        if attempt < _EMPTY_ATTEMPTS:
            log.warning(
                "getTrainsData empty (attempt %d/%d), retrying",
                attempt,
                _EMPTY_ATTEMPTS,
            )
            await asyncio.sleep(_EMPTY_RETRY_DELAY)
    else:
        raise EmptyTrainsData(f"getTrainsData empty after {_EMPTY_ATTEMPTS} attempts")

    geojson = json.loads(plaintext)

    now = datetime.now(UTC)
    trains: list[Train] = []
    for feature in geojson.get("features", []):
        train = _parse_feature(feature, now)
        if train is not None:
            trains.append(train)
    return trains
