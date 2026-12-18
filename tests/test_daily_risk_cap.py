"""The $5 HARD daily risk cap.

    daily risk used = realized net loss today + max possible loss of every open position
    (max possible loss of a paper position = its whole stake)

An order is approved only if its stake fits in what is left of $5; otherwise
it is rejected (never shrunk). Sections follow the Phase 2 requirements.
Paper trading only.
"""
import asyncio
import multiprocessing
import random
import threading
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import func

import backend.core.weather_signals as weather_signals
from backend.api import main as api
from backend.config import settings
from backend.core import risk, scheduler
from backend.core.risk import approve_trade, max_possible_loss, risk_snapshot, trade_lock
from backend.core.settlement import calculate_pnl
from backend.models.database import BotState, SessionLocal, Trade

from tests.factories import btc_signal, open_trade, settled_trade, weather_signal

CAP = 5.0


def run(coro):
    return asyncio.run(coro)


def patch_scans(monkeypatch, btc=(), weather=()):
    async def fake_btc():
        return list(btc)

    async def fake_weather():
        return list(weather)

    monkeypatch.setattr(scheduler, "scan_for_signals", fake_btc)
    monkeypatch.setattr(weather_signals, "scan_for_weather_signals", fake_weather)


def open_stakes(db):
    db.expire_all()
    return db.query(func.coalesce(func.sum(Trade.size), 0.0)).filter(Trade.settled == False).scalar()  # noqa: E712


def risk_used(db, now=None):
    db.expire_all()
    return risk_snapshot(db, now).daily_risk_used


@pytest.fixture
def no_strategy_caps(db):
    """Big bankroll so the strategies' own % caps don't hide the risk cap."""
    db.query(BotState).first().bankroll = 1000.0
    db.commit()


# --- 1 & 5. Total daily risk <= $5; orders that would exceed are REJECTED -----

def test_order_that_would_exceed_cap_is_rejected_not_shrunk(db):
    open_trade(db, 2.0)
    open_trade(db, 2.0)
    d = approve_trade(db, 2.0)
    assert not d.approved and d.size == 0.0 and "would exceed daily risk cap" in d.reason


def test_order_that_exactly_fills_the_cap_is_allowed(db):
    open_trade(db, 2.0)
    open_trade(db, 2.0)
    d = approve_trade(db, 1.0)
    assert d.approved and d.size == 1.0


def test_realized_gains_never_raise_the_budget_above_5(db):
    settled_trade(db, 10.0)           # a great day so far...
    open_trade(db, 2.0)
    open_trade(db, 2.0)
    assert risk_snapshot(db).remaining_daily_risk == pytest.approx(1.0)
    assert not approve_trade(db, 2.0).approved


# --- 2. Realized net losses for the current day -------------------------------

def test_realized_loss_reduces_the_budget(db):
    settled_trade(db, -3.5)                       # $1.50 left
    assert not approve_trade(db, 2.0).approved
    d = approve_trade(db, 1.5)
    assert d.approved and d.size == 1.5


def test_realized_loss_of_5_exhausts_the_budget(db):
    settled_trade(db, -5.0)
    d = approve_trade(db, 0.01)
    assert not d.approved and d.daily_loss_stop and "exhausted" in d.reason


def test_gains_offset_losses_within_the_day(db):
    settled_trade(db, -4.0)
    settled_trade(db, 3.0)            # net -1
    assert risk_snapshot(db).remaining_daily_risk == pytest.approx(4.0)


def test_earlier_days_realized_losses_do_not_count(db):
    settled_trade(db, -10.0, when=datetime.utcnow() - timedelta(days=1))
    assert risk_snapshot(db).remaining_daily_risk == pytest.approx(CAP)


def test_budget_resets_next_utc_day_but_open_positions_still_count(db):
    now = datetime(2026, 12, 18, 15, 0)
    settled_trade(db, -4.0, when=now)
    open_trade(db, 1.0)
    assert approve_trade(db, 0.01, now=now).daily_loss_stop
    tomorrow = now + timedelta(days=1)
    assert risk_snapshot(db, tomorrow).remaining_daily_risk == pytest.approx(4.0)


# --- 3. Every open position reserves its maximum possible loss -----------------

def test_max_possible_loss_is_the_whole_stake():
    for entry in (0.05, 0.5, 0.95):
        t = Trade(direction="yes", entry_price=entry, size=2.0)
        assert max_possible_loss(t) == 2.0
        assert calculate_pnl(t, 0.0) == -2.0      # and that is exactly what a loss costs


