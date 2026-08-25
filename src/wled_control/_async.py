"""Small async helper shared by Installation's fan-out methods."""

from __future__ import annotations

import asyncio
from functools import wraps
import warnings
from wled import WLED, WLEDConnectionError, WLEDError, WLEDInvalidResponseError


def gather_await(func):
    """Decorate an async function that returns a list of coroutines; runs
    them all concurrently via ``asyncio.gather`` and returns the results."""

    @wraps(func)
    async def wrapper(*args, **kwargs):
        coroutines = await func(*args, **kwargs)
        return await asyncio.gather(*coroutines)

    return wrapper


def _is_buffer_contention(exc: Exception) -> bool:
    """True for the class of failures caused by firing more than one JSON
    request at a single WLED controller at once.

    Confirmed via WLED firmware source (``wled00/util.cpp``'s
    ``requestJSONBufferLock()``): every ``/json*`` endpoint on one
    controller shares exactly one JSON buffer/lock, so concurrent requests
    to the SAME device race for it -- this isn't just a risk of a slow or
    dropped TCP connection, it's an architectural one-request-at-a-time
    constraint on every chip. See
    ``wled-journal-2026-08-25-baseline-compat-fixes-designed.md`` for the
    full firmware-source citation and a real 8-controller fleet-probe
    confirmation.

    - ``WLEDConnectionError``: the embedded web server refused/reset a
      simultaneous connection outright (the original, already-handled
      case).
    - ``WLEDError(503, {"error": 3})``: WLED's own ``ERR_NOBUF`` -- "JSON
      buffer was not released in time" -- sent when the lock is still held
      and the requester's (chip-dependent) wait budget expired. Confirmed
      the IMMEDIATE, dominant failure mode on ESP8266 (its lock-wait path
      skips waiting entirely outside a yield-safe context) -- 3/3 of the
      user's real ESP8266 controllers, 100% reproduction, every fleet-probe
      run.
    - ``WLEDInvalidResponseError``: a malformed/truncated JSON body -- the
      other known symptom of the same race, seen sporadically on ESP32
      (which mostly tolerates concurrent requests via a 250ms semaphore
      wait, but not always) -- the pre-existing open item this also closes.
    """
    if isinstance(exc, (WLEDConnectionError, WLEDInvalidResponseError)):
        return True
    if isinstance(exc, WLEDError) and len(exc.args) == 2:
        status, body = exc.args
        if status == 503 and isinstance(body, dict) and body.get("error") == 3:
            return True
    return False


async def _fetch_concurrent(ip: str, uris: list[str]) -> list:
    """Fetch each of `uris` from `ip`, each on its own WLED handler, run
    concurrently. WLED serializes ALL ``/json*`` access through one buffer
    per device (see ``_is_buffer_contention()``'s docstring) -- concurrent
    requests to one device are inherently a race, not just an optimization
    that might strain a small web server. If one or more fail in a way
    that looks like buffer-lock contention, retry just those, sequentially,
    on a single connection -- which cannot contend with itself -- and warn
    instead of raising. Any other exception (bad response for an unrelated
    reason, unsupported version, etc.) is not this failure mode and is
    raised immediately."""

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

    if not all(_is_buffer_contention(results[i]) for i in failed):
        raise next(results[i] for i in failed if isinstance(results[i], Exception))

    warnings.warn(
        f"{ip}: {len(failed)}/{len(uris)} concurrent requests failed "
        f"({', '.join(uris[i] for i in failed)}); WLED serializes all "
        "JSON requests through one buffer per device (confirmed via "
        "firmware source) -- retrying sequentially.",
        RuntimeWarning,
    )
    h = WLED(ip)
    try:
        for i in failed:
            results[i] = await h.request(uri=uris[i], method="GET")
    finally:
        await h.close()
    return results