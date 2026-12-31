"""Offline retention for complete upgrade recovery sets and pre-migration snapshots."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inktime.app.db import Database
from inktime.app.services.backups import BackupService


def _sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot_ok(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        return (db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
                and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='photos'").fetchone()
                and db.execute("PRAGMA foreign_key_check").fetchone() is None)


def _verified_parts(path, service):
    marker = path / ".update-completed"
    meta = path / "recovery-metadata.json"
    if not marker.is_dir() or marker.is_symlink() or any(marker.iterdir()) or meta.is_symlink():
        return None
    info = json.loads(meta.read_text(encoding="utf8"))
    if not isinstance(info, dict) or info.get("recovery_contract_version") != 1:
        return None
    name = info["backup_archive"]
    if not re.fullmatch(r"inktime-backup-[\w.-]+\.zip", name):
        return None
    archive, key = path / name, path / "session.key"
    parts = [archive, key, meta]
    if set(path.iterdir()) != {*parts, marker} or any(p.is_symlink() or not p.is_file() for p in parts):
        return None
    local_key = service.database.path.parent / "session.key"
    if local_key.is_symlink() or not local_key.is_file() or _sha(local_key) != info["session_key_sha256"]:
        return None
    if _sha(key) != info["session_key_sha256"] or _sha(archive) != info["backup_archive_sha256"]:
        return None
    service.validate(archive)
    return parts


def plan(root, database, keep, days):
    if root != database.parent / "backups":
        raise ValueError("備份目錄必須是此站台資料目錄下的 backups")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        history = db.execute("SELECT backup_path,migration_status FROM migration_history").fetchall()
    blocked = any(status == "running" for _, status in history)
    completed = {Path(name).name for name, status in history if name and status == "completed"}
    held = {Path(name).name for name, status in history if name and status != "completed"}
    service = BackupService(Database(database), root)
    rows = []
    for kind, pattern in (("migration", "*-pre-migration-*.sqlite3"), ("update", "update-recovery-*")):
        verified = 0
        for path in sorted((p for p in root.glob(pattern) if not p.is_symlink()),
                           key=lambda p: p.stat().st_mtime_ns, reverse=True):
            if path == database or path.is_dir() != (kind == "update"):
                continue
            files = list(path.iterdir()) if path.is_dir() else [path]
            size = sum(p.stat().st_size for p in files if not p.is_symlink() and p.is_file())
            eligible = False
            try:
                if kind == "migration":
                    eligible = (path.name in completed and path.name not in held
                                and not any(root.glob(path.name + "-*")) and _snapshot_ok(path))
                else:
                    eligible = bool(_verified_parts(path, service))
            except (ValueError, TypeError, OSError, KeyError, sqlite3.Error):
                eligible = False
            if eligible:
                verified += 1
            remove = (bool(eligible) and verified > 1 and not blocked and path.name not in keep
                      and not (root / (path.name + ".keep")).exists()
                      and time.time() - path.stat().st_mtime > days[kind] * 86400)
            rows.append({"kind": kind, "name": path.name, "bytes": size, "verified": bool(eligible),
                         "action": "remove" if remove else "keep", "identity": list(_identity(path))})
    return rows


def _identity(path):
    stat = path.lstat()
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--backup-dir", required=True, type=Path)
    parser.add_argument("--keep", action="append", default=[])
    parser.add_argument("--update-days", type=int, default=180)
    parser.add_argument("--migration-days", type=int, default=180)
    parser.add_argument("--apply", action="store_true", help="Offline only, after reviewing the plan")
    args = parser.parse_args()
    if min(args.update_days, args.migration_days) < 1 or args.backup_dir.is_symlink():
        parser.error("Use a direct directory and retention of at least one day")
    root = args.backup_dir.resolve(strict=True)
    db = args.database.resolve(strict=True)
    if not root.is_dir() or not db.is_file() or db.is_relative_to(root):
        parser.error("Provide the installation database outside the backup directory")
    days = {"update": args.update_days, "migration": args.migration_days}
    rows = plan(root, db, args.keep, days)
    print(json.dumps({"dry_run": not args.apply, "items": rows,
                      "bytes": {k: sum(row["bytes"] for row in rows if row["kind"] == k) for k in days}},
                     ensure_ascii=False), flush=True)
    if not args.apply:
        return
    service = BackupService(Database(db), root)
    if plan(root, db, args.keep, days) != rows:
        raise RuntimeError("Recovery inventory changed")
    for row in rows:
        if row["action"] != "remove":
            continue
        path = root / row["name"]
        if path.is_symlink() or list(_identity(path)) != row["identity"] or (root / (path.name + ".keep")).exists():
            raise RuntimeError("Recovery point changed")
        if row["kind"] == "migration":
            path.unlink()
        else:
            parts = _verified_parts(path, service)
            if not parts:
                raise RuntimeError("Recovery verification changed")
            (path / ".update-completed").rmdir()
            for part in parts:
                part.unlink()
            path.rmdir()


if __name__ == "__main__":
    main()