def test_open_position_reserves_full_stake_even_when_winning_on_paper(db):
    open_trade(db, 2.0, entry=0.5, direction="yes", ticker="KX-UP")
    risk.record_marks([("KX-UP", 0.95, 0.05)])    # marked well in profit
    assert risk_snapshot(db).open_risk == pytest.approx(2.0)


def test_positions_opened_on_earlier_days_count_in_full(db):
    for _ in range(2):
        t = open_trade(db, 2.0)
        t.timestamp = datetime.utcnow() - timedelta(days=3)
    db.commit()
    assert risk_snapshot(db).remaining_daily_risk == pytest.approx(1.0)


def test_position_with_bad_entry_price_still_reserves_its_stake(db):
    open_trade(db, 2.0, entry=0.0)
    assert risk_snapshot(db).open_risk == pytest.approx(2.0)


# --- 4. Remaining budget = $5 - realized loss - open risk ----------------------

def test_remaining_budget_calculation(db):
    settled_trade(db, -1.0)
    open_trade(db, 2.0)
    snap = risk_snapshot(db)
    assert (snap.realized_loss_today, snap.open_risk) == (1.0, 2.0)
    assert snap.daily_risk_used == pytest.approx(3.0)
    assert snap.remaining_daily_risk == pytest.approx(2.0)


def test_risk_status_endpoint_reports_the_budget(db):
    settled_trade(db, -1.0)
    open_trade(db, 2.0)
    status = run(api.get_risk_status(db=db))
    assert status["daily_loss_limit"] == 5.0
    assert status["daily_risk_used"] == 3.0
    assert status["remaining_daily_risk"] == 2.0
    assert status["simulation_mode"] is True


# --- 6. Pending (in-flight) orders and duplicates ------------------------------

def test_in_flight_order_counts_before_it_is_committed(db):
    """An approved order, flushed but not yet committed, already uses budget."""
    with trade_lock():
        for i, expect in enumerate([True, True, False]):
            d = approve_trade(db, 2.0, market_ticker=f"M{i}")
            assert d.approved is expect
            if d.approved:
                db.add(Trade(market_ticker=f"M{i}", platform="kalshi", market_type="weather",
                             direction="yes", entry_price=0.5, size=d.size))
                db.flush()
        db.commit()
    assert open_stakes(db) == pytest.approx(4.0)


def test_rolled_back_order_releases_its_reservation(db):
    with trade_lock():
        d = approve_trade(db, 2.0, market_ticker="M1")
        db.add(Trade(market_ticker="M1", platform="kalshi", market_type="weather",
                     direction="yes", entry_price=0.5, size=d.size))
        db.flush()
        db.rollback()
    assert risk_snapshot(db).remaining_daily_risk == pytest.approx(CAP)


def test_duplicate_order_on_same_market_is_rejected(db):
    open_trade(db, 1.0, ticker="KX-SAME")
    d = approve_trade(db, 1.0, market_ticker="KX-SAME")
    assert not d.approved and "duplicate" in d.reason


def test_job_then_manual_endpoint_cannot_double_up(db, monkeypatch, no_strategy_caps):
    sig = btc_signal("b1", size=2.0)
    patch_scans(monkeypatch, btc=[sig])
    run(scheduler.scan_and_trade_job())

    async def fake_btc():
        return [sig]

    monkeypatch.setattr(api, "scan_for_signals", fake_btc)
    with pytest.raises(HTTPException) as exc:
        run(api.simulate_trade("b1", db=db))
    assert exc.value.status_code == 409 and "duplicate" in exc.value.detail
    assert db.query(Trade).count() == 1


def test_repeated_scans_do_not_duplicate(db, monkeypatch):
    patch_scans(monkeypatch, weather=[weather_signal("KX-A", size=1.0)])
    for _ in range(3):
        run(scheduler.weather_scan_and_trade_job())
    assert db.query(Trade).count() == 1


# --- 7. Budget exhausted -> stop placing trades -------------------------------

def test_btc_job_stops_when_budget_exhausted(db, monkeypatch):
    settled_trade(db, -5.0)
    patch_scans(monkeypatch, btc=[btc_signal("b1", size=0.5)])
    run(scheduler.scan_and_trade_job())
    assert db.query(Trade).filter(Trade.settled == False).count() == 0  # noqa: E712
    assert any("New trades stopped" in e["message"] for e in scheduler.event_log)


