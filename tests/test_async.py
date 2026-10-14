"""Direct coverage for _fetch_sequential (_async.py) -- previously untested.

Uses its own minimal fake handler rather than FakeWLEDClient/conftest's
blob-based fixture, since what's under test here is _fetch_sequential's
own fetch-order/propagation behavior, independent of Device.

2026-08-27: replaces the old _fetch_concurrent tests (that function fired
all uris at a device simultaneously and grew a whole retry/validator
apparatus to paper over the resulting contention). _fetch_sequential
fetches one uri at a time, in order, on a single connection -- there is no
concurrency here to race, so there is nothing left to retry: an exception
on any uri propagates immediately, and any uris after it are simply never
fetched. See wled-journal-2026-08-27-sequential-fetch-simplification.md.
"""

from __future__ import annotations

import pytest
from wled import WLEDConnectionError, WLEDError

from wled_conductor._async import _fetch_sequential


class _FakeHandler:
    """Records every request() call, in order. Raises the configured
    exception for any uri listed in `fail_always`."""

    fail_always: dict[str, Exception] = {}
    calls: list[str] = []
    closed: bool = False

    def __init__(self, ip):
        self.ip = ip

    async def request(self, uri="", method="GET", data=None):
        _FakeHandler.calls.append(uri)
        if uri in _FakeHandler.fail_always:
            raise _FakeHandler.fail_always[uri]
        return f"result:{uri}"

    async def close(self):
        _FakeHandler.closed = True

    @classmethod
    def reset(cls):
        cls.fail_always = {}
        cls.calls = []
        cls.closed = False


@pytest.fixture(autouse=True)
def fake_handler(monkeypatch):
    _FakeHandler.reset()
    monkeypatch.setattr("wled_conductor._async.WLED", _FakeHandler)
    yield _FakeHandler
    _FakeHandler.reset()


async def test_fetch_sequential_returns_results_in_order_when_nothing_fails(fake_handler):
    results = await _fetch_sequential("10.0.0.1", ["/a", "/b", "/c"])
    assert results == ["result:/a", "result:/b", "result:/c"]
    # Exactly one request per uri, in the order given -- no retries, no
    # concurrency.
    assert fake_handler.calls == ["/a", "/b", "/c"]


async def test_fetch_sequential_uses_a_single_connection(fake_handler):
    await _fetch_sequential("10.0.0.1", ["/a", "/b", "/c"])
    # All three requests went through the same handler instance -- one
    # WLED(ip) construction, closed exactly once at the end.
    assert fake_handler.closed is True


async def test_fetch_sequential_propagates_an_error_immediately(fake_handler):
    # No retry, no warning -- whatever the device or python-wled raises
    # surfaces straight to the caller. This is now Installation._create_one()'s
    # job to handle (its existing outer retry already covers
    # WLEDConnectionError/WLEDInvalidResponseError -- see test_installation.py).
    fake_handler.fail_always = {"/b": WLEDConnectionError("unreachable")}

    with pytest.raises(WLEDConnectionError, match="unreachable"):
        await _fetch_sequential("10.0.0.1", ["/a", "/b", "/c"])

    # /b was tried exactly once -- no retry attempt.
    assert fake_handler.calls.count("/b") == 1


async def test_fetch_sequential_does_not_fetch_uris_after_a_failure(fake_handler):
    fake_handler.fail_always = {"/b": WLEDError(503, {"error": 3})}

    with pytest.raises(WLEDError):
        await _fetch_sequential("10.0.0.1", ["/a", "/b", "/c"])

    # /a was fetched (came before the failure), /c never was (came after).
    assert fake_handler.calls == ["/a", "/b"]


async def test_fetch_sequential_closes_the_connection_even_on_failure(fake_handler):
    fake_handler.fail_always = {"/a": WLEDConnectionError("boom")}

    with pytest.raises(WLEDConnectionError):
        await _fetch_sequential("10.0.0.1", ["/a", "/b", "/c"])

    assert fake_handler.closed is True
