"""Phase 2 risk restrictions other than the daily cap (see test_daily_risk_cap.py).
Paper trading only."""
import asyncio
import threading
from datetime import date

import pytest
from sqlalchemy import func

import backend.core.weather_signals as weather_signals
from backend.api import main as api
from backend.config import Settings, settings
from backend.core import risk, scheduler
from backend.core.risk import approve_trade, ensure_bot_state, risk_snapshot, trade_lock
from backend.core.signals import calculate_kelly_size
from backend.data.weather import EnsembleForecast
from backend.models.database import BotState, SessionLocal, Trade

from tests.factories import btc_signal, open_trade, settled_trade, weather_signal


def open_exposure(db):
    db.expire_all()
    return db.query(func.coalesce(func.sum(Trade.size), 0.0)).filter(Trade.settled == False).scalar()  # noqa: E712


def patch_scans(monkeypatch, btc=(), weather=()):
    async def fake_btc():
        return list(btc)

    async def fake_weather():
        return list(weather)

    monkeypatch.setattr(scheduler, "scan_for_signals", fake_btc)
    monkeypatch.setattr(weather_signals, "scan_for_weather_signals", fake_weather)


def run(coro):
    return asyncio.run(coro)


# --- Configured limits -------------------------------------------------------

def test_default_limits_match_requirements():
    s = Settings(_env_file=None)
    assert s.SIMULATION_MODE is True
    assert s.INITIAL_BANKROLL == 20.0
    assert s.MAX_TRADE_EXPOSURE == 2.0
    assert s.MAX_TOTAL_EXPOSURE == 20.0
    assert s.DAILY_LOSS_LIMIT == 5.0
    assert s.MIN_TRADE_SIZE <= 0.01
    assert s.MAX_TRADE_SIZE <= 2.0 and s.WEATHER_MAX_TRADE_SIZE <= 2.0


# --- Initial paper bankroll $20 ----------------------------------------------

def test_new_account_starts_with_20(db):
    db.query(BotState).delete()
    db.commit()
    assert ensure_bot_state(db).bankroll == 20.0


def test_reset_restores_20_bankroll(db):
    db.query(BotState).first().bankroll = 9999.0
    open_trade(db, 2.0)
    result = run(api.reset_bot(db=db))
    db.expire_all()
    assert result["new_bankroll"] == 20.0
    assert db.query(BotState).first().bankroll == 20.0


# --- Max $2 per trade --------------------------------------------------------

def test_trade_is_capped_at_2(db):
    d = approve_trade(db, 5.0)
    assert d.approved and d.size == 2.0 and "per-trade" in d.reason


def test_smaller_trade_is_unchanged(db):
    d = approve_trade(db, 1.25)
    assert d.approved and d.size == 1.25 and d.reason == "ok"


def test_weather_job_never_stakes_more_than_2(db, monkeypatch):
    patch_scans(monkeypatch, weather=[weather_signal("KX-A", size=50.0)])
    run(scheduler.weather_scan_and_trade_job())
    assert [t.size for t in db.query(Trade).all()] == [2.0]


# --- $20 total open exposure: a separate ceiling ------------------------------
# With the $5 daily cap in force, open stakes can never reach $20, so the
# ceiling can't bind. To prove it still works on its own, these tests raise
# the daily cap out of the way. test_daily_risk_cap.py proves the $5 cap wins
# with the real settings.

@pytest.fixture
def daily_cap_out_of_the_way(monkeypatch):
    monkeypatch.setattr(settings, "DAILY_LOSS_LIMIT", 1000.0)


def test_ceiling_shrinks_trade_to_fit(db, daily_cap_out_of_the_way):
    for _ in range(19):
        open_trade(db, 1.0)
    d = approve_trade(db, 2.0)
    assert d.approved and d.size == 1.0 and "total open exposure" in d.reason


def test_ceiling_refuses_when_full(db, daily_cap_out_of_the_way):
    for _ in range(10):
        open_trade(db, 2.0)
    d = approve_trade(db, 2.0)
    assert not d.approved and "total open exposure" in d.reason


def test_ceiling_holds_for_one_scan_with_several_signals(db, monkeypatch, daily_cap_out_of_the_way):
    for _ in range(17):
        open_trade(db, 1.0)
    patch_scans(monkeypatch, weather=[weather_signal(f"KX-{i}", size=2.0) for i in range(3)])
    run(scheduler.weather_scan_and_trade_job())
    assert open_exposure(db) == pytest.approx(20.0)


