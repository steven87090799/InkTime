from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from typing import IO
import zipfile

from inktime import __version__
from inktime.app.db import Database
from inktime.app.db.migrations import MIGRATIONS, migrate
from inktime.app.core.logging import log_event


BACKUP_FORMAT_VERSION = 2
IMPORTANT_TABLES = (
    "photos",
    "photo_analysis",
    "photo_events",
    "jobs",
    "job_items",
    "analysis_batches",
    "analysis_batch_items",
    "analysis_batch_retry_authorizations",
    "api_usage",
    "billable_operations",
    "model_request_evidence",
    "photo_content_history",
    "budget_reservations",
    "provider_quota_state",
    "scan_runs",
    "scan_missing_candidates",
    "releases",
    "device_events",
    "display_history",
    "seasonal_analysis_tasks",
    "seasonal_rerun_confirmations",
    "model_analysis_results",
    "analysis_backfill_control",
    "analysis_backfill_tasks",
    "photo_selection_runs",
    "photo_selection_candidates",
    "photo_selection_releases",
    "device_notifications",
    "settings_snapshots",
    "settings_snapshot_items",
)

_COUNT_SQL = {
    "photos": "SELECT COUNT(*) FROM photos",
    "photo_analysis": "SELECT COUNT(*) FROM photo_analysis",
    "photo_events": "SELECT COUNT(*) FROM photo_events",
    "jobs": "SELECT COUNT(*) FROM jobs",
    "job_items": "SELECT COUNT(*) FROM job_items",
    "analysis_batches": "SELECT COUNT(*) FROM analysis_batches",
    "analysis_batch_items": "SELECT COUNT(*) FROM analysis_batch_items",
    "analysis_batch_retry_authorizations": "SELECT COUNT(*) FROM analysis_batch_retry_authorizations",
    "api_usage": "SELECT COUNT(*) FROM api_usage",
    "billable_operations": "SELECT COUNT(*) FROM billable_operations",
    "model_request_evidence": "SELECT COUNT(*) FROM model_request_evidence",
    "photo_content_history": "SELECT COUNT(*) FROM photo_content_history",
    "budget_reservations": "SELECT COUNT(*) FROM budget_reservations",
    "provider_quota_state": "SELECT COUNT(*) FROM provider_quota_state",
    "scan_runs": "SELECT COUNT(*) FROM scan_runs",
    "scan_missing_candidates": "SELECT COUNT(*) FROM scan_missing_candidates",
    "releases": "SELECT COUNT(*) FROM releases",
    "device_events": "SELECT COUNT(*) FROM device_events",
    "display_history": "SELECT COUNT(*) FROM display_history",
    "seasonal_analysis_tasks": "SELECT COUNT(*) FROM seasonal_analysis_tasks",
    "seasonal_rerun_confirmations": "SELECT COUNT(*) FROM seasonal_rerun_confirmations",
    "model_analysis_results": "SELECT COUNT(*) FROM model_analysis_results",
    "analysis_backfill_control": "SELECT COUNT(*) FROM analysis_backfill_control",
    "analysis_backfill_tasks": "SELECT COUNT(*) FROM analysis_backfill_tasks",
    "photo_selection_runs": "SELECT COUNT(*) FROM photo_selection_runs",
    "photo_selection_candidates": "SELECT COUNT(*) FROM photo_selection_candidates",
    "photo_selection_releases": "SELECT COUNT(*) FROM photo_selection_releases",
    "device_notifications": "SELECT COUNT(*) FROM device_notifications",
    "settings_snapshots": "SELECT COUNT(*) FROM settings_snapshots",
    "settings_snapshot_items": "SELECT COUNT(*) FROM settings_snapshot_items",
}


def backup_inventory(directory: Path) -> list[Path]:
    entries = []
    for path in directory.glob("inktime-backup-*.zip"):
        try:
            entries.append((path.stat().st_mtime_ns, path))
        except FileNotFoundError:
            continue  # Rotation may remove one entry during enumeration.
    return [path for _, path in sorted(entries, reverse=True)]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stream_sha256(stream: IO[bytes]) -> tuple[str, int]:
    digest = sha256()
    total = 0
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
        total += len(chunk)
    return digest.hexdigest(), total


