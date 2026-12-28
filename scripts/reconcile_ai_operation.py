#!/usr/bin/env python3
"""Inspect unresolved paid operations or record an explicit resend approval."""
import argparse
import json
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from inktime.app.db import Database
from inktime.app.repositories.billable_operations import BillableOperationRepository


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--approve-resend", metavar="OPERATION_ID")
    parser.add_argument("--reason")
    parser.add_argument("--state", choices=("started", "response"))
    parser.add_argument("--page", type=int, default=1)
    parser.add_argument("--page-size", type=int, default=100)
    args = parser.parse_args()
    if args.page < 1 or not 1 <= args.page_size <= 100:
        parser.error("page must be positive and page-size must be 1 to 100")
    if not args.database.is_file():
        parser.error("database does not exist")
    database = Database(args.database)
    if args.approve_resend:
        if not args.reason or not args.reason.strip():
            parser.error("--reason is required for explicit resend approval")
        BillableOperationRepository(database).approve_resend(args.approve_resend, reason=args.reason)
    rows, total = BillableOperationRepository(database).pending_page(
        page=args.page, size=args.page_size, state=args.state,
    )
    for item in rows:
        item.pop("resolution_note", None)
    print(json.dumps({"page": args.page, "total": total, "more": args.page * args.page_size < total,
                      "items": rows}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