def test_ceiling_holds_for_parallel_threads(db, daily_cap_out_of_the_way):
    def place(i):
        s = SessionLocal()
        try:
            with trade_lock():
                d = approve_trade(s, 2.0, market_ticker=f"T{i}")
                if d.approved:
                    s.add(Trade(market_ticker=f"T{i}", platform="kalshi", market_type="weather",
                                direction="yes", entry_price=0.5, size=d.size))
                    s.flush()
            s.commit()
        finally:
            s.close()

    threads = [threading.Thread(target=place, args=(i,)) for i in range(25)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert open_exposure(db) == pytest.approx(20.0)


def test_settled_trades_do_not_count_as_open_exposure(db):
    for _ in range(10):
        settled_trade(db, 0.5)
    assert risk_snapshot(db).open_exposure == 0.0
    assert approve_trade(db, 2.0).approved


# --- Unrealized P&L (reported; the cap reserves full stakes instead) -----------

def test_unrealized_loss_and_gain_are_reported_separately(db):
    open_trade(db, 2.0, entry=0.5, direction="yes", ticker="KX-LOSE")    # 4 YES contracts
    open_trade(db, 2.0, entry=0.5, direction="no", ticker="KX-WIN")      # 4 NO contracts
    risk.record_marks([("KX-LOSE", 0.0, 1.0), ("KX-WIN", 0.1, 0.9)])
    snap = risk_snapshot(db)
    assert snap.unrealized_pnl == pytest.approx(-0.4)
    assert snap.unrealized_loss == pytest.approx(-2.0)     # gains not netted in
    assert snap.daily_loss == pytest.approx(2.0)


def test_unmarked_position_is_valued_at_cost(db):
    open_trade(db, 2.0, ticker="KX-NOPRICE")
    assert risk_snapshot(db).unrealized_pnl == 0.0


def test_scan_jobs_record_prices_for_open_positions(db, monkeypatch):
    open_trade(db, 2.0, entry=0.5, direction="yes", ticker="KX-HELD")
    patch_scans(monkeypatch, weather=[weather_signal("KX-HELD", yes_price=0.1)])
    run(scheduler.weather_scan_and_trade_job())
    assert risk_snapshot(db).unrealized_loss == pytest.approx(4 * 0.1 - 2.0)


# --- No $10 minimum ----------------------------------------------------------

def test_btc_small_trade_is_not_raised_to_10(db, monkeypatch):
    patch_scans(monkeypatch, btc=[btc_signal("b1", size=0.4)])
    run(scheduler.scan_and_trade_job())
    assert [t.size for t in db.query(Trade).all()] == [0.4]


def test_weather_small_trade_is_not_raised_to_10(db, monkeypatch):
    patch_scans(monkeypatch, weather=[weather_signal("KX-A", size=1.5)])
    run(scheduler.weather_scan_and_trade_job())
    assert [t.size for t in db.query(Trade).all()] == [1.5]


def test_dust_trade_is_skipped_not_rounded_up(db):
    d = approve_trade(db, 0.004)
    assert not d.approved and d.size == 0.0


# --- Sizing from the current bankroll -----------------------------------------

def _forecast():
    highs = [40.0] * 10 + [50.0] * 21  # 21/31 members above 45.5F
    return EnsembleForecast(city_key="nyc", city_name="New York",
                            target_date=date(2026, 12, 20),
                            member_highs=highs, member_lows=[30.0] * 31)


@pytest.mark.parametrize("bankroll", [20.0, 10.0])
def test_weather_signal_sized_from_current_bankroll(db, monkeypatch, bankroll):
    db.query(BotState).first().bankroll = bankroll
    db.commit()

    async def fake_forecast(city_key, target_date=None):
        return _forecast()

    monkeypatch.setattr(weather_signals, "fetch_ensemble_forecast", fake_forecast)
    sig = run(weather_signals.generate_weather_signal(weather_signal("KX-A").market))

    expected = calculate_kelly_size(edge=abs(sig.edge), probability=sig.model_probability,
                                    market_price=sig.market_probability, direction="up",
                                    bankroll=bankroll)
    assert sig.suggested_size == pytest.approx(expected)
    assert 0 < sig.suggested_size <= bankroll * 0.05  # existing 5% Kelly cap, of the live bankroll


def test_btc_signal_bankroll_is_the_live_bankroll(db):
    from backend.core import signals
    db.query(BotState).first().bankroll = 13.0
    db.commit()
    assert signals.current_bankroll() == 13.0


def test_trade_cannot_stake_more_than_uncommitted_bankroll(db):
    db.query(BotState).first().bankroll = 3.0
    db.commit()
    open_trade(db, 2.0)
    d = approve_trade(db, 2.0)
    assert d.approved and d.size == 1.0 and "bankroll" in d.reason


# --- Paper mode only ---------------------------------------------------------

def test_every_trade_refused_if_simulation_mode_is_off(db, monkeypatch):
    monkeypatch.setattr(settings, "SIMULATION_MODE", False)
    d = approve_trade(db, 1.0)
    assert not d.approved and "live trading is not supported" in d.reason

    patch_scans(monkeypatch, btc=[btc_signal("b1", size=1.0)],
                weather=[weather_signal("KX-A", size=1.0)])
    run(scheduler.scan_and_trade_job())
    run(scheduler.weather_scan_and_trade_job())
    assert db.query(Trade).count() == 0
