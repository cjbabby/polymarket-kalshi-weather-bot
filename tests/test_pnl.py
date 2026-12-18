"""Bug 2: P&L treated the dollar stake as a contract count.

A trade's `size` is the dollars staked. Buying at `entry_price` (0-1) gets
size / entry_price contracts, each paying $1 if it wins.
  win:  contracts * $1 - stake = size * (1 - p) / p
  loss: -stake                 = -size
"""
import asyncio

import pytest

from backend.config import settings
from backend.core import settlement
from backend.core.settlement import calculate_pnl, contract_quantity
from backend.models.database import BotState, Trade


def _trade(direction, entry_price, size, market_type="weather"):
    return Trade(market_ticker="m", platform="polymarket", market_type=market_type,
                 direction=direction, entry_price=entry_price, size=size)


@pytest.mark.parametrize("direction,entry,size,settle,expected", [
    # $100 on YES at 30c -> 333.33 contracts
    ("yes", 0.30, 100.0, 1.0, 233.33),
    ("yes", 0.30, 100.0, 0.0, -100.0),
    # $60 on NO at 40c -> 150 contracts; NO wins when settlement is 0
    ("no", 0.40, 60.0, 0.0, 90.0),
    ("no", 0.40, 60.0, 1.0, -60.0),
    # BTC up/down use the same maths
    ("up", 0.50, 75.0, 1.0, 75.0),
    ("up", 0.50, 75.0, 0.0, -75.0),
    ("down", 0.45, 45.0, 0.0, 55.0),
    ("down", 0.45, 45.0, 1.0, -45.0),
])
def test_pnl_uses_contract_quantity(direction, entry, size, settle, expected):
    trade = _trade(direction, entry, size)
    assert calculate_pnl(trade, settle) == pytest.approx(expected, abs=0.01)


def test_contract_quantity():
    assert contract_quantity(_trade("yes", 0.25, 50.0)) == pytest.approx(200.0)


def test_loss_never_exceeds_stake():
    for entry in (0.05, 0.3, 0.5, 0.7, 0.95):
        assert calculate_pnl(_trade("yes", entry, 40.0), 0.0) == pytest.approx(-40.0)


@pytest.mark.parametrize("bad_price", [None, 0.0, -0.1, 1.5])
def test_invalid_entry_price_gives_zero_pnl_instead_of_crashing(bad_price):
    assert calculate_pnl(_trade("yes", bad_price, 40.0), 1.0) == 0.0


def test_bankroll_updates_with_corrected_pnl(db, monkeypatch):
    outcomes = {"win": (True, 1.0), "lose": (True, 1.0)}

    async def fake_poly(market_id, event_slug=None):
        return outcomes[market_id]

    monkeypatch.setattr(settlement, "fetch_polymarket_resolution", fake_poly)

    db.add_all([
        Trade(market_ticker="win", platform="polymarket", market_type="btc",
              direction="up", entry_price=0.40, size=40.0),     # +60
        Trade(market_ticker="lose", platform="polymarket", market_type="btc",
              direction="down", entry_price=0.55, size=55.0),   # -55
    ])
    db.commit()

    settled = asyncio.run(settlement.settle_pending_trades(db))
    asyncio.run(settlement.update_bot_state_with_settlements(db, settled))

    state = db.query(BotState).first()
    assert state.total_pnl == pytest.approx(5.0)
    assert state.bankroll == pytest.approx(settings.INITIAL_BANKROLL + 5.0)
    assert state.winning_trades == 1
