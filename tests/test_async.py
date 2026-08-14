"""Direct coverage for _fetch_concurrent (_async.py) -- previously untested.

Uses its own minimal fake handler rather than FakeWLEDClient/conftest's
blob-based fixture, since what's under test here is _fetch_concurrent's
retry/propagation logic itself, independent of Device.
"""

from __future__ import annotations

import pytest
from wled import WLEDConnectionError

from wled_control._async import _fetch_concurrent


class _FakeHandler:
    """Records every request() call. Raises WLEDConnectionError for any uri
    listed in `fail_once` (and consumes that entry so a retry succeeds), or
    the configured exception for any uri listed in `fail_always`."""

    fail_once: set[str] = set()
    fail_always: dict[str, Exception] = {}
    calls: list[str] = []

    def __init__(self, ip):
        self.ip = ip

    async def request(self, uri="", method="GET", data=None):
        _FakeHandler.calls.append(uri)
        if uri in _FakeHandler.fail_always:
            raise _FakeHandler.fail_always[uri]
        if uri in _FakeHandler.fail_once:
            _FakeHandler.fail_once.discard(uri)
            raise WLEDConnectionError(f"simulated connection failure for {uri}")
        return f"result:{uri}"

    async def close(self):
        return None

    @classmethod
    def reset(cls):
        cls.fail_once = set()
        cls.fail_always = {}
        cls.calls = []


@pytest.fixture(autouse=True)
def fake_handler(monkeypatch):
    _FakeHandler.reset()
    monkeypatch.setattr("wled_control._async.WLED", _FakeHandler)
    yield _FakeHandler
    _FakeHandler.reset()


async def test_fetch_concurrent_returns_results_in_order_when_nothing_fails(fake_handler):
    results = await _fetch_concurrent("10.0.0.1", ["/a", "/b", "/c"])
    assert results == ["result:/a", "result:/b", "result:/c"]
    # One request per uri, all concurrent -- no retries needed.
    assert sorted(fake_handler.calls) == ["/a", "/b", "/c"]


async def test_fetch_concurrent_retries_sequentially_after_connection_error(fake_handler):
    # Regression test for the anticipated failure mode: a controller that
    # can't handle simultaneous connections. One uri fails once with
    # WLEDConnectionError -- expect a warning, a sequential retry, and a
    # fully-recovered result set.
    fake_handler.fail_once = {"/b"}

    with pytest.warns(RuntimeWarning, match=r"1/3 concurrent requests failed"):
        results = await _fetch_concurrent("10.0.0.1", ["/a", "/b", "/c"])

    assert results == ["result:/a", "result:/b", "result:/c"]
    # /b was requested twice: once concurrently (failed), once on retry.
    assert fake_handler.calls.count("/b") == 2
    assert fake_handler.calls.count("/a") == 1
    assert fake_handler.calls.count("/c") == 1


async def test_fetch_concurrent_retries_multiple_failed_paths(fake_handler):
    fake_handler.fail_once = {"/a", "/c"}

    with pytest.warns(RuntimeWarning, match=r"2/3 concurrent requests failed"):
        results = await _fetch_concurrent("10.0.0.1", ["/a", "/b", "/c"])

    assert results == ["result:/a", "result:/b", "result:/c"]


async def test_fetch_concurrent_raises_immediately_on_non_connection_error(fake_handler):
    # Anything that isn't the anticipated concurrent-connection failure mode
    # (e.g. a malformed response) should not be retried or warned about --
    # it should propagate straight through.
    fake_handler.fail_always = {"/b": ValueError("malformed response")}

    with pytest.raises(ValueError, match="malformed response"):
        await _fetch_concurrent("10.0.0.1", ["/a", "/b", "/c"])

    # No retry attempted for the non-connection-error failure.
    assert fake_handler.calls.count("/b") == 1


async def test_fetch_concurrent_raises_if_retry_also_fails(fake_handler):
    # A uri that's down for the whole fetch, not just flaky under
    # concurrency, still surfaces as a real error after the retry attempt.
    fake_handler.fail_always = {"/b": WLEDConnectionError("still unreachable")}

    with pytest.warns(RuntimeWarning):
        with pytest.raises(WLEDConnectionError, match="still unreachable"):
            await _fetch_concurrent("10.0.0.1", ["/a", "/b", "/c"])