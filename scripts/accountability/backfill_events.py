"""Flag meeting rows already on the register.

Dry-run is the default and writes nothing. --apply sets event=1 on rows whose
line is an event at a known time. This does not close a row or retire a card;
the next sweep does that.

    python3 scripts/accountability/backfill_events.py --db PATH
    python3 scripts/accountability/backfill_events.py --db PATH --apply
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from accountability.ledger import connect, is_event


def matching(path):
    """Rows is_event would flag, newest id order not required."""
    con = connect(path)
    try:
        rows = con.execute(
            "SELECT id, status, by_when, what, event FROM obligations ORDER BY id").fetchall()
    finally:
        con.close()
    return [dict(r) for r in rows if is_event(r["what"], r["by_when"])]


def apply_flags(path):
    """Set event=1 on matching rows. Returns how many were updated."""
    hits = [r["id"] for r in matching(path)]
    if not hits:
        return 0
    con = connect(path)
    try:
        marks = ",".join("?" * len(hits))
        with con:
            con.execute(f"UPDATE obligations SET event=1 WHERE event=0 AND id IN ({marks})", hits)
            return con.execute("SELECT changes()").fetchone()[0]
    finally:
        con.close()


def main(argv=None):
    p = argparse.ArgumentParser(description="Flag meeting rows. Does not close or retire them.")
    p.add_argument("--db", required=True, help="path to the obligations database")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="print matches and write nothing (the default)")
    g.add_argument("--apply", action="store_true", help="set event=1 on the matches")
    args = p.parse_args(argv)
    hits = matching(args.db)
    if args.apply:
        apply_flags(args.db)
    for r in hits:
        print(f"{r['id']} | {r['status']} | {r['by_when']} | {r['what']}")
    print(f"count {len(hits)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