def test_weather_job_stops_when_budget_exhausted(db, monkeypatch):
    open_trade(db, 2.0)
    open_trade(db, 2.0)
    open_trade(db, 1.0)
    patch_scans(monkeypatch, weather=[weather_signal("KX-A", size=0.5)])
    run(scheduler.weather_scan_and_trade_job())
    assert open_stakes(db) == pytest.approx(5.0)
    assert any("New trades stopped" in e["message"] for e in scheduler.event_log)


def test_manual_endpoint_refuses_when_budget_exhausted(db, monkeypatch):
    settled_trade(db, -5.0)

    async def fake_btc():
        return [btc_signal("b1", size=0.5)]

    monkeypatch.setattr(api, "scan_for_signals", fake_btc)
    with pytest.raises(HTTPException) as exc:
        run(api.simulate_trade("b1", db=db))
    assert exc.value.status_code == 409


def test_smaller_order_that_fits_is_still_placed(db, monkeypatch):
    """Rejecting a too-big order doesn't stop a later one that fits."""
    open_trade(db, 2.0)
    open_trade(db, 2.0)
    patch_scans(monkeypatch, weather=[weather_signal("KX-BIG", size=2.0),
                                      weather_signal("KX-SMALL", size=1.0)])
    run(scheduler.weather_scan_and_trade_job())
    db.expire_all()
    assert {t.market_ticker for t in db.query(Trade).all()} >= {"KX-SMALL"}
    assert open_stakes(db) == pytest.approx(5.0)


# --- 8. The $5 cap takes priority over the $20 ceiling -------------------------

def test_cap_wins_even_with_lots_of_ceiling_left(db):
    open_trade(db, 2.0)
    open_trade(db, 2.0)
    snap = risk_snapshot(db)
    assert snap.remaining_exposure == pytest.approx(16.0)
    assert not approve_trade(db, 2.0).approved


def test_ceiling_cannot_be_reached_under_the_cap(db, monkeypatch, no_strategy_caps):
    patch_scans(monkeypatch, weather=[weather_signal(f"KX-{i}", size=2.0) for i in range(3)])
    for _ in range(5):
        run(scheduler.weather_scan_and_trade_job())
    assert open_stakes(db) <= CAP


# --- 9. Both strategies share one budget --------------------------------------

def test_btc_and_weather_jobs_share_the_5_budget(db, monkeypatch, no_strategy_caps):
    patch_scans(monkeypatch,
                btc=[btc_signal("b1", size=2.0), btc_signal("b2", size=2.0)],
                weather=[weather_signal(f"KX-{i}", size=2.0) for i in range(3)])

    async def both():
        await asyncio.gather(scheduler.scan_and_trade_job(),
                             scheduler.weather_scan_and_trade_job())

    run(both())
    assert open_stakes(db) <= CAP
    types = {t.market_type for t in db.query(Trade).all()}
    assert types  # something was placed, and whichever strategy went first, the total held


def test_existing_btc_risk_limits_weather(db, monkeypatch):
    open_trade(db, 2.0, market_type="btc", direction="up")
    open_trade(db, 2.0, market_type="btc", direction="down")
    patch_scans(monkeypatch, weather=[weather_signal("KX-A", size=2.0)])
    run(scheduler.weather_scan_and_trade_job())
    assert db.query(Trade).filter(Trade.market_type == "weather").count() == 0


# --- 10. Multiple trades, pending orders and existing positions can't exceed $5 ---

