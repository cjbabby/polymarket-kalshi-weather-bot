"""Small builders for test data. Paper trades only."""
from datetime import date, datetime, timezone, timedelta

from backend.core.signals import TradingSignal
from backend.core.weather_signals import WeatherTradingSignal
from backend.data.btc_markets import BtcMarket
from backend.data.weather_markets import WeatherMarket
from backend.models.database import Trade


def weather_signal(market_id, size=2.0, yes_price=0.30, platform="kalshi", direction="yes"):
    market = WeatherMarket(
        slug=market_id, market_id=market_id, platform=platform, title=market_id,
        city_key="nyc", city_name="New York", target_date=date(2026, 12, 20),
        threshold_f=45.5, metric="high", direction="above",
        yes_price=yes_price, no_price=round(1 - yes_price, 2), volume=1000.0,
    )
    return WeatherTradingSignal(market=market, model_probability=0.6,
                                market_probability=yes_price, edge=0.3,
                                direction=direction, suggested_size=size)


def btc_signal(market_id, size=2.0, up_price=0.45):
    now = datetime.now(timezone.utc)
    market = BtcMarket(slug=f"btc-{market_id}", market_id=market_id, up_price=up_price,
                       down_price=round(1 - up_price, 2), window_start=now,
                       window_end=now + timedelta(minutes=5), volume=1000.0, closed=False)
    return TradingSignal(market=market, model_probability=0.6,
                         market_probability=up_price, edge=0.15,
                         direction="up", suggested_size=size)


def open_trade(db, size, entry=0.5, direction="yes", ticker=None, market_type="weather"):
    t = Trade(market_ticker=ticker or f"open-{size}-{entry}-{direction}-{db.query(Trade).count()}",
              platform="kalshi", market_type=market_type, direction=direction,
              entry_price=entry, size=size)
    db.add(t)
    db.commit()
    return t


def settled_trade(db, pnl, when=None):
    t = Trade(market_ticker=f"settled-{db.query(Trade).count()}", platform="kalshi",
              market_type="weather", direction="yes", entry_price=0.5,
              size=abs(pnl) or 1.0, settled=True, pnl=pnl,
              result="win" if pnl > 0 else "loss",
              settlement_time=when or datetime.utcnow())
    db.add(t)
    db.commit()
    return t
