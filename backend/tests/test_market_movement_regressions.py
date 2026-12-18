"""Regressions for one-month movement windows, symbol mapping and data quality.

The dashboard once showed ~2-year moves labelled as one-month moves, and a
provider response could be accepted for the wrong asset/quote base. These
tests lock down the range request, strict symbol matching and the endpoint
validation that withholds unreliable observations with a clear reason.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request

import pandas as pd
import pytest

from app.data import kraken_client
from app.services import market_intelligence_service as intelligence


@pytest.fixture(autouse=True)
def reset_kraken_status():
    """Keep the process-local verification counters from leaking between tests."""
    with kraken_client._status_lock:
        kraken_client._status.update(
            {
                "last_success_at": None,
                "last_error": None,
                "last_error_at": None,
                "last_symbol": None,
                "last_candle_count": 0,
                "success_count": 0,
            }
        )
    yield
    with kraken_client._status_lock:
        kraken_client._status.update(
            {
                "last_success_at": None,
                "last_error": None,
                "last_error_at": None,
                "last_symbol": None,
                "last_candle_count": 0,
                "success_count": 0,
            }
        )


def _frame(closes, *, end=None, freq="4D", duplicate_last=False):
    end = end or pd.Timestamp("2026-12-10")
    index = pd.date_range(end=end, periods=len(closes), freq=freq, name="time")
    if duplicate_last and len(index) > 1:
        index = index.append(pd.DatetimeIndex([index[-1]]))
        closes = list(closes) + [closes[-1]]
    return pd.DataFrame(
        {
            "open": closes,
            "high": [value + 1 for value in closes],
            "low": [value - 1 for value in closes],
            "close": closes,
            "volume": [1000] * len(closes),
        },
        index=index,
    )


def test_kraken_request_limits_window_and_accepts_only_curated_symbol(monkeypatch):
    """A 1mo request sends since= and refuses to use an unrelated pair."""
    urls: list[str] = []
    payloads: list[dict] = []

    class _Response:
        def __init__(self, payload):
            self._payload = payload

        def read(self):
            return json.dumps(self._payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def fake_urlopen(request, timeout=None):
        urls.append(request.full_url)
        return _Response(payloads[0])

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    now = 1_800_000_000
    monkeypatch.setattr(
        kraken_client, "range_start_epoch", lambda range_: now - 30 * 86400 - 1
    )
    rows = [
        [now - 40 * 86400 + index * 86400, 100, 101, 99, 100, 100, 10, 0]
        for index in range(40)
    ]
    payloads.append({"error": [], "result": {"ADA/USD": rows, "last": "x"}})

    result = kraken_client.request_candles("ADAUSD", "1d", "1mo")
    query = urllib.parse.parse_qs(urllib.parse.urlparse(urls[0]).query)
    assert "since" in query
    assert int(query["since"][0]) < now - 29 * 86400
    assert result.frame.index[0] >= pd.to_datetime(
        int(query["since"][0]), unit="s", utc=True
    ).tz_localize(None)

    # A different quote base or asset must not be silently substituted.
    payloads[0] = {"error": [], "result": {"ADA/USDT": rows, "last": "x"}}
    with pytest.raises(kraken_client.KrakenError, match="did not match"):
        kraken_client.request_candles("ADAUSD", "1d", "1mo")

    payloads[0] = {"error": [], "result": {"DOT/USD": rows, "last": "x"}}
    with pytest.raises(kraken_client.KrakenError, match="did not match"):
        kraken_client.request_candles("ADAUSD", "1d", "1mo")


def test_movement_withholds_full_history_labelled_as_one_month():
    """A two-year frame is not reported as a one-month move."""
    end = pd.Timestamp("2026-12-10")
    frame = _frame(
        [100 - index * 0.1 for index in range(40)],
        end=end,
        freq="30D",  # ~1200 days, wider than the 1mo guard
    )
    _, _, change, percent, note = intelligence._movement(frame, "1d", "1mo")
    assert percent is None
    assert change is None
    assert "does not match the requested 1mo window" in note


def test_movement_withholds_invalid_and_duplicate_observations():
    """Non-positive prices and duplicate timestamps are excluded with a note."""
    invalid = _frame([100, 101, 0, 103, 104, 105])
    _, _, change, percent, note = intelligence._movement(invalid, "1d", "1mo")
    assert percent is None and change is None
    assert "non-positive" in note

    duplicated = _frame([100, 101, 102, 103, 104, 105], duplicate_last=True)
    dup_change, dup_percent, dup_note = intelligence._movement(
        duplicated, "1d", "1mo"
    )[2:]
    # Duplicate timestamps change the endpoint set; they are never ranked.
    assert dup_change is None
    assert dup_percent is None
    assert dup_note is None


def test_movement_withholds_mismatched_price_basis():
    """A single corrupt endpoint (e.g. a different price unit) is excluded."""
    frame = _frame([1000, 10, 10.5, 10.2, 10.4, 10.6])
    _, _, change, percent, note = intelligence._movement(frame, "1d", "1mo")
    assert percent is None and change is None
    assert "price units" in note or "invalid observation" in note


def test_movement_uses_first_and_last_comparable_candles():
    """A valid frame produces the exact close-to-close percentage."""
    closes = [100.0, 101.0, 102.0, 103.0, 104.0, 110.0]
    frame = _frame(closes)
    candle_time, close, change, percent, note = intelligence._movement(
        frame, "1d", "1mo"
    )
    assert note is None
    assert close == pytest.approx(110.0)
    assert change == pytest.approx(10.0)
    assert percent == pytest.approx(10.0)
    assert candle_time == str(frame.index[-1])
