"""Shared test setup.

Points the app at a throwaway SQLite database *before* any backend module is
imported, so tests never touch a real tradingbot.db. Everything here is
paper trading: no test places, or can place, a real order.
"""
import os
import tempfile

_TMP_DIR = tempfile.mkdtemp(prefix="tradingbot-tests-")
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_TMP_DIR, 'test.db')}"
os.environ["SIMULATION_MODE"] = "true"
# Keep tests offline: no Kalshi credentials, so nothing can call the real API.
os.environ["KALSHI_API_KEY_ID"] = ""
os.environ["KALSHI_PRIVATE_KEY_PATH"] = ""

import pytest  # noqa: E402

from backend.config import settings  # noqa: E402
from backend.core import scheduler  # noqa: E402
from backend.models.database import Base, BotState, SessionLocal, engine, init_db  # noqa: E402


@pytest.fixture
def db():
    """A fresh, empty database with an initialized, running bot state."""
    Base.metadata.drop_all(bind=engine)
    init_db()
    session = SessionLocal()
    session.add(BotState(bankroll=settings.INITIAL_BANKROLL, total_trades=0,
                         winning_trades=0, total_pnl=0.0, is_running=True))
    scheduler.event_log.clear()
    session.commit()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)
