"""Async helpers: concurrent fan-out and sequential per-device fetching."""

from __future__ import annotations

import asyncio
import logging
from functools import wraps
from wled import WLED

from wled_conductor.log import TRACE

logger = logging.getLogger(__name__)


def gather_await(func):
    """Run the coroutines an async function returns, concurrently.

    The decorated function returns a list of coroutines (one per device,
    typically); the wrapper awaits them with `asyncio.gather()`.

    Args:
        func: An async function returning a list of coroutines.

    Returns:
        An async function returning the gathered results, in order.
    """

    @wraps(func)
    async def wrapper(*args, **kwargs):
        coroutines = await func(*args, **kwargs)
        return await asyncio.gather(*coroutines)

    return wrapper


def _describe_result(uri: str, r) -> str:
    """Summarize one fetched result in a line, for debug logging.

    Args:
        uri: The endpoint fetched.
        r: The result (or exception).

    Returns:
        E.g. `"/json -> dict, keys=[...]"`.
    """
    if isinstance(r, Exception):
        return f"{uri} -> {type(r).__name__}: {r}"
    if isinstance(r, dict):
        return f"{uri} -> dict, keys={sorted(r.keys())}"
    if isinstance(r, list):
        return f"{uri} -> list, len={len(r)}"
    return f"{uri} -> {type(r).__name__}"


async def _fetch_sequential(ip: str, uris: list[str]) -> list:
    """Fetch several endpoints from one device, in order, on one connection.

    Every `/json*` endpoint on a controller shares a single JSON buffer
    lock, so concurrent requests to one device gain nothing and fail in
    ways seen on real hardware: 503 `ERR_NOBUF` rejections (ESP8266),
    malformed bodies (ESP32), or a response silently missing a key under
    heap pressure. Fetching sequentially avoids all three.

    List an endpoint whose response can be truncated under heap pressure
    (`/json`) first, so it's served while the heap is freshest.

    Args:
        ip: The controller's IP address or hostname.
        uris: The endpoints to fetch, in order.

    Returns:
        The parsed responses, in `uris` order.

    Raises:
        WLEDError: If a request fails. Contention from outside this call
            (e.g. the WLED app) isn't retried here; `Installation.create()`
            retries connection failures around `Device.create()`.
    """
    h = WLED(ip)
    try:
        results = [await h.request(uri=u, method="GET") for u in uris]
    finally:
        await h.close()
    logger.log(
        TRACE,
        "_fetch_sequential(%s): %s",
        ip,
        "; ".join(_describe_result(u, r) for u, r in zip(uris, results)),
    )
    return results