def _parallel(n, use_python_lock):
    errors = []

    def place(i):
        s = SessionLocal()
        try:
            if use_python_lock:
                with trade_lock():
                    _approve_and_record(s, i)
            else:
                _approve_and_record(s, i)
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)
        finally:
            s.close()

    threads = [threading.Thread(target=place, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors


def _approve_and_record(s, i, size=2.0):
    d = approve_trade(s, size, market_ticker=f"P{i}")
    if d.approved:
        s.add(Trade(market_ticker=f"P{i}", platform="kalshi", market_type="weather",
                    direction="yes", entry_price=0.5, size=d.size))
        s.flush()
    s.commit()


def test_parallel_threads_cannot_exceed_cap(db):
    _parallel(25, use_python_lock=True)
    assert open_stakes(db) == pytest.approx(4.0)   # 2 + 2; the next $2 would exceed


def test_parallel_threads_without_the_python_lock_rely_on_the_db_lock(db):
    """Simulates separate processes, which don't share trade_lock()."""
    _parallel(25, use_python_lock=False)
    assert open_stakes(db) <= CAP


def _child_process(barrier, worker):
    from backend.models import database as d
    d.engine.dispose(close=False)          # don't reuse the parent's connections
    s = d.SessionLocal()
    try:
        barrier.wait(timeout=30)
        for k in range(3):
            _approve_and_record(s, f"{worker}-{k}")
    finally:
        s.close()


def test_separate_processes_cannot_exceed_cap(db):
    ctx = multiprocessing.get_context("fork")
    barrier = ctx.Barrier(6)
    procs = [ctx.Process(target=_child_process, args=(barrier, w)) for w in range(6)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
    assert all(p.exitcode == 0 for p in procs)
    assert open_stakes(db) <= CAP
    assert open_stakes(db) == pytest.approx(4.0)


def test_existing_positions_plus_new_trades_cannot_exceed_cap(db, monkeypatch, no_strategy_caps):
    settled_trade(db, -1.5)                                     # realized today
    t = open_trade(db, 1.0, ticker="KX-OLD")                    # opened earlier
    t.timestamp = datetime.utcnow() - timedelta(days=1)
    db.commit()
    patch_scans(monkeypatch,
                btc=[btc_signal(f"b{i}", size=2.0) for i in range(2)],
                weather=[weather_signal(f"KX-{i}", size=2.0) for i in range(3)])
    run(scheduler.scan_and_trade_job())
    run(scheduler.weather_scan_and_trade_job())
    assert risk_used(db) <= CAP + 1e-9


@pytest.mark.parametrize("seed", range(25))
def test_randomized_days_never_exceed_cap(db, seed):
    """Several simulated days of random orders and settlements, positions
    carried overnight. After every step: realized loss today + open risk <= $5.
    At each day's end everything still open is settled as a loss on that day,
    and the day's realized loss must still be <= $5."""
    rng = random.Random(seed)
    day = datetime(2026, 12, 18, 0, 0)

    def realized_on(d):
        db.expire_all()
        start, end = d, d + timedelta(days=1)
        return sum(t.pnl for t in db.query(Trade).filter(
            Trade.settled == True, Trade.settlement_time >= start,  # noqa: E712
            Trade.settlement_time < end).all())

    n = 0
    for _ in range(4):
        for step in range(40):
            now = day + timedelta(minutes=10 * step + 1)
            if rng.random() < 0.6:
                with trade_lock():
                    n += 1
                    d = approve_trade(db, rng.choice([0.25, 0.5, 1.0, 2.0, 3.0]),
                                      market_ticker=f"R{n}", now=now)
                    if d.approved:
                        db.add(Trade(market_ticker=f"R{n}", platform="kalshi",
                                     market_type=rng.choice(["btc", "weather"]),
                                     direction=rng.choice(["yes", "no"]),
                                     entry_price=rng.choice([0.1, 0.5, 0.9]), size=d.size))
                        db.flush()
                    db.commit()
            else:
                open_ = db.query(Trade).filter(Trade.settled == False).all()  # noqa: E712
                if open_:
                    t = rng.choice(open_)
                    held_side_wins = rng.random() < 0.2          # mostly losers
                    yes_won = held_side_wins == (t.direction in ("yes", "up"))
                    t.pnl = calculate_pnl(t, 1.0 if yes_won else 0.0)
                    t.settled, t.settlement_time = True, now
                    db.commit()
            assert risk_used(db, now) <= CAP + 1e-9
            assert realized_on(day) >= -CAP - 1e-6

        # Worst case for the day: everything open loses before midnight
        end = day + timedelta(hours=23, minutes=59)
        open_ = db.query(Trade).filter(Trade.settled == False).all()  # noqa: E712
        if rng.random() < 0.5:   # sometimes carry positions overnight instead
            for t in open_:
                worst = 0.0 if t.direction in ("yes", "up") else 1.0
                t.pnl, t.settled, t.settlement_time = calculate_pnl(t, worst), True, end
            db.commit()
        assert realized_on(day) >= -CAP - 1e-6
        day += timedelta(days=1)


def test_lock_failure_refuses_to_trade(db, monkeypatch):
    def boom(_db):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(risk, "_lock_risk_state", boom)
    d = approve_trade(db, 1.0)
    assert not d.approved and "refusing to trade" in d.reason
