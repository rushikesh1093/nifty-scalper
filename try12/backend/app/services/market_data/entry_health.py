"""Primary paper entry eligibility. Never used to suppress a protective exit."""
import asyncio


def entry_block(redis_ok, connected, session_valid, delivery, publisher, clock, recovery):
    if redis_ok is not True:
        return "redis_unavailable"
    if connected is not True:
        return "feed_disconnected"
    if session_valid is not True:
        return "session_invalid"
    if delivery.get("stale") is not False:
        return "delivery_stale"
    if publisher.get("running") is not True or publisher.get("degraded") is not False:
        return "publisher_unavailable"
    if clock.get("future_warning"):
        return "future_ticks"
    if clock.get("degraded") is not False or clock.get("state") == "pending":
        return "clock_unverified"
    readiness = clock.get("readiness")
    if readiness is not None and readiness.get("session"):
        outages = delivery.get("outages") or []
        identity = (delivery.get("generation"), outages[-1].get("end") if outages else None)
        if (readiness.get("ready") is not True or delivery.get("awaiting_streams")
                or tuple(readiness.get("delivery") or ()) != identity):
            return "clock_recovering"
    if blocks_live_feed(recovery):
        return "candle_recovery"
    return None


async def primary_entry_block():
    from app.services.cache.redis_client import redis_cache
    from app.services.market_data.market_manager import market_manager
    from app.services.market_data.feed import market_feed
    from app.services.broker.angel_client import _session

    # No login, historical fetch or HTTP loopback in the primary process.
    redis_ok = await asyncio.wait_for(redis_cache.health(), timeout=0.5)
    return entry_block(redis_ok, market_feed.is_connected, _session.is_valid(),
                       market_feed.guard.status(), market_manager.publisher.status(),
                       market_manager.clock.status(), market_manager.recovery)


def blocks_live_feed(recovery):
    """Isolate a deferred comparison only when the stored and cached bars are complete."""
    return any(v.get("error") and (
        v.get("missing") != 0
        or v.get("comparison_only") is not True
        or (v["error"] != "HistoryDeferred" and (
            v["error"] != "HTTPStatusError" or v.get("http_status") not in (408, 429, 500, 502, 503, 504)))
    ) for v in recovery.values())
