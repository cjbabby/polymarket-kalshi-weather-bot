"""
Paper-trading risk controls, shared by every strategy and entry point.

HARD DAILY RISK CAP (DAILY_LOSS_LIMIT, $5)
    daily_risk_used = realized net loss today (UTC)
                    + maximum possible loss of every open position

  * Realized net loss today = max(0, -(sum of P&L of trades settled today)).
    Today's gains can offset today's losses down to zero, but never create
    room above the cap.
  * Maximum possible loss of an open position = its whole stake. A paper
    trade buys contracts at its entry price; if it loses, it loses exactly
    the stake (see settlement.calculate_pnl), and the bot never adds to or
    exits a position, so nothing can lose more. Positions opened on earlier
    days count in full.
  * An order is approved only if stake <= DAILY_LOSS_LIMIT - daily_risk_used.
    If it would exceed the cap it is REJECTED, not shrunk. When the
    remaining budget is below MIN_TRADE_SIZE, new trading stops for the day.

  Because every approval keeps  realized loss + open risk <= cap, and
  settling a trade can only turn its reserved risk into a realized loss of
  at most that amount, the day's realized loss in this paper system cannot
  pass the cap. Limits of that guarantee are listed in RISK.md.

OTHER LIMITS (orders are reduced to fit these; the daily cap always wins)
  MAX_TRADE_EXPOSURE  max stake on one trade ($2)
  MAX_TOTAL_EXPOSURE  max stake across all open trades ($20). Kept as a
                      separate ceiling; with a $5 daily cap it cannot bind.
  bankroll            a trade can't stake more cash than is uncommitted

ORDERS IN FLIGHT AND DUPLICATES
  Paper orders fill the moment they are approved; there is no resting order
  book. The caller must add + flush the trade before releasing the lock, so
  an approved order counts as open risk for every later check, including
  later orders in the same scan. A market that already has an open trade is
  refused (no duplicate positions, whichever job or endpoint asks).

  Serialization: trade_lock() serializes threads/tasks in one process, and
  approve_trade() takes a database write lock (a no-op UPDATE on bot_state,
  held until the caller commits or rolls back), so separate processes
  sharing the database are serialized too.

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

from sqlalchemy import func, text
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

def max_possible_loss(trade: Trade) -> float:
    """Most an open paper position can still lose: its whole stake."""
    return max(0.0, float(trade.size or 0.0))


@dataclass
class RiskSnapshot:
    bankroll: float
    open_exposure: float          # sum of open stakes
    open_risk: float              # sum of max possible losses of open positions
    realized_pnl_today: float     # net, gains and losses
    unrealized_pnl: float         # at latest scanned prices (reporting only)
    unrealized_loss: float        # <= 0: losing open positions only (reporting only)
    daily_loss_limit: float
    max_trade_exposure: float
    max_total_exposure: float

    @property
    def realized_loss_today(self) -> float:
        return max(0.0, -self.realized_pnl_today)

    @property
    def daily_risk_used(self) -> float:
        return self.realized_loss_today + self.open_risk

    @property
    def remaining_daily_risk(self) -> float:
        return max(0.0, self.daily_loss_limit - self.daily_risk_used)

    @property
    def budget_exhausted(self) -> bool:
        return self.remaining_daily_risk < max(settings.MIN_TRADE_SIZE, 0.01) - _EPS

    @property
    def daily_loss(self) -> float:
        """Loss so far: realized today plus marked losses on open positions."""
        return max(0.0, -(self.realized_pnl_today + self.unrealized_loss))

    @property
    def remaining_exposure(self) -> float:
        return max(0.0, self.max_total_exposure - self.open_exposure)

    @property
    def available_cash(self) -> float:
        return max(0.0, self.bankroll - self.open_exposure)

    def to_dict(self) -> dict:
        d = asdict(self)
        d.update(realized_loss_today=self.realized_loss_today,
                 daily_risk_used=self.daily_risk_used,
                 remaining_daily_risk=self.remaining_daily_risk,
                 budget_exhausted=self.budget_exhausted,
                 daily_loss=self.daily_loss,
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

    open_trades = db.query(Trade).filter(Trade.settled == False).all()  # noqa: E712
    unrealized = unrealized_pnl_by_trade(db)

    return RiskSnapshot(
        bankroll=current_bankroll(db),
        open_exposure=float(sum(t.size or 0.0 for t in open_trades)),
        open_risk=float(sum(max_possible_loss(t) for t in open_trades)),
        realized_pnl_today=float(realized),
        unrealized_pnl=float(sum(unrealized.values())),
        unrealized_loss=float(sum(min(0.0, u) for u in unrealized.values())),
        daily_loss_limit=settings.DAILY_LOSS_LIMIT,
        max_trade_exposure=settings.MAX_TRADE_EXPOSURE,
        max_total_exposure=settings.MAX_TOTAL_EXPOSURE,
    )


@dataclass
class RiskDecision:
    approved: bool
    size: float
    reason: str
    daily_loss_stop: bool = False   # budget exhausted: stop trying for now


def _lock_risk_state(db: Session) -> None:
    """
    Take a database write lock for the rest of the caller's transaction, so
    approvals in other processes sharing this database wait their turn.
    """
    if db.query(BotState.id).first() is None:
        db.add(BotState(bankroll=settings.INITIAL_BANKROLL, total_trades=0,
                        winning_trades=0, total_pnl=0.0, is_running=True))
        db.flush()
    db.execute(text("UPDATE bot_state SET id = id"))


def approve_trade(db: Session, requested_size: float, market_ticker: Optional[str] = None,
                  now: Optional[datetime] = None) -> RiskDecision:
    """
    Decide whether a paper order may be placed and at what stake.

    Call while holding trade_lock(); add + flush the trade before releasing
    it, then commit (or roll back) the session to release the database lock.
    """
    if not settings.SIMULATION_MODE:
        return RiskDecision(False, 0.0, "SIMULATION_MODE is off: live trading is not supported")

    try:
        _lock_risk_state(db)
    except Exception as e:
        return RiskDecision(False, 0.0, f"could not lock risk state, refusing to trade: {e}")

    if market_ticker:
        dup = db.query(Trade.id).filter(Trade.market_ticker == market_ticker,
                                        Trade.settled == False).first()  # noqa: E712
        if dup:
            return RiskDecision(False, 0.0, f"duplicate: already holding an open trade on {market_ticker}")

    snap = risk_snapshot(db, now)
    if snap.budget_exhausted:
        return RiskDecision(
            False, 0.0,
            f"daily risk budget exhausted: ${snap.daily_risk_used:.2f} used "
            f"(realized loss ${snap.realized_loss_today:.2f} + open risk ${snap.open_risk:.2f}) "
            f"of ${snap.daily_loss_limit:.2f}",
            daily_loss_stop=True,
        )

    # Limits an order is reduced to fit (never raised)
    caps = {
        "requested size": max(0.0, requested_size or 0.0),
        "per-trade limit": settings.MAX_TRADE_EXPOSURE,
        "total open exposure limit": snap.remaining_exposure,
        "available bankroll": snap.available_cash,
    }
    binding = min(caps, key=caps.get)
    size = math.floor(caps[binding] * 100 + _EPS) / 100

    if size <= 0 or size < settings.MIN_TRADE_SIZE - _EPS:
        return RiskDecision(False, 0.0, f"size ${size:.2f} too small (limited by {binding})")

    # Hard daily cap: reject, never shrink, an order that does not fit
    if size > snap.remaining_daily_risk + _EPS:
        return RiskDecision(
            False, 0.0,
            f"would exceed daily risk cap: needs ${size:.2f}, "
            f"${snap.remaining_daily_risk:.2f} of ${snap.daily_loss_limit:.2f} left",
        )

    reason = "ok" if binding == "requested size" else f"reduced to ${size:.2f} by {binding}"
    return RiskDecision(True, size, reason)
