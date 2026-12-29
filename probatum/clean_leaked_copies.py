"""Find and erase source copies leaked before revocation and sharing were fixed.

Dry run by default. Back up the database first; erasure cannot be undone.
    python -m probatum.clean_leaked_copies
    python -m probatum.clean_leaked_copies --apply                          # revoked sources and member memory
    python -m probatum.clean_leaked_copies --apply --include-cross-account  # after reviewing the list
"""
import argparse
import json
import os

from probatum.kernel.store import Store

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=os.environ.get("PROBATUM_DB", "probatum.db"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--include-cross-account", action="store_true")
    args = parser.parse_args()
    print(json.dumps(Store(args.db).clean_leaked_copies(
        apply=args.apply, include_cross_account=args.include_cross_account), indent=2))
