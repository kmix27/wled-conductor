"""Direct coverage for _fetch_concurrent (_async.py) -- previously untested.

Uses its own minimal fake handler rather than FakeWLEDClient/conftest's
blob-based fixture, since what's under test here is _fetch_concurrent's
retry/propagation logic itself, independent of Device.
"""

from __future__ import annotations

import pytest
from wled import WLEDConnectionError, WLEDError, WLEDInvalidResponseError

from wled_control._async import _fetch_concurrent


class _FakeHandler:
    """Records every request() call. Raises WLEDConnectionError for any uri
    listed in `fail_once` (and consumes that entry so a retry succeeds), the
    configured exception for any uri listed in `fail_always`, or the
    configured exception for any uri listed in `fail_once_with` (consumed
    after one raise, like `fail_once` but with a caller-chosen exception)."""

    fail_once: set[str] = set()
    fail_once_with: dict[str, Exception] = {}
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
        if uri in _FakeHandler.fail_once_with:
            raise _FakeHandler.fail_once_with.pop(uri)
        return f"result:{uri}"

    async def close(self):
        return None

    @classmethod
    def reset(cls):
        cls.fail_once = set()
        cls.fail_once_with = {}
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


# --- 2026-08-25: WLED serializes ALL /json* access through one buffer per
# device (confirmed via firmware source -- see
# wled-journal-2026-08-25-baseline-compat-fixes-designed.md). Real fleet
# data showed this surfacing as two failure shapes _fetch_concurrent didn't
# previously recognize as the same "retry sequentially" case: ESP8266's
# immediate WLEDError(503, {"error": 3}) (100% reproduction, 3/3 real
# controllers) and ESP32's sporadic WLEDInvalidResponseError (a pre-existing
# open item). Both should now trigger the same sequential-retry fallback
# WLEDConnectionError already gets.

async def test_fetch_concurrent_retries_sequentially_after_json_buffer_busy_error(fake_handler):
    # Regression test for the real ESP8266 failure mode: WLED's ERR_NOBUF
    # (503, {"error": 3}) -- "JSON buffer was not released in time" --
    # confirmed via firmware source and reproduced on all 3 of the user's
    # real ESP8266 controllers. Must be treated the same as
    # WLEDConnectionError: retry sequentially, don't raise.
    fake_handler.fail_once_with = {"/b": WLEDError(503, {"error": 3})}

    with pytest.warns(RuntimeWarning, match=r"1/3 concurrent requests failed"):
        results = await _fetch_concurrent("10.0.0.1", ["/a", "/b", "/c"])

    assert results == ["result:/a", "result:/b", "result:/c"]
    assert fake_handler.calls.count("/b") == 2


async def test_fetch_concurrent_retries_sequentially_after_invalid_response_error(fake_handler):
    # Regression test for the pre-existing, previously-unaddressed ESP32
    # open item: sporadic truncated/malformed JSON during concurrent
    # fetches. Now recognized as the same underlying buffer-contention
    # class as WLEDConnectionError, not left to fail the whole
    # Device.create() call.
    fake_handler.fail_once_with = {"/b": WLEDInvalidResponseError("truncated JSON body")}

    with pytest.warns(RuntimeWarning, match=r"1/3 concurrent requests failed"):
        results = await _fetch_concurrent("10.0.0.1", ["/a", "/b", "/c"])

    assert results == ["result:/a", "result:/b", "result:/c"]
    assert fake_handler.calls.count("/b") == 2


async def test_fetch_concurrent_does_not_retry_unrelated_wled_error(fake_handler):
    # Not every WLEDError is buffer contention -- e.g. a 401 (settings PIN
    # required) or a 503 with a DIFFERENT error code than ERR_NOBUF (3)
    # must still propagate immediately, not be silently retried/swallowed
    # as if it were a concurrency artifact.
    fake_handler.fail_always = {"/b": WLEDError(401, {"error": "denied"})}

    with pytest.raises(WLEDError):
        await _fetch_concurrent("10.0.0.1", ["/a", "/b", "/c"])

    # No retry attempted -- this isn't the buffer-contention failure shape.
    assert fake_handler.calls.count("/b") == 1


async def test_fetch_concurrent_does_not_retry_503_with_different_error_code(fake_handler):
    # Same status code as the real ERR_NOBUF case, but a different error
    # body -- must not be misclassified as buffer contention just because
    # the status happens to match.
    fake_handler.fail_always = {"/b": WLEDError(503, {"error": 8})}  # ERR_NORAM, unrelated

    with pytest.raises(WLEDError):
        await _fetch_concurrent("10.0.0.1", ["/a", "/b", "/c"])

    assert fake_handler.calls.count("/b") == 1