"""Control endpoints require the admin key; CORS only allows listed origins.

Self-contained: points the app at a throwaway SQLite database and sets the
security settings before the app is imported. No network: the app's startup
(scheduler) is not run.
"""
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="admin-auth-tests-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{os.path.join(_TMP, 'test.db')}")
os.environ["ALLOWED_ORIGINS"] = "https://dashboard.example.vercel.app"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from backend.api import main  # noqa: E402
from backend.config import settings  # noqa: E402
from backend.models.database import BotState, SessionLocal, Trade, init_db  # noqa: E402

GOOD_KEY = "k" * 32
ALLOWED = "https://dashboard.example.vercel.app"

CONTROL = [
    ("/api/run-scan", {}),
    ("/api/simulate-trade", {"signal_ticker": "x"}),
    ("/api/settle-trades", {}),
    ("/api/bot/start", {}),
    ("/api/bot/stop", {}),
    ("/api/bot/reset", {}),
]


@pytest.fixture
def client(monkeypatch):
    init_db()
    s = SessionLocal()
    if not s.query(BotState).first():
        s.add(BotState(bankroll=10000.0, total_trades=0, winning_trades=0, total_pnl=0.0, is_running=True))
        s.commit()
    s.close()
    monkeypatch.setattr(settings, "ADMIN_API_KEY", GOOD_KEY)
    return TestClient(main.app)  # no `with`: startup (scheduler, network) is not run


@pytest.mark.parametrize("path,params", CONTROL)
def test_control_endpoint_rejects_missing_key(client, path, params):
    r = client.post(path, params=params)
    assert r.status_code == 401


@pytest.mark.parametrize("path,params", CONTROL)
def test_control_endpoint_rejects_wrong_key(client, path, params):
    r = client.post(path, params=params, headers={"X-Admin-Key": "k" * 31 + "x"})
    assert r.status_code == 401


@pytest.mark.parametrize("path,params", CONTROL)
def test_control_endpoints_disabled_when_no_key_configured(client, monkeypatch, path, params):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", None)
    r = client.post(path, params=params, headers={"X-Admin-Key": GOOD_KEY})
    assert r.status_code == 503


def test_short_configured_key_disables_control(client, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "short-key")
    r = client.post("/api/bot/stop", headers={"X-Admin-Key": "short-key"})
    assert r.status_code == 503


def test_correct_key_allows_stop(client):
    r = client.post("/api/bot/stop", headers={"X-Admin-Key": GOOD_KEY})
    assert r.status_code == 200 and r.json()["is_running"] is False


def test_reset_without_key_deletes_nothing(client):
    s = SessionLocal()
    s.add(Trade(market_ticker="keep", platform="polymarket", direction="up", entry_price=0.5, size=1.0))
    s.commit()
    before = s.query(Trade).count()
    assert client.post("/api/bot/reset").status_code == 401
    s.expire_all()
    assert s.query(Trade).count() == before
    s.close()


def test_correct_key_allows_reset(client):
    r = client.post("/api/bot/reset", headers={"X-Admin-Key": GOOD_KEY})
    assert r.status_code == 200 and r.json()["status"] == "reset"


def test_read_only_endpoints_stay_public(client):
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/stats").status_code == 200


def test_cors_allows_listed_origin_with_admin_header(client):
    r = client.options("/api/bot/stop", headers={
        "Origin": ALLOWED,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "x-admin-key",
    })
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == ALLOWED
    assert "x-admin-key" in r.headers.get("access-control-allow-headers", "").lower()


def test_cors_refuses_other_origins(client):
    r = client.options("/api/bot/stop", headers={
        "Origin": "https://evil.example.com",
        "Access-Control-Request-Method": "POST",
    })
    assert "access-control-allow-origin" not in r.headers
    r = client.get("/api/health", headers={"Origin": "https://evil.example.com"})
    assert "access-control-allow-origin" not in r.headers
