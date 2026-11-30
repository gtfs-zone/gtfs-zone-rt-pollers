import asyncio
import logging

import httpx

from gtfs_zone_rt_pollers.config import Config
from gtfs_zone_rt_pollers.heartbeat import Heartbeat
from gtfs_zone_rt_pollers.publisher import publish, publish_alerts
from gtfs_zone_rt_pollers.sources.base import Source

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)


def build_source(config: Config) -> Source:
    if config.source == "amtrak":
        from gtfs_zone_rt_pollers.sources.amtrak import AmtrakSource

        return AmtrakSource(config)
    if config.source == "buswhere":
        from gtfs_zone_rt_pollers.sources.buswhere import BuswhereSource

        return BuswhereSource(config)
    if config.source == "hudsonlink":
        from gtfs_zone_rt_pollers.sources.hudsonlink import HudsonLinkSource

        return HudsonLinkSource(config)
    raise ValueError(
        f"unknown SOURCE {config.source!r} (expected amtrak|buswhere|hudsonlink)"
    )


async def _poll_loop(config: Config, source: Source, http: httpx.AsyncClient) -> None:
    heartbeat = Heartbeat(config)
    while True:
        try:
            try:
                updates = await source.fetch(http)
            except Exception as exc:
                await heartbeat.report(http, False, repr(exc))
                raise
            # Reported before publishing: an rt-api failure is not upstream's.
            await heartbeat.report(http, True)
            positions, trip_updates = await publish(config, http, updates)
            # Report what actually shipped, not what upstream returned: vehicles
            # whose trip_id won't resolve are dropped by the source.
            log.info(
                "%s: %d vehicles → %d positions, %d trip-updates published",
                source.name,
                len(updates),
                positions,
                trip_updates,
            )
        except Exception as exc:
            # httpx timeouts stringify to "", which made this log line blank.
            # %r always carries the exception type.
            log.error("poll cycle failed: %r", exc)
        await asyncio.sleep(config.poll_interval)


async def _alerts_poll_loop(
    config: Config, source: Source, http: httpx.AsyncClient
) -> None:
    """Scrape+sync amtrak.com's rider alerts page, on its own slower cadence.

    A courtesy scrape of a marketing site, not a live tracker, so no reason to
    hit it as often as `_poll_loop` hits the live train feed.
    """
    from curl_cffi.requests import AsyncSession

    from gtfs_zone_rt_pollers.sources.amtrak import AmtrakSource
    from gtfs_zone_rt_pollers.sources.amtrak.alerts import (
        IMPERSONATE,
        build_alerts,
        fetch_html,
    )

    if not isinstance(source, AmtrakSource):
        return

    heartbeat = Heartbeat(config, config.gatus_alerts_endpoint_key or "")
    detail_cache: dict[str, tuple[float, str]] = {}
    async with AsyncSession(
        impersonate=IMPERSONATE, timeout=config.http_timeout
    ) as scraper:
        while True:
            try:
                try:
                    html = await fetch_html(scraper)
                    alerts = await build_alerts(
                        html,
                        source.resolver,
                        config.amtrak_agency_id,
                        scraper,
                        detail_cache,
                    )
                    # Amtrak always lists some alerts; none means the page
                    # layout changed under the selectors.
                    if not alerts:
                        raise ValueError("alerts page parsed to zero alerts")
                except Exception as exc:
                    await heartbeat.report(http, False, repr(exc))
                    raise
                await heartbeat.report(http, True)
                count = await publish_alerts(config, http, alerts)
                log.info("alerts: %d scraped, %d synced", len(alerts), count)
            except Exception as exc:
                log.error("alerts poll cycle failed: %r", exc)
            await asyncio.sleep(config.alerts_poll_interval)


async def main() -> None:
    config = Config()
    source = build_source(config)
    log.info("starting source %s, trip updates %s", source.name, config.trip_updates)
    try:
        async with httpx.AsyncClient(timeout=config.http_timeout) as http:
            await source.startup(http)
            await asyncio.gather(
                _poll_loop(config, source, http),
                _alerts_poll_loop(config, source, http),
            )
    except asyncio.CancelledError:
        log.info("shutting down")


if __name__ == "__main__":
    asyncio.run(main())