def _check_foreign_keys(connection: sqlite3.Connection) -> None:
    violation = connection.execute("PRAGMA foreign_key_check").fetchone()
    if violation is not None:
        raise ValueError(f"RESTORE-002 資料庫外鍵不一致，資料表 {violation[0]}")


def _database_counts(connection: sqlite3.Connection) -> dict[str, int]:
    existing = {
        str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    return {
        table: int(connection.execute(_COUNT_SQL[table]).fetchone()[0])
        for table in IMPORTANT_TABLES
        if table in existing
    }


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _cleanup_database_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm", ".writer.lock", ".migration.lock", ".runtime.lock"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def _copy_file_to_open_fd(source: Path, destination_fd: int) -> None:
    """Copy without reopening or replacing a securely created destination."""
    source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fchmod(destination_fd, 0o600)
        with os.fdopen(source_fd, "rb", closefd=False) as stream:
            while chunk := stream.read(1024 * 1024):
                remaining = memoryview(chunk)
                while remaining:
                    written = os.write(destination_fd, remaining)
                    remaining = remaining[written:]
        os.fsync(destination_fd)
    finally:
        os.close(source_fd)


def _require_space(directory: Path, required: int) -> None:
    if shutil.disk_usage(directory).free < required:
        raise ValueError("BACKUP-004 磁碟空間不足，已停止操作並保留原資料庫")


class BackupService:
    def __init__(self, database: Database, backup_dir: Path) -> None:
        self.database = database
        self.backup_dir = backup_dir.resolve()
        self.backup_dir.mkdir(parents=True, exist_ok=True)

    def _copy_database(self, destination_fd: int, *, include_secrets: bool) -> dict[str, int]:
        # SQLite owns its snapshot inside a private directory; the public
        # temporary destination remains the inode securely created by mkstemp.
        with tempfile.TemporaryDirectory(dir=self.backup_dir, prefix=".inktime-snapshot-") as directory:
            snapshot = Path(directory) / "snapshot.sqlite3"
            with closing(sqlite3.connect(self.database.path)) as source:
                # SQLite's logical page count includes committed pages that
                # are still in the WAL, even when the main file is small.
                page_count = int(source.execute("PRAGMA page_count").fetchone()[0])
                page_size = int(source.execute("PRAGMA page_size").fetchone()[0])
                _require_space(self.backup_dir, page_count * page_size * (2 if include_secrets else 3))
                target = sqlite3.connect(snapshot)
                try:
                    source.backup(target)
                except Exception:
                    target.close()
                    raise
            try:
                if not include_secrets:
                    target.execute("PRAGMA secure_delete = ON")
                    target.execute("DELETE FROM secrets")
                    target.commit()
                    # INTO uses this explicit file for the rebuilt database;
                    # never mutate SQLite's process-global temp directory in a
                    # running web/worker process. Keep all full-size copies on
                    # the backup volume and verify before publishing the ZIP.
                    compacted = Path(directory) / "compacted.sqlite3"
                    target.execute("VACUUM INTO ?", (str(compacted),))
                    target.close()
                    target = sqlite3.connect(compacted)
                    snapshot = compacted
                _check_foreign_keys(target)
                integrity = target.execute("PRAGMA integrity_check").fetchone()
                if integrity is None or str(integrity[0]) != "ok":
                    raise RuntimeError("BACKUP-001 備份資料庫完整性檢查失敗")
                counts = _database_counts(target)
            finally:
                target.close()
            _copy_file_to_open_fd(snapshot, destination_fd)
            return counts

    def _settings_export(self, database_path: Path, *, include_secrets: bool) -> bytes:
        connection = sqlite3.connect(database_path)
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute(
                """
                SELECT key,category,value_json,value_type,requires_restart,updated_at
                FROM settings ORDER BY key
                """
            ).fetchall()
        finally:
            connection.close()
        return json.dumps(
            {
                "schema_version": 1,
                "exported_at": _utc_now(),
                "settings": [dict(row) for row in rows],
                "secrets_included": include_secrets,
            },
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")

    def create(self, *, include_secrets: bool = False, automatic: bool = False) -> Path:
        """建立原子、可驗證備份；預設不納入 API Key／Webhook Token。"""

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        archive = self.backup_dir / f"inktime-backup-{'auto-' if automatic else ''}{stamp}.zip"
        db_handle = tempfile.NamedTemporaryFile(
            dir=self.backup_dir, prefix=".inktime-db-", suffix=".sqlite3", delete=False
        )
        temporary_db = Path(db_handle.name)
        temporary_archive: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=self.backup_dir, prefix=".inktime-archive-", suffix=".zip", delete=False
            ) as zip_handle:
                temporary_archive = Path(zip_handle.name)
            counts = self._copy_database(db_handle.fileno(), include_secrets=include_secrets)
            db_handle.close()
            settings = self._settings_export(temporary_db, include_secrets=include_secrets)
            with temporary_db.open("rb") as stream:
                database_hash, database_size = _stream_sha256(stream)
            settings_hash = sha256(settings).hexdigest()
            manifest = {
                "backup_format_version": BACKUP_FORMAT_VERSION,
                "application_version": __version__,
                "database_schema_version": self._schema_version(temporary_db),
                "created_at": _utc_now(),
                "secrets_policy": "included" if include_secrets else "excluded",
                "backup_scope": {
                    "metadata_database": True,
                    "release_payloads": False,
                    "original_photos": False,
                    "model_input_artifacts": False,
                    "batch_jsonl_files": False,
                    "restore_requires_release_reconciliation": True,
                },
                "includes": [
                    "SQLite 資料庫",
                    "一般設定",
                    "照片分析結果",
                    "照片與排程狀態",
                    "顯示與發布歷史資料庫紀錄",
                    "版本化設定 Snapshot 與 Diff",
                ],
                "excludes": [
                    "原始照片",
                    "縮圖快取",
                    "已渲染 Release 檔案與韌體映像",
                    "記錄檔",
                    "model-inputs 影像輸入與 Batch JSONL（請另備份完整資料目錄）",
                    *([] if include_secrets else ["API Key", "Webhook Token"]),
                ],
                "files": {
                    "inktime.sqlite3": {
                        "sha256": database_hash,
                        "size": database_size,
                    },
                    "settings.json": {
                        "sha256": settings_hash,
                        "size": len(settings),
                    },
                },
                "important_table_counts": counts,
            }
            with zipfile.ZipFile(
                temporary_archive,
                "w",
                compression=zipfile.ZIP_DEFLATED,
                allowZip64=True,
            ) as bundle:
                bundle.write(temporary_db, "inktime.sqlite3")
                bundle.writestr("settings.json", settings)
                bundle.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            self.validate(temporary_archive)
            with temporary_archive.open("rb") as stream:
                os.fsync(stream.fileno())
            # Link publishes atomically and fails if the final name exists.
            os.link(temporary_archive, archive, follow_symlinks=False)
            temporary_archive.unlink()
            _fsync_directory(self.backup_dir)
            return archive
        finally:
            db_handle.close()
            temporary_db.unlink(missing_ok=True)
            if temporary_archive is not None:
                temporary_archive.unlink(missing_ok=True)

    @staticmethod
    def _schema_version(path: Path) -> int:
        connection = sqlite3.connect(path)
        try:
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone()
            if not exists:
                return 0
            return int(
                connection.execute("SELECT COALESCE(MAX(version),0) FROM schema_migrations").fetchone()[0]
            )
        finally:
            connection.close()

    def list(self):
        return backup_inventory(self.backup_dir)

    def validate(self, archive: Path | IO[bytes]) -> dict:
        """檢查格式、固定成員、大小與每個檔案的 SHA-256。"""

        try:
            with zipfile.ZipFile(archive) as bundle:
                members = bundle.infolist()
                names = {member.filename for member in members}
                if len(members) != len(names):
                    raise ValueError("BACKUP-002 備份含重複檔案名稱")
                if "manifest.json" not in names:
                    raise ValueError("BACKUP-002 備份缺少 manifest.json")
                info = bundle.getinfo("manifest.json")
                if info.file_size > 1024 * 1024:
                    raise ValueError("BACKUP-002 manifest 大小異常")
                manifest = json.loads(bundle.read("manifest.json"))
                if not isinstance(manifest, dict):
                    raise ValueError("BACKUP-002 manifest 必須是物件")
                if not isinstance(manifest.get("important_table_counts", {}), dict):
                    raise ValueError("BACKUP-002 important_table_counts 必須是物件")
                raw_version = manifest.get("backup_format_version", manifest.get("schema_version", 0))
                if raw_version is None:
                    raise ValueError("BACKUP-002 備份格式版本不可為 null")
                version = int(raw_version)
                expected = (
                    {"inktime.sqlite3", "manifest.json"}
                    if version == 1
                    else {"inktime.sqlite3", "settings.json", "manifest.json"}
                )
                if version not in {1, BACKUP_FORMAT_VERSION} or names != expected:
                    raise ValueError("BACKUP-002 備份內容或格式版本不受支援")
                if bundle.getinfo("inktime.sqlite3").file_size > 1024**4:
                    raise ValueError("BACKUP-002 SQLite 備份大小異常")
                if version == BACKUP_FORMAT_VERSION:
                    files = manifest.get("files") or {}
                    if not isinstance(files, dict):
                        raise ValueError("BACKUP-002 files 必須是物件")
                    for name in ("inktime.sqlite3", "settings.json"):
                        expected_file = files.get(name) or {}
                        if not isinstance(expected_file, dict):
                            raise ValueError("BACKUP-002 檔案 metadata 必須是物件")
                        with bundle.open(name) as stream:
                            digest, size = _stream_sha256(stream)
                        if digest != expected_file.get("sha256") or size != int(
                            expected_file.get("size", -1)
                        ):
                            raise ValueError(f"BACKUP-003 {name} 完整性驗證失敗")
        except (OSError, zipfile.BadZipFile, json.JSONDecodeError, KeyError, TypeError, OverflowError) as exc:
            raise ValueError("BACKUP-002 備份格式損壞") from exc
        return manifest

    def _extract_database(self, archive: Path, destination: Path) -> dict:
        with archive.open("rb") as handle:
            manifest = self.validate(handle)
            digest, size = sha256(), 0
            with zipfile.ZipFile(handle) as bundle, bundle.open("inktime.sqlite3") as source, destination.open("wb") as target:
                declared = bundle.getinfo("inktime.sqlite3").file_size
                _require_space(destination.parent, declared)
                while chunk := source.read(1024 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
                    if size > declared:
                        raise ValueError("BACKUP-002 SQLite 超過宣告大小")
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            if int(manifest.get("backup_format_version", manifest.get("schema_version", 0))) == BACKUP_FORMAT_VERSION:
                expected = manifest["files"]["inktime.sqlite3"]
                if expected["sha256"] != digest.hexdigest() or int(expected["size"]) != size:
                    raise ValueError("BACKUP-003 還原串流與備份摘要不符")
        return manifest

    @staticmethod
    def _validate_restore_database(
        path: Path, manifest: dict | None = None, *, require_platform_tables: bool = True
    ) -> dict[str, int]:
        connection = sqlite3.connect(path)
        try:
            _check_foreign_keys(connection)
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or str(integrity[0]) != "ok":
                raise ValueError("RESTORE-002 還原資料庫 integrity_check 失敗")
            tables = {
                str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            required = {"schema_migrations", "photos", "jobs", "photo_analysis"}
            if require_platform_tables and not required <= tables:
                raise ValueError("RESTORE-002 還原資料庫缺少重要資料表")
            if "migration_history" in tables:
                running = connection.execute(
                    "SELECT 1 FROM migration_history WHERE migration_status='running' LIMIT 1"
                ).fetchone()
                if running:
                    raise ValueError("RESTORE-003 備份含未完成 Migration")
            counts = _database_counts(connection)
            expected = (manifest or {}).get("important_table_counts") or {}
            for table, count in expected.items():
                if table not in counts:
                    raise ValueError(f"RESTORE-004 缺少重要資料表 {table}")
                if int(count) != counts[table]:
                    raise ValueError(f"RESTORE-004 {table} 筆數驗證失敗")
            return counts
        finally:
            connection.close()

    @staticmethod
    def _checkpoint_offline(path: Path) -> None:
        # Do not detach WAL frames from either database before a verified checkpoint.
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=0)
        try:
            busy, frames, synced = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy or frames != synced:
                raise RuntimeError("RESTORE-005 SQLite 仍在使用中，已停止還原")
        finally:
            connection.close()
        with path.open("rb") as stream:
            os.fsync(stream.fileno())
        _fsync_directory(path.parent)

    def _snapshot_current(self) -> Path:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        destination = self.backup_dir / f"inktime-pre-restore-{stamp}.sqlite3"
        descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        source = sqlite3.connect(self.database.path)
        target = sqlite3.connect(destination)
        try:
            source.backup(target)
            _check_foreign_keys(target)
            if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("RESTORE-005 目前資料庫安全副本失敗")
        finally:
            target.close()
            source.close()
        with destination.open("rb") as handle:
            os.fsync(handle.fileno())
        self._prune_safety_snapshots(destination)
        return destination

    def _prune_safety_snapshots(self, latest: Path) -> None:
        """Keep the just-verified recovery point under all retention limits."""
        cutoff = datetime.now(timezone.utc).timestamp() - 30 * 86400
        snapshots = sorted(
            self.backup_dir.glob("inktime-pre-restore-*.sqlite3"),
            key=lambda path: path.name, reverse=True,
        )
        retained_bytes = latest.stat().st_size
        retained_count = 1
        for path in snapshots:
            if path == latest:
                continue
            stat = path.stat()
            if stat.st_mtime < cutoff or retained_count >= 3 or retained_bytes + stat.st_size > 2 * 1024**3:
                path.unlink()
            else:
                path.chmod(0o600)
                retained_bytes += stat.st_size
                retained_count += 1

    @staticmethod
    def _check_schema(database: Database, version: int) -> None:
        from inktime.app.db.migrations import _draft_natural_d_migration, _draft_seasonal_migration

        expected = {m.version: m.name for m in MIGRATIONS if m.version <= version}
        if _draft_natural_d_migration(database):
            expected[71] = next(m.name for m in MIGRATIONS if m.version == 75)
        if _draft_seasonal_migration(database):
            expected[72] = next(m.name for m in MIGRATIONS if m.version == 74)
        with database.session() as connection:
            stored = dict(connection.execute("SELECT version,name FROM schema_migrations"))
            if not stored or stored != expected:
                raise ValueError("RESTORE-006 遷移歷史缺漏或名稱不符")
            for minimum, table, column in (
                (1, "users", "id"),
                (1, "users", "username"),
                (1, "users", "password_hash"),
                (1, "users", "role"),
                (1, "users", "enabled"),
                (1, "users", "failed_attempts"),
                (1, "users", "locked_until"),
                (1, "users", "password_changed_at"),
                (1, "users", "created_at"),
                (1, "users", "last_login_at"),
                (1, "login_attempts", "id"),
                (1, "login_attempts", "username"),
                (1, "login_attempts", "ip_address"),
                (1, "login_attempts", "succeeded"),
                (1, "login_attempts", "attempted_at"),
                (81, "job_items", "analysis_content_sha256"),
                (81, "batch_result_files", "line_count"),
                (82, "openai_backfill_control", "monthly_cursor"),
                (84, "scheduled_tasks", "retry_occurrence_at"),
            ):
                if minimum <= version and not connection.execute(
                    "SELECT 1 FROM pragma_table_info(?) WHERE name=?", (table, column),
                ).fetchone():
                    raise ValueError(f"RESTORE-006 缺少 {table}.{column}")
            if version >= 84 and not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_api_usage_started_julian'"
            ).fetchone():
                raise ValueError("RESTORE-006 缺少用量時間索引")
            if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='migration_history'").fetchone():
                if connection.execute("SELECT 1 FROM migration_history WHERE migration_status='running' LIMIT 1").fetchone():
                    raise ValueError("RESTORE-006 備份仍有未完成的遷移，請先核對")

    def _replace_offline(
        self, staged: Path, *, manifest: dict | None, exact_snapshot: bool = False
    ) -> tuple[Path | None, dict[str, int]]:
        runtime_lock = self.database.acquire_runtime_lock(exclusive=True, blocking=False)
        safety_copy: Path | None = None
        replaced = False
        try:
            self._validate_restore_database(staged, manifest, require_platform_tables=True)
            staged_database = Database(staged)
            staged_version = staged_database.schema_version()
            latest_version = MIGRATIONS[-1].version
            manifest_version = (manifest or {}).get("database_schema_version")
            if manifest_version is not None and int(manifest_version) != staged_version:
                raise ValueError("RESTORE-006 manifest 與 SQLite Schema Version 不一致")
            if staged_version > latest_version:
                raise ValueError(
                    f"RESTORE-006 備份 Schema Version {staged_version} 高於目前支援版本 {latest_version}"
                )
            self._check_schema(staged_database, staged_version)
            migrated = False
            if staged_version < latest_version and not exact_snapshot:
                migrate(staged_database)
                self._validate_restore_database(staged)
                self._check_schema(staged_database, latest_version)
                migrated = True
            self._checkpoint_offline(staged)
            sidecars = [Path(f"{self.database.path}{suffix}") for suffix in ("-wal", "-shm", "-journal")]
            if self.database.path.exists():
                self._checkpoint_offline(self.database.path)
                _require_space(self.backup_dir, self.database.path.stat().st_size)
                safety_copy = self._snapshot_current()
            elif any(path.exists() or path.is_symlink() for path in sidecars):
                raise ValueError("RESTORE-005 目標有殘留交易檔，請改用空目錄")
            # Fence new paid work before the database swap, including exact snapshots.
            guard = self.database.path.with_suffix(self.database.path.suffix + ".paid-reconciliation-required")
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=guard.parent,
                                             prefix=".paid-restore-", delete=False) as handle:
                guard_temporary = Path(handle.name)
                json.dump({"restored_at": datetime.now(timezone.utc).isoformat(),
                           "requires_external_billing_reconciliation": True}, handle)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.replace(guard_temporary, guard)
                _fsync_directory(guard.parent)
            finally:
                guard_temporary.unlink(missing_ok=True)
            staged.chmod(0o600)
            if safety_copy is None:
                # Never overwrite a database created during disaster recovery.
                os.link(staged, self.database.path)
            else:
                for path in sidecars[:2]:
                    path.unlink(missing_ok=True)
                os.replace(staged, self.database.path)
            replaced = True
            _fsync_directory(self.database.path.parent)
            # The manifest records counts as they were when the backup was taken.
            # If migrations ran above, a data-fixing migration may legitimately
            # have changed them, so comparing post-migration counts against the
            # pre-migration manifest would fail a restore that actually
            # succeeded.  Enforce the count contract only when the snapshot was
            # restored at its original schema version.
            counts = self._validate_restore_database(
                self.database.path, None if migrated else manifest
            )
            if Database(self.database.path).integrity_check(full=True) != "ok":
                raise ValueError("RESTORE-002 還原後 integrity_check 失敗")
            return safety_copy, counts
        except Exception as restore_error:
            recovery_verified = False
            try:
                if replaced and safety_copy is not None and safety_copy.is_file():
                    recovery_verified = self._recover_original(safety_copy)
            finally:
                from inktime.app.core.atomic_files import write_private_bytes
                receipt = {"failed_at": datetime.now(timezone.utc).isoformat(),
                           "error_type": type(restore_error).__name__, "database_replaced": replaced,
                           "original_database_recovered": recovery_verified,
                           "requires_external_billing_reconciliation": self.database.path.with_suffix(self.database.path.suffix + ".paid-reconciliation-required").exists()}
                write_private_bytes(self.backup_dir / "restore-last-failure.json", json.dumps(receipt).encode())
            raise
        finally:
            runtime_lock.close()

    def _recover_original(self, safety_copy: Path) -> bool:
        if safety_copy.is_file():
            recovery_handle = tempfile.NamedTemporaryFile(
                dir=self.database.path.parent,
                prefix=".inktime-recovery-",
                suffix=".sqlite3",
                delete=False,
            )
            recovery = Path(recovery_handle.name)
            recovery_handle.close()
            try:
                shutil.copy2(safety_copy, recovery)
                self._validate_restore_database(recovery)
                self._checkpoint_offline(recovery)
                self._checkpoint_offline(self.database.path)
                for suffix in ("-wal", "-shm"):
                    Path(f"{self.database.path}{suffix}").unlink(missing_ok=True)
                os.replace(recovery, self.database.path)
                _fsync_directory(self.database.path.parent)
            finally:
                recovery.unlink(missing_ok=True)
            self._validate_restore_database(self.database.path)
            return Database(self.database.path).integrity_check(full=True) == "ok"
        return False

    def last_restore_failure(self) -> dict | None:
        path = self.backup_dir / "restore-last-failure.json"
        try:
            with path.open("rb") as handle:
                raw = handle.read(8193)
            value = json.loads(raw) if len(raw) <= 8192 else None
            return value if isinstance(value, dict) else None
        except (OSError, ValueError):
            return None

    def restore(self, archive: Path, *, exact_snapshot: bool = False) -> dict:
        """離線原子還原；任一步失敗均保持或自動回復原資料庫。"""

        handle = tempfile.NamedTemporaryFile(
            dir=self.database.path.parent,
            prefix=".inktime-restore-",
            suffix=".sqlite3",
            delete=False,
        )
        staged = Path(handle.name)
        handle.close()
        try:
            manifest = self._extract_database(archive, staged)
            safety_copy, counts = self._replace_offline(
                staged, manifest=manifest, exact_snapshot=exact_snapshot
            )
            return {
                "status": "restored",
                "safety_copy": str(safety_copy) if safety_copy is not None else None,
                "schema_version": Database(self.database.path).schema_version(),
                "important_table_counts": counts,
            }
        finally:
            staged.unlink(missing_ok=True)
            _cleanup_database_sidecars(staged)

    def restore_sqlite_snapshot(self, snapshot: Path, *, exact_snapshot: bool = False) -> dict:
        """供 pre-migration 原始 SQLite 備份使用的相同離線回滾路徑。"""

        handle = tempfile.NamedTemporaryFile(
            dir=self.database.path.parent,
            prefix=".inktime-rollback-",
            suffix=".sqlite3",
            delete=False,
        )
        staged = Path(handle.name)
        handle.close()
        try:
            _require_space(staged.parent, snapshot.stat().st_size)
            shutil.copyfile(snapshot, staged)
            safety_copy, counts = self._replace_offline(
                staged, manifest=None, exact_snapshot=exact_snapshot
            )
            return {
                "status": "restored",
                "safety_copy": str(safety_copy) if safety_copy is not None else None,
                "schema_version": Database(self.database.path).schema_version(),
                "important_table_counts": counts,
            }
        finally:
            staged.unlink(missing_ok=True)
            _cleanup_database_sidecars(staged)

    def enforce_retention(self, keep: int) -> int:
        removed = 0
        for path in [entry for entry in self.list() if entry.name.startswith("inktime-backup-auto-")][max(1, keep) :]:
            try:
                path.unlink(missing_ok=True)
                removed += 1
            except OSError as error:
                log_event(
                    logging.getLogger(__name__), logging.WARNING,
                    "Backup retention could not remove an expired backup",
                    event="backup_retention_delete_failed", error_code="BACKUP-001",
                    failure_class=type(error).__name__, details={"filename": path.name},
                )
        return removed
