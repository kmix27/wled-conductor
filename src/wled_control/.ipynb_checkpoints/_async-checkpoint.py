"""Small async helper shared by Installation's fan-out methods."""

from __future__ import annotations

import asyncio
from functools import wraps
import warnings
from wled import WLED, WLEDConnectionError


def gather_await(func):
    """Decorate an async function that returns a list of coroutines; runs
    them all concurrently via ``asyncio.gather`` and returns the results."""

    @wraps(func)
    async def wrapper(*args, **kwargs):
        coroutines = await func(*args, **kwargs)
        return await asyncio.gather(*coroutines)

    return wrapper


async def _fetch_concurrent(ip: str, uris: list[str]) -> list:
    """Fetch each of `uris` from `ip`, each on its own WLED handler, run
    concurrently. If one or more fail with WLEDConnectionError -- the
    expected failure mode when a small embedded web server can't handle
    several simultaneous connections -- retry just those, sequentially, on
    a single connection, and warn instead of raising. Any other exception
    (bad response, unsupported version, etc.) is not this failure mode and
    is raised immediately."""

    async def _get(uri):
        h = WLED(ip)
        try:
            return await h.request(uri=uri, method="GET")
        finally:
            await h.close()

    results = await asyncio.gather(*(_get(u) for u in uris), return_exceptions=True)
    failed = [i for i, r in enumerate(results) if isinstance(r, Exception)]
    if not failed:
        return results

    if not all(isinstance(results[i], WLEDConnectionError) for i in failed):
        raise next(results[i] for i in failed if isinstance(results[i], Exception))

    warnings.warn(
        f"{ip}: {len(failed)}/{len(uris)} concurrent requests failed "
        f"({', '.join(uris[i] for i in failed)}); this controller likely "
        "can't handle simultaneous connections -- retrying sequentially.",
        RuntimeWarning,
    )
    h = WLED(ip)
    try:
        for i in failed:
            results[i] = await h.request(uri=uris[i], method="GET")
    finally:
        await h.close()
    return results