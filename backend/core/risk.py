"""
Paper-trading risk controls, shared by every strategy.

Every new trade must be approved by approve_trade() while the caller holds
trade_lock(), and saved (added + flushed) before the lock is released. That
keeps "check limits" and "record the trade" one step, so trades placed at the
same time (the BTC and weather jobs, the manual endpoint) cannot together
exceed a limit.

Limits (backend/config.py):
  MAX_TRADE_EXPOSURE  max dollars staked on one trade
  MAX_TOTAL_EXPOSURE  max dollars staked across all open trades
  DAILY_LOSS_LIMIT    hard cap on how much can be lost in one UTC day
  bankroll            a trade can't stake more cash than is uncommitted

Hard daily loss cap. The bot never exits a position early, so the most an
open trade can still lose is its whole stake. The worst loss still possible
today is therefore

    worst_case_daily_loss = open exposure - today's realized P&L

(today's realized P&L = trades settled today (UTC), gains and losses
netted). A trade is only allowed if, with its stake added, the worst case
stays <= DAILY_LOSS_LIMIT. Every open position counts in full, including
ones opened on earlier days, so even if all of them lose today the day's
realized loss cannot exceed the cap.

daily_loss (realized today + unrealized losses on open positions at the
latest scanned prices; unrealized gains not counted) is what has been lost
so far. It is reported, and at the cap it stops new trades outright; the
worst-case rule above is what makes the cap hard.

The bot only ever paper-trades: nothing here places an order, and every
trade is refused if SIMULATION_MODE is false.
"""
import logging
import math
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Dict, Iterable, Optional, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.config import settings
from backend.core.settlement import contract_quantity
from backend.models.database import BotState, PositionMark, SessionLocal, Trade

logger = logging.getLogger("trading_bot")

_trade_lock = threading.RLock()
_EPS = 1e-9


@contextmanager
def trade_lock():
    """Hold while approving and saving trades. Process-wide."""
    with _trade_lock:
        yield


def ensure_bot_state(db: Session) -> BotState:
    """Return the bot state, creating it with INITIAL_BANKROLL for a new account."""
    state = db.query(BotState).first()
    if state is None:
        state = BotState(bankroll=settings.INITIAL_BANKROLL, total_trades=0,
                         winning_trades=0, total_pnl=0.0, is_running=True)
        db.add(state)
        db.commit()
    return state


def current_bankroll(db: Optional[Session] = None) -> float:
    """The paper account's current bankroll (falls back to INITIAL_BANKROLL)."""
    own = db is None
    db = db or SessionLocal()
    try:
        state = db.query(BotState).first()
        return float(state.bankroll) if state else settings.INITIAL_BANKROLL
    except Exception as e:
        logger.warning(f"Could not read bankroll, using INITIAL_BANKROLL: {e}")
        return settings.INITIAL_BANKROLL
    finally:
        if own:
            db.close()


# ---------------------------------------------------------------------------
# Marking open positions to market
# ---------------------------------------------------------------------------

def record_marks(prices: Iterable[Tuple[str, float, float]]) -> None:
    """
    Save the latest scanned prices: (market_ticker, YES/UP price, NO/DOWN price).
    Open positions are valued at these to measure unrealized losses.
    """
    rows = [(t, a, b) for t, a, b in prices if t]
    if not rows:
        return
    db = SessionLocal()
    try:
        now = datetime.utcnow()
        for ticker, first, second in rows:
            mark = db.get(PositionMark, ticker)
            if mark is None:
                mark = PositionMark(market_ticker=ticker)
                db.add(mark)
            mark.first_price = first
            mark.second_price = second
            mark.updated_at = now
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"Failed to record position marks: {e}")
    finally:
        db.close()


def _held_side_price(trade: Trade, mark: PositionMark) -> Optional[float]:
    if trade.direction in ("yes", "up"):
        return mark.first_price
    return mark.second_price


def unrealized_pnl_by_trade(db: Session) -> Dict[int, float]:
    """
    Mark-to-market P&L of each open trade: contracts * current price - stake.
    A trade with no scanned price yet is valued at cost (0).
    """
    open_trades = db.query(Trade).filter(Trade.settled == False).all()  # noqa: E712
    tickers = {t.market_ticker for t in open_trades}
    marks = {m.market_ticker: m for m in
             db.query(PositionMark).filter(PositionMark.market_ticker.in_(tickers)).all()} if tickers else {}

    out: Dict[int, float] = {}
    for t in open_trades:
        mark = marks.get(t.market_ticker)
        price = _held_side_price(t, mark) if mark else None
        if price is None or contract_quantity(t) <= 0:
            out[t.id] = 0.0
        else:
            out[t.id] = contract_quantity(t) * price - (t.size or 0.0)
    return out


# ---------------------------------------------------------------------------
# Risk state and approval
# ---------------------------------------------------------------------------

