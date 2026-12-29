"""Erase ledger content left behind by account deletions made before this fix.

Dry run by default. Back up the database first, then pass --apply:
    python -m probatum.erase_deleted_history [--apply]
"""
import argparse
import os

from probatum.kernel.store import Store

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=os.environ.get("PROBATUM_DB", "probatum.db"))
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(Store(args.db).erase_orphaned_history(apply=args.apply))
