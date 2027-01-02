"""Require machine-readable expiration on every Trivy suppression."""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import date, datetime, timezone
from pathlib import Path
import re


def validate_exceptions(text: str, *, today: date) -> dict[str, int]:
    active = expired = 0
    seen: set[str] = set()
    for number, line in enumerate(text.splitlines(), start=1):
        entry = line.split("#", 1)[0].strip()
        if not entry:
            continue
        match = re.fullmatch(r"([A-Za-z0-9_-]+)\s+exp:(\d{4}-\d{2}-\d{2})", entry)
        if match is None or match[1] in seen:
            raise ValueError(f"Trivy exception line {number} requires a unique ID and exp:YYYY-MM-DD")
        seen.add(match[1])
        deadline = date.fromisoformat(match[2])
        if deadline <= today:
            expired += 1
        else:
            active += 1
    return {"active": active, "expired": expired}


def check_native_inputs(root: Path, today: date) -> None:
    inventory = json.loads((root / "native_inputs.json").read_text(encoding="utf-8"))
    required = {"native/build.sh", "native/pillow.patch", "native/sqlite.patch", "debian_sqlite_evidence.json"}
    if set(inventory["reviewed_inputs"]) != required:
        raise ValueError("Native patch evidence inventory changed")
    for name, digest in inventory["reviewed_inputs"].items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != digest:
            raise ValueError(f"Recheck modified native input and update evidence: {name}")
    if today >= date.fromisoformat(inventory["review_by"]):
        print("::warning::Review native backports, upstream releases and SQLite evidence. No expiry is extended.")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--path", type=Path, default=Path(".trivyignore"))
    args = parser.parse_args()
    check_native_inputs(Path(__file__).parent, datetime.now(timezone.utc).date())
    counts = validate_exceptions(args.path.read_text(encoding="utf-8"), today=datetime.now(timezone.utc).date())
    print(f"Trivy expiry contract OK: {counts['active']} active; {counts['expired']} expired (not suppressed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
