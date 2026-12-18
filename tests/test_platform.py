"""Bug 1: Kalshi weather trades were saved with platform="polymarket"."""
import asyncio
from datetime import date

import pytest
from sqlalchemy import text

import backend.core.weather_signals as weather_signals
from backend.core import scheduler, settlement
from backend.core.weather_signals import WeatherTradingSignal
from backend.data.weather_markets import WeatherMarket
from backend.models.database import Trade, engine, ensure_schema


def _signal(platform: str, market_id: str) -> WeatherTradingSignal:
    market = WeatherMarket(
        slug=market_id, market_id=market_id, platform=platform,
        title=f"test {platform}", city_key="nyc", city_name="New York",
        target_date=date(2026, 12, 20), threshold_f=45.5, metric="high",
        direction="above", yes_price=0.30, no_price=0.72, volume=1000.0,
    )
    return WeatherTradingSignal(
        market=market, model_probability=0.60, market_probability=0.30,
        edge=0.30, direction="yes", suggested_size=50.0,
    )


@pytest.fixture
def fake_weather_scan(monkeypatch):
    signals = [
        _signal("kalshi", "KXHIGHNY-26DEC20-B45.5"),
        _signal("polymarket", "123456"),
    ]

    async def fake_scan():
        return signals

    monkeypatch.setattr(weather_signals, "scan_for_weather_signals", fake_scan)
    return signals


def test_weather_trades_keep_their_market_platform(db, fake_weather_scan):
    asyncio.run(scheduler.weather_scan_and_trade_job())

    trades = {t.market_ticker: t for t in db.query(Trade).all()}
    assert trades["KXHIGHNY-26DEC20-B45.5"].platform == "kalshi"
    assert trades["123456"].platform == "polymarket"
    assert all(t.market_type == "weather" for t in trades.values())


def test_kalshi_weather_trade_settles_through_kalshi(db, monkeypatch):
    calls = []

    async def fake_kalshi(ticker):
        calls.append(("kalshi", ticker))
        return True, 1.0

    async def fake_poly(market_id, event_slug=None):
        calls.append(("polymarket", market_id))
        return False, None

    monkeypatch.setattr(settlement, "_fetch_kalshi_resolution", fake_kalshi)
    monkeypatch.setattr(settlement, "fetch_polymarket_resolution", fake_poly)

    db.add(Trade(market_ticker="KXHIGHNY-26DEC20-B45.5", platform="kalshi",
                 event_slug="KXHIGHNY-26DEC20-B45.5", market_type="weather",
                 direction="yes", entry_price=0.30, size=30.0))
    db.commit()

    settled = asyncio.run(settlement.settle_pending_trades(db))

    assert calls == [("kalshi", "KXHIGHNY-26DEC20-B45.5")]
    assert len(settled) == 1 and settled[0].result == "win"


def test_existing_mislabelled_kalshi_trades_are_repaired(db):
    db.add_all([
        Trade(market_ticker="KXHIGHCHI-26DEC20-T30", platform="polymarket",
              market_type="weather", direction="no", entry_price=0.5, size=10.0),
        Trade(market_ticker="987654", platform="polymarket",
              market_type="weather", direction="yes", entry_price=0.5, size=10.0),
        Trade(market_ticker="KXBTC-ANY", platform="polymarket",
              market_type="btc", direction="up", entry_price=0.5, size=10.0),
    ])
    db.commit()

    ensure_schema()
    db.expire_all()

    by_ticker = {t.market_ticker: t.platform for t in db.query(Trade).all()}
    assert by_ticker == {
        "KXHIGHCHI-26DEC20-T30": "kalshi",   # repaired
        "987654": "polymarket",              # real Polymarket weather market: untouched
        "KXBTC-ANY": "polymarket",           # not a weather trade: untouched
    }
