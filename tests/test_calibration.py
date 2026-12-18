"""Bug 3: weather signals were scored against "up"/"down", so they were always wrong."""
import asyncio

import pytest

from backend.core import settlement
from backend.models.database import Signal, Trade, ensure_schema


def _settle_one(db, monkeypatch, *, market_type, direction, settle_value):
    async def fake_poly(market_id, event_slug=None):
        return True, settle_value

    monkeypatch.setattr(settlement, "fetch_polymarket_resolution", fake_poly)

    sig = Signal(market_ticker="m1", platform="polymarket", market_type=market_type,
                 direction=direction, model_probability=0.6, market_price=0.4,
                 edge=0.2, executed=True)
    db.add(sig)
    db.flush()
    db.add(Trade(market_ticker="m1", platform="polymarket", market_type=market_type,
                 direction=direction, entry_price=0.4, size=40.0, signal_id=sig.id))
    db.commit()

    asyncio.run(settlement.settle_pending_trades(db))
    db.refresh(sig)
    return sig


@pytest.mark.parametrize("direction,settle_value,outcome,correct", [
    ("yes", 1.0, "yes", True),
    ("yes", 0.0, "no", False),
    ("no", 0.0, "no", True),
    ("no", 1.0, "yes", False),
])
def test_weather_signal_outcome_is_yes_no(db, monkeypatch, direction, settle_value, outcome, correct):
    sig = _settle_one(db, monkeypatch, market_type="weather",
                      direction=direction, settle_value=settle_value)
    assert sig.actual_outcome == outcome
    assert sig.outcome_correct is correct
    assert sig.settlement_value == settle_value


@pytest.mark.parametrize("direction,settle_value,outcome,correct", [
    ("up", 1.0, "up", True),
    ("down", 1.0, "up", False),
    ("down", 0.0, "down", True),
])
def test_btc_signal_outcome_is_unchanged(db, monkeypatch, direction, settle_value, outcome, correct):
    sig = _settle_one(db, monkeypatch, market_type="btc",
                      direction=direction, settle_value=settle_value)
    assert sig.actual_outcome == outcome
    assert sig.outcome_correct is correct


def test_existing_weather_calibration_rows_are_repaired(db):
    db.add_all([
        # Recorded by the old code: YES call, YES won, but stored as up / wrong
        Signal(market_ticker="w1", market_type="weather", direction="yes",
               actual_outcome="up", outcome_correct=False, settlement_value=1.0),
        Signal(market_ticker="w2", market_type="weather", direction="yes",
               actual_outcome="down", outcome_correct=False, settlement_value=0.0),
        Signal(market_ticker="w3", market_type="weather", direction="no",
               actual_outcome="down", outcome_correct=False, settlement_value=0.0),
        # BTC rows must be left alone
        Signal(market_ticker="b1", market_type="btc", direction="up",
               actual_outcome="up", outcome_correct=True, settlement_value=1.0),
    ])
    db.commit()

    ensure_schema()
    db.expire_all()

    rows = {s.market_ticker: (s.actual_outcome, s.outcome_correct)
            for s in db.query(Signal).all()}
    assert rows == {
        "w1": ("yes", True),
        "w2": ("no", False),
        "w3": ("no", True),
        "b1": ("up", True),
    }
