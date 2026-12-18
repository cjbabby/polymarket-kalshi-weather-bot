"""Backups before migrations/cleanup/reset, and reversible data repairs."""
import asyncio
import sqlite3
from pathlib import Path

import pytest

from backend.api import main as api
from backend.config import settings
from backend.models import database
from backend.models.database import (
    BackupRequiredError, DataRepair, Signal, Trade, backup_database, init_db, revert_repairs,
)


def backups() -> set:
    d = database._sqlite_path().parent / database.BACKUP_DIR_NAME
    return set(d.glob("*.db")) if d.exists() else set()


def add_legacy_rows(db):
    db.add_all([
        Trade(market_ticker="KXHIGHNY-26DEC20-B45.5", platform="polymarket", market_type="weather",
              direction="yes", entry_price=0.5, size=1.0),
        Signal(market_ticker="w1", market_type="weather", direction="yes",
               actual_outcome="up", outcome_correct=False, settlement_value=1.0),
    ])
    db.commit()


def rows_in(path: Path, sql: str):
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_backup_is_taken_before_cleanup_and_holds_the_old_data(db):
    add_legacy_rows(db)
    before = backups()

    init_db()

    new = backups() - before
    assert len(new) == 1
    backup = new.pop()
    assert "pre-migration" in backup.name
    # The backup is the state *before* the repair
    assert rows_in(backup, "SELECT platform FROM trades") == [("polymarket",)]
    db.expire_all()
    assert db.query(Trade).one().platform == "kalshi"


def test_no_backup_when_nothing_changes(db):
    before = backups()
    init_db()
    assert backups() == before


def test_repairs_are_recorded_with_old_values(db):
    add_legacy_rows(db)
    init_db()
    recs = {(r.table_name, r.column_name): (r.old_value, r.new_value)
            for r in db.query(DataRepair).all()}
    assert recs == {
        ("trades", "platform"): ("polymarket", "kalshi"),
        ("signals", "actual_outcome"): ("up", "yes"),
        ("signals", "outcome_correct"): ("false", "true"),
    }


def test_revert_restores_old_values_backs_up_and_is_not_reapplied(db):
    add_legacy_rows(db)
    init_db()

    before = backups()
    result = revert_repairs()
    assert result == {"reverted": 3, "skipped": 0}
    assert any("pre-revert" in p.name for p in backups() - before)

    db.expire_all()
    assert db.query(Trade).one().platform == "polymarket"
    sig = db.query(Signal).one()
    assert (sig.actual_outcome, sig.outcome_correct) == ("up", False)

    # Restarting must not silently repair the reverted rows again
    before = backups()
    init_db()
    db.expire_all()
    assert db.query(Trade).one().platform == "polymarket"
    assert backups() == before


def test_revert_leaves_values_changed_since_the_repair(db):
    add_legacy_rows(db)
    init_db()
    db.expire_all()
    db.query(Trade).one().platform = "manually-edited"
    db.commit()

    result = revert_repairs()
    assert result == {"reverted": 2, "skipped": 1}
    db.expire_all()
    assert db.query(Trade).one().platform == "manually-edited"


def test_revert_one_run_only(db):
    add_legacy_rows(db)
    init_db()
    run_id = db.query(DataRepair).first().run_id
    assert revert_repairs("some-other-run") == {"reverted": 0, "skipped": 0}
    assert revert_repairs(run_id)["reverted"] == 3


def test_non_sqlite_database_needs_confirmed_backup(db, monkeypatch):
    monkeypatch.setattr(database.engine.dialect, "name", "postgresql")
    with pytest.raises(BackupRequiredError):
        backup_database("pre-migration")

    monkeypatch.setattr(settings, "DB_BACKUP_CONFIRMED", True)
    assert backup_database("pre-migration") is None


def test_non_sqlite_unconfirmed_refuses_to_change_anything(db, monkeypatch):
    add_legacy_rows(db)
    monkeypatch.setattr(database.engine.dialect, "name", "postgresql")
    with pytest.raises(BackupRequiredError):
        init_db()
    monkeypatch.undo()
    db.expire_all()
    assert db.query(Trade).one().platform == "polymarket"
    assert db.query(DataRepair).count() == 0


def test_reset_backs_up_first(db):
    db.add(Trade(market_ticker="keep-me", platform="kalshi", market_type="weather",
                 direction="yes", entry_price=0.5, size=1.0))
    db.commit()

    result = asyncio.run(api.reset_bot(db=db))

    backup = Path(result["backup"])
    assert "pre-reset" in backup.name
    assert rows_in(backup, "SELECT market_ticker FROM trades") == [("keep-me",)]
    db.expire_all()
    assert db.query(Trade).count() == 0
