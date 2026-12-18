"""List or revert automatic data repairs.

    python -m backend.tools.db_repairs list
    python -m backend.tools.db_repairs revert            # every un-reverted repair
    python -m backend.tools.db_repairs revert RUN_ID     # one repair run

Reverting backs the database up first and only restores values that still
hold what the repair wrote.
"""
import sys

from backend.models.database import DataRepair, SessionLocal, init_db, revert_repairs


def _list() -> None:
    session = SessionLocal()
    try:
        rows = session.query(DataRepair).order_by(DataRepair.id).all()
        if not rows:
            print("No repairs recorded.")
        for r in rows:
            state = f"reverted {r.reverted_at:%Y-%m-%d %H:%M}" if r.reverted_at else "applied"
            print(f"{r.run_id}  {r.table_name}#{r.row_id}.{r.column_name}: "
                  f"{r.old_value!r} -> {r.new_value!r}  [{state}]")
    finally:
        session.close()


def main(argv) -> int:
    if not argv or argv[0] not in ("list", "revert"):
        print(__doc__)
        return 2
    init_db()
    if argv[0] == "list":
        _list()
    else:
        result = revert_repairs(argv[1] if len(argv) > 1 else None)
        print(f"Reverted {result['reverted']} value(s); skipped {result['skipped']}.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
