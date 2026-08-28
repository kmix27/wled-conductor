"""Small async helper shared by Installation's fan-out methods."""

from __future__ import annotations

import asyncio
import logging
from functools import wraps
from wled import WLED

logger = logging.getLogger(__name__)


def gather_await(func):
    """Decorate an async function that returns a list of coroutines; runs
    them all concurrently via ``asyncio.gather`` and returns the results."""

    @wraps(func)
    async def wrapper(*args, **kwargs):
        coroutines = await func(*args, **kwargs)
        return await asyncio.gather(*coroutines)

    return wrapper


def _describe_result(uri: str, r) -> str:
    """One-line summary of a single fetched result, for the diagnostic
    logging below. Kept from the pre-2026-08-27 concurrent-fetch design
    (see ``_fetch_sequential()``'s docstring) -- still useful for
    spotting a wrong-shape response at a glance, even though nothing
    here retries on it anymore; that's the caller's job now."""
    if isinstance(r, Exception):
        return f"{uri} -> {type(r).__name__}: {r}"
    if isinstance(r, dict):
        return f"{uri} -> dict, keys={sorted(r.keys())}"
    if isinstance(r, list):
        return f"{uri} -> list, len={len(r)}"
    return f"{uri} -> {type(r).__name__}"


async def _fetch_sequential(ip: str, uris: list[str]) -> list:
    """Fetch each of ``uris`` from ``ip``, IN ORDER, on one connection.

    Replaces the original ``_fetch_concurrent()`` (2026-08-14 through
    2026-08-26), which fired all ``uris`` at a device SIMULTANEOUSLY.
    Retired 2026-08-27 after three separate real-hardware bug hunts
    turned out to be the same root cause, confirmed via WLED firmware
    source (``wled00/util.cpp``'s ``requestJSONBufferLock()``): every
    ``/json*`` endpoint on one controller shares exactly one JSON
    buffer/lock, so the device was NEVER going to service more than one
    of these requests at a time no matter how they arrived. Concurrent
    fetching bought no real parallelism here -- it only raced sockets for
    a lock that only one could hold, and the losers failed in one of
    three ways, all seen on real hardware: outright rejection
    (``WLEDError(503, {"error": 3})``, ERR_NOBUF -- 100% reproducible on
    ESP8266, whose lock-wait path skips waiting entirely outside a
    yield-safe context), sporadic malformed bodies
    (``WLEDInvalidResponseError``, seen on ESP32), or -- found
    2026-08-27, the one that finally motivated this rewrite -- a
    response that parses fine but is silently missing a key, no
    exception raised at all (ArduinoJson dropping the tail of a shared,
    size-limited JsonDocument under heap pressure). Fetching sequentially
    removes the failure mode at the source instead of detecting and
    retrying around it after the fact. See
    ``wled-journal-2026-08-27-sequential-fetch-simplification.md`` for
    the full history this replaces (including the short-lived
    ``validators``/``max_retries`` retry apparatus this rewrite deletes).

    Order matters for a response WLED builds into a shared, size-limited
    buffer that can be truncated under heap pressure (see
    ``Device.create()``'s own ``/json`` completeness check, in
    ``device.py``) -- list that uri FIRST so it's fetched while the
    device's heap is freshest, before this same call has made it serve
    anything else.

    Does NOT defend against contention from OUTSIDE this call (e.g. the
    WLED app, or another ``wled_control`` call, hitting the same device
    at the same moment) -- that's a real, separate possibility this
    function was never meant to guard against. A single connection can't
    contend with itself, but it can still be genuinely busy from
    elsewhere; ``Installation._create_one()``'s existing outer retry
    (``installation.py``) already covers exactly this class of failure
    (``WLEDConnectionError``/``WLEDInvalidResponseError``) one layer up,
    around the whole ``Device.create()`` attempt.
    """
    h = WLED(ip)
    try:
        results = [await h.request(uri=u, method="GET") for u in uris]
    finally:
        await h.close()
    logger.debug(
        "_fetch_sequential(%s): %s",
        ip,
        "; ".join(_describe_result(u, r) for u, r in zip(uris, results)),
    )
    return results