@dataclass
class RiskSnapshot:
    bankroll: float
    open_exposure: float
    realized_pnl_today: float
    unrealized_pnl: float
    unrealized_loss: float        # <= 0: sum of losing open positions only
    daily_loss: float             # >= 0
    daily_loss_limit: float
    max_trade_exposure: float
    max_total_exposure: float

    @property
    def loss_limit_hit(self) -> bool:
        return self.daily_loss >= self.daily_loss_limit - _EPS

    @property
    def worst_case_daily_loss(self) -> float:
        """Today's loss if every open position lost its whole stake."""
        return max(0.0, self.open_exposure - self.realized_pnl_today)

    @property
    def remaining_loss_budget(self) -> float:
        """Largest new stake that keeps the worst case within the daily cap."""
        return max(0.0, self.daily_loss_limit - self.worst_case_daily_loss)

    @property
    def remaining_exposure(self) -> float:
        return max(0.0, self.max_total_exposure - self.open_exposure)

    @property
    def available_cash(self) -> float:
        return max(0.0, self.bankroll - self.open_exposure)

    def to_dict(self) -> dict:
        d = asdict(self)
        d.update(loss_limit_hit=self.loss_limit_hit,
                 worst_case_daily_loss=self.worst_case_daily_loss,
                 remaining_loss_budget=self.remaining_loss_budget,
                 remaining_exposure=self.remaining_exposure,
                 available_cash=self.available_cash,
                 simulation_mode=settings.SIMULATION_MODE)
        return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in d.items()}


def _start_of_day(now: datetime) -> datetime:
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def risk_snapshot(db: Session, now: Optional[datetime] = None) -> RiskSnapshot:
    now = now or datetime.utcnow()

    realized = db.query(func.coalesce(func.sum(Trade.pnl), 0.0)).filter(
        Trade.settled == True,  # noqa: E712
        Trade.settlement_time >= _start_of_day(now),
    ).scalar() or 0.0

    open_exposure = db.query(func.coalesce(func.sum(Trade.size), 0.0)).filter(
        Trade.settled == False,  # noqa: E712
    ).scalar() or 0.0

    unrealized = unrealized_pnl_by_trade(db)
    unrealized_loss = sum(min(0.0, u) for u in unrealized.values())

    return RiskSnapshot(
        bankroll=current_bankroll(db),
        open_exposure=float(open_exposure),
        realized_pnl_today=float(realized),
        unrealized_pnl=float(sum(unrealized.values())),
        unrealized_loss=float(unrealized_loss),
        daily_loss=max(0.0, -(float(realized) + unrealized_loss)),
        daily_loss_limit=settings.DAILY_LOSS_LIMIT,
        max_trade_exposure=settings.MAX_TRADE_EXPOSURE,
        max_total_exposure=settings.MAX_TOTAL_EXPOSURE,
    )


@dataclass
class RiskDecision:
    approved: bool
    size: float
    reason: str
    daily_loss_stop: bool = False


def approve_trade(db: Session, requested_size: float, now: Optional[datetime] = None) -> RiskDecision:
    """
    Decide whether a paper trade may be placed and how big it may be.

    The size is only ever reduced, never raised, and is rounded down to the
    cent. Call while holding trade_lock(), and add + flush the trade before
    releasing it.
    """
    if not settings.SIMULATION_MODE:
        return RiskDecision(False, 0.0, "SIMULATION_MODE is off: live trading is not supported")

    snap = risk_snapshot(db, now)
    if snap.loss_limit_hit:
        return RiskDecision(
            False, 0.0,
            f"daily loss limit reached: ${snap.daily_loss:.2f} lost today "
            f"(realized ${-snap.realized_pnl_today:+.2f}, unrealized ${-snap.unrealized_loss:+.2f}) "
            f">= ${snap.daily_loss_limit:.2f}",
            daily_loss_stop=True,
        )

    caps = {
        "requested size": max(0.0, requested_size or 0.0),
        "per-trade limit": settings.MAX_TRADE_EXPOSURE,
        "total open exposure limit": snap.remaining_exposure,
        "available bankroll": snap.available_cash,
        "daily loss cap": snap.remaining_loss_budget,
    }
    binding = min(caps, key=caps.get)
    size = math.floor(caps[binding] * 100 + _EPS) / 100

    if size <= 0 or size < settings.MIN_TRADE_SIZE - _EPS:
        if binding == "daily loss cap":
            return RiskDecision(
                False, 0.0,
                f"daily loss cap reached: worst case ${snap.worst_case_daily_loss:.2f} "
                f"(open ${snap.open_exposure:.2f}, realized today ${snap.realized_pnl_today:+.2f}) "
                f"of ${snap.daily_loss_limit:.2f}",
                daily_loss_stop=True,
            )
        return RiskDecision(False, 0.0, f"size ${size:.2f} too small (limited by {binding})")

    reason = "ok" if binding == "requested size" else f"reduced to ${size:.2f} by {binding}"
    return RiskDecision(True, size, reason)
