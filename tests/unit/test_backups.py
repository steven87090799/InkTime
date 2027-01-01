from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import zipfile

import pytest

from inktime.app.db import Database, RuntimeLockError, migrate
from inktime.app.db.migrations import MIGRATIONS
from inktime.app.bootstrap import bootstrap_services
from inktime.app.core.runtime_config import RuntimeConfig
from inktime.app.factory import create_app
from inktime.app.repositories.auth import AuthRepository
from inktime.app.repositories.devices import DeviceRepository
from inktime.app.repositories.resilience import ResilienceRepository
from inktime.app.services.backups import BackupService


def seed(database: Database, *, extra_photo: bool = False) -> None:
    with database.session() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO libraries(id,name,root_path,created_at,updated_at) VALUES ('lib','相簿','/photos',datetime('now'),datetime('now'))"
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO photos(
                id,library_id,relative_path,sha256,status,favorite,captured_at,captured_date,
                captured_month_day,capture_date_status,created_at,updated_at
            ) VALUES (
                'photo','lib','memory.jpg',
                'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
                'analyzed',1,'2024-02-29T12:30:00','2024-02-29','02-29','valid',
                datetime('now'),datetime('now')
            )
            """
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO photo_analysis(
                id,photo_id,schema_version,stage,caption,types_json,raw_json,created_at
            ) VALUES (1,'photo',1,'high','重要分析','[]','{}',datetime('now'))
            """
        )
        connection.execute(
            "INSERT OR REPLACE INTO secrets(key,encrypted_value,updated_at) VALUES ('provider.test.api_key',?,datetime('now'))",
            (b"full-api-key-must-not-be-backed-up",),
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO releases(
                id,display_type,width,height,pixel_format,manifest_json,status,created_at,render_profile
            ) VALUES ('release','epaper',480,800,'2bpp','{}','published',datetime('now'),'safe_4c')
            """
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO display_history(photo_id,history_date,selection_method,release_id,displayed_at)
            VALUES ('photo','2020-07-22','random_history_day','release',datetime('now'))
            """
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO jobs(
                id,kind,name,status,strategy,settings_json,created_at
            ) VALUES ('scheduled-backup','backup','排程備份','pending','local','{}',datetime('now'))
            """
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO settings(
                key,category,value_json,value_type,requires_restart,updated_at
            ) VALUES ('backup.retention','備份','14','integer',0,datetime('now'))
            """
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO settings_snapshots(
                id,created_at,actor_id,source_ip,reason,before_json,after_json,
                changed_keys_json,schema_version,application_version
            ) VALUES (
                'settings-snapshot',datetime('now'),'admin','127.0.0.1','備份測試',
                '{"backup.retention":14}','{"backup.retention":21}',
                '["backup.retention"]',1,'test'
            )
            """
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO settings_snapshot_items(
                snapshot_id,key,old_value_json,new_value_json,restored_default
            ) VALUES ('settings-snapshot','backup.retention','14','21',0)
            """
        )
        if extra_photo:
            connection.execute(
                """
                INSERT OR IGNORE INTO photos(id,library_id,relative_path,status,created_at,updated_at)
                VALUES ('extra','lib','extra.jpg','preprocessed',datetime('now'),datetime('now'))
                """
            )


def make_service(tmp_path: Path) -> tuple[Database, BackupService]:
    database = Database(tmp_path / "inktime.db")
    migrate(database)
    return database, BackupService(database, tmp_path / "backups")


CURRENT_SCHEMA_VERSION = max(migration.version for migration in MIGRATIONS)


def test_repeated_backups_leave_other_sqlite_connections_unchanged(tmp_path):
    database, service = make_service(tmp_path)
    seed(database)
    with sqlite3.connect(database.path) as observer:
        original_directory = observer.execute("PRAGMA temp_store_directory").fetchall()
        observer.execute("CREATE TEMP TABLE backup_observer(value TEXT)")
        observer.execute("INSERT INTO backup_observer VALUES ('retained')")
        observer.commit()
        for _ in range(2):
            archive = service.create()
            assert archive.exists()
            assert observer.execute("PRAGMA temp_store_directory").fetchall() == original_directory
            assert observer.execute("SELECT value FROM backup_observer").fetchone()[0] == "retained"
    assert not list(service.backup_dir.glob(".inktime-snapshot-*"))


def test_backup_excludes_secrets_and_restores_analysis_and_photo_state(tmp_path):
    database, service = make_service(tmp_path)
    seed(database)

    archive = service.create()
    manifest = service.validate(archive)

    assert manifest["backup_format_version"] == 2
    assert manifest["database_schema_version"] == CURRENT_SCHEMA_VERSION
    assert manifest["secrets_policy"] == "excluded"
    assert manifest["important_table_counts"]["photos"] == 1
    assert manifest["important_table_counts"]["releases"] == 1
    assert manifest["important_table_counts"]["jobs"] == 1
    assert manifest["important_table_counts"]["display_history"] == 1
    assert manifest["important_table_counts"]["settings_snapshots"] == 1
    assert manifest["important_table_counts"]["settings_snapshot_items"] == 1
    with zipfile.ZipFile(archive) as bundle:
        backed_up_database = tmp_path / "backed-up.sqlite3"
        backed_up_database.write_bytes(bundle.read("inktime.sqlite3"))
        settings = json.loads(bundle.read("settings.json"))
    with Database(backed_up_database).session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM secrets").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM settings_snapshots").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM settings_snapshot_items").fetchone()[0] == 1
    assert settings["secrets_included"] is False
    assert settings["settings"][0]["key"] == "backup.retention"
    assert b"full-api-key-must-not-be-backed-up" not in backed_up_database.read_bytes()

    with database.session() as connection:
        connection.execute(
            "UPDATE photos SET captured_at=NULL,captured_date=NULL,captured_month_day=NULL,"
            "capture_date_status='missing' WHERE id='photo'"
        )
    seed(database, extra_photo=True)
    restored = service.restore(archive)
    assert database.path.with_suffix(database.path.suffix + ".paid-reconciliation-required").exists()

    assert restored["schema_version"] == CURRENT_SCHEMA_VERSION
    assert Path(restored["safety_copy"]).is_file()
    with database.session() as connection:
        photo = connection.execute("SELECT favorite,status FROM photos WHERE id='photo'").fetchone()
        assert tuple(photo) == (1, "analyzed")
        assert connection.execute("SELECT caption FROM photo_analysis WHERE photo_id='photo'").fetchone()[0] == "重要分析"
        assert connection.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM releases").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM display_history").fetchone()[0] == 1
        assert connection.execute("SELECT status FROM jobs").fetchone()[0] == "pending"
        assert connection.execute("SELECT COUNT(*) FROM secrets").fetchone()[0] == 0
        captured = connection.execute(
            "SELECT captured_at,captured_date,captured_month_day,capture_date_status "
            "FROM photos WHERE id='photo'"
        ).fetchone()
        assert tuple(captured) == (
            "2024-02-29T12:30:00",
            "2024-02-29",
            "02-29",
            "valid",
        )
        assert (
            connection.execute(
                "SELECT id FROM photos INDEXED BY idx_photos_captured_month_day "
                "WHERE captured_month_day='02-29'"
            ).fetchone()[0]
            == "photo"
        )
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert not list(tmp_path.glob(".inktime-restore-*"))


def test_corrupt_backup_never_overwrites_current_database(tmp_path):
    database, service = make_service(tmp_path)
    seed(database)
    archive = service.create()
    corrupt = tmp_path / "backups" / "inktime-backup-corrupt.zip"
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(corrupt, "w") as target:
        for name in source.namelist():
            payload = source.read(name)
            if name == "inktime.sqlite3":
                payload = payload[: max(1, len(payload) // 2)]
            target.writestr(name, payload)

    with pytest.raises(ValueError, match="BACKUP-003"):
        service.restore(corrupt)

    with database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 1
        assert connection.execute("SELECT caption FROM photo_analysis WHERE photo_id='photo'").fetchone()[0] == "重要分析"


@pytest.mark.parametrize("invalid", [None, [1], {"files": [1]},
    {"files": {"inktime.sqlite3": [1]}}, {"important_table_counts": [1]}])
def test_malformed_backup_manifest_fails_before_database_replacement(tmp_path, invalid):
    database, service = make_service(tmp_path)
    seed(database)
    archive = service.create()
    corrupt = tmp_path / "backups" / "inktime-backup-bad-manifest.zip"
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(corrupt, "w") as target:
        manifest = json.loads(source.read("manifest.json"))
        malformed = {**manifest, **invalid} if isinstance(invalid, dict) else invalid
        for name in source.namelist():
            payload = json.dumps(malformed).encode() if name == "manifest.json" else source.read(name)
            target.writestr(name, payload)
    with pytest.raises(ValueError, match="BACKUP-002"):
        service.restore(corrupt)
    with database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 1
        assert connection.execute("SELECT caption FROM photo_analysis WHERE photo_id='photo'").fetchone()[0] == "重要分析"


def test_restore_requires_all_runtime_processes_to_be_stopped(tmp_path):
    database, service = make_service(tmp_path)
    seed(database)
    archive = service.create()
    runtime_lock = database.acquire_runtime_lock(exclusive=False)
    try:
        with pytest.raises(RuntimeLockError, match="RESTORE-001"):
            service.restore(archive)
    finally:
        runtime_lock.close()
    with database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 1


def test_post_replace_validation_failure_automatically_recovers_current_database(monkeypatch, tmp_path):
    database, service = make_service(tmp_path)
    seed(database)
    archive = service.create()
    seed(database, extra_photo=True)
    original_validate = service._validate_restore_database
    calls = 0

    def fail_after_replace(path, manifest=None, *, require_platform_tables=True):
        nonlocal calls
        calls += 1
        if path == database.path and manifest is not None and calls >= 2:
            raise ValueError("forced post-restore failure")
        return original_validate(path, manifest, require_platform_tables=require_platform_tables)

    monkeypatch.setattr(service, "_validate_restore_database", fail_after_replace)
    with pytest.raises(ValueError, match="forced post-restore failure"):
        service.restore(archive)

    with database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 2
        assert connection.execute("SELECT caption FROM photo_analysis WHERE photo_id='photo'").fetchone()[0] == "重要分析"
    assert service.last_restore_failure()["original_database_recovered"] is True
    assert service.last_restore_failure()["requires_external_billing_reconciliation"] is True
    assert database.path.with_suffix(database.path.suffix + ".paid-reconciliation-required").exists()


def test_restore_directory_fsync_failure_recovers_original_database(monkeypatch, tmp_path):
    import inktime.app.services.backups as backup_module

    database, service = make_service(tmp_path)
    seed(database)
    archive = service.create()
    seed(database, extra_photo=True)
    original_fsync = backup_module._fsync_directory
    failed = False

    def fail_once(path):
        nonlocal failed
        if path == database.path.parent and not failed:
            failed = True
            raise OSError("forced directory fsync failure")
        original_fsync(path)

    monkeypatch.setattr(backup_module, "_fsync_directory", fail_once)
    with pytest.raises(OSError, match="forced directory fsync failure"):
        service.restore(archive)
    assert failed
    with database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 2
        assert connection.execute("SELECT caption FROM photo_analysis WHERE photo_id='photo'").fetchone()[0] == "重要分析"


def test_empty_sqlite_snapshot_is_rejected_before_current_database_is_touched(tmp_path):
    database, service = make_service(tmp_path)
    seed(database)
    invalid = tmp_path / "empty.sqlite3"
    sqlite3.connect(invalid).close()

    with pytest.raises(ValueError, match="RESTORE-002"):
        service.restore_sqlite_snapshot(invalid)

    with database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 1
        assert connection.execute("SELECT caption FROM photo_analysis WHERE photo_id='photo'").fetchone()[0] == "重要分析"


def test_exact_snapshot_restore_does_not_run_forward_migrations(monkeypatch, tmp_path):
    import inktime.app.db.migrations as migration_module
    import inktime.app.services.backups as backup_module

    database, service = make_service(tmp_path)
    old = Database(tmp_path / "old.sqlite3")
    with monkeypatch.context() as patch:
        patch.setattr(migration_module, "MIGRATIONS", MIGRATIONS[:-1])
        migrate(old)
    old_version = old.schema_version()
    with old.session() as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def forbidden_migration(*args, **kwargs):
        raise AssertionError("exact rollback must not migrate")

    monkeypatch.setattr(backup_module, "migrate", forbidden_migration)
    restored = service.restore_sqlite_snapshot(old.path, exact_snapshot=True)
    assert restored["schema_version"] == old_version
    assert database.schema_version() == old_version


def test_fresh_volume_restore_preserves_platform_identity_and_roles(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    source_database = Database(source / "inktime.db")
    migrate(source_database)
    seed(source_database)
    AuthRepository(source_database).create_initial_administrator("restore-admin", "restore-test-passphrase")
    source_devices = DeviceRepository(source_database, "restore-pepper")
    device_id, device_token = source_devices.create("restore-device")
    source_queue = ResilienceRepository(source_database)
    source_queue.ensure_queue(device_id)
    queue_item = source_queue.enqueue_release(device_id=device_id, release_id="release")
    with source_database.session() as connection:
        connection.execute("UPDATE settings SET value_json='21' WHERE key='backup.retention'")

    archive = BackupService(source_database, source / "backups").create()
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    restored_database = Database(fresh / "inktime.db")
    migrate(restored_database)
    restored = BackupService(restored_database, fresh / "backups").restore(archive)

    assert restored["schema_version"] == CURRENT_SCHEMA_VERSION
    assert AuthRepository(restored_database).authenticate("restore-admin", "restore-test-passphrase")
    assert DeviceRepository(restored_database, "restore-pepper").authenticate(device_token, "203.0.113.20")
    with restored_database.session() as connection:
        assert connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert connection.execute("SELECT COUNT(*) FROM secrets").fetchone()[0] == 0
        assert (
            connection.execute(
                "SELECT release_id FROM device_content_queue_items WHERE id=?",
                (queue_item["id"],),
            ).fetchone()[0]
            == "release"
        )
        assert (
            connection.execute("SELECT value_json FROM settings WHERE key='backup.retention'").fetchone()[0]
            == "21"
        )

    runtime = RuntimeConfig.from_sources(
        environ={},
        base_dir=fresh,
        environment="test",
        database_path=fresh / "inktime.db",
        data_dir=fresh,
        release_dir=fresh / "releases",
        backup_dir=fresh / "backups",
        cache_dir=fresh / "cache",
        photo_dir=fresh / "photos",
        testing=True,
        development=False,
        cookie_secure=False,
    )
    app = create_app(runtime)
    client = app.test_client()
    client.get("/login")
    with client.session_transaction() as session:
        csrf_token = str(session["csrf_token"])
    response = client.post(
        "/login",
        data={
            "username": "restore-admin",
            "password": "restore-test-passphrase",
            "csrf_token": csrf_token,
        },
    )
    assert response.status_code == 302
    with client.session_transaction() as session:
        assert session.get("user_id")
    app.extensions["inktime_service_container"].close()

    worker = bootstrap_services(runtime, role="worker")
    scheduler = bootstrap_services(runtime, role="scheduler")
    try:
        assert worker.role == "worker"
        assert scheduler.role == "scheduler"
    finally:
        scheduler.close()
        worker.close()


def test_safety_snapshots_are_private_and_keep_latest_verified_point(tmp_path):
    import os
    import stat

    database, service = make_service(tmp_path)
    seed(database)
    snapshots = [service._snapshot_current() for _ in range(5)]
    remaining = list(service.backup_dir.glob("inktime-pre-restore-*.sqlite3"))
    assert len(remaining) == 3
    assert snapshots[-1] in remaining
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in remaining)
    for path in remaining:
        os.utime(path, (1, 1))
    latest = service._snapshot_current()
    assert list(service.backup_dir.glob("inktime-pre-restore-*.sqlite3")) == [latest]
    with sqlite3.connect(latest) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


@pytest.mark.parametrize("failure_stage", ["copy", "verify"])
def test_backup_failure_cleans_temporary_files_without_publishing(tmp_path, monkeypatch, failure_stage):
    import inktime.app.services.backups as module

    database, service = make_service(tmp_path)
    seed(database)
    existing = service.create()
    original = existing.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("injected backup failure")

    if failure_stage == "copy":
        monkeypatch.setattr(module, "_copy_file_to_open_fd", fail)
    else:
        monkeypatch.setattr(service, "validate", fail)
    with pytest.raises(OSError, match="injected backup failure"):
        service.create()
    assert existing.read_bytes() == original
    assert list(service.backup_dir.iterdir()) == [existing]


def test_backup_second_temp_allocation_failure_preserves_old_archive(tmp_path, monkeypatch):
    import errno

    import inktime.app.services.backups as module

    database, service = make_service(tmp_path)
    seed(database)
    existing = service.create()
    original = existing.read_bytes()
    create_temp = module.tempfile.NamedTemporaryFile
    handles = []

    def fail_archive_allocation(*args, **kwargs):
        if kwargs.get("prefix") == ".inktime-archive-":
            raise OSError(errno.ENOSPC, "no space left for temporary archive")
        handle = create_temp(*args, **kwargs)
        handles.append(handle)
        return handle

    monkeypatch.setattr(module.tempfile, "NamedTemporaryFile", fail_archive_allocation)
    with pytest.raises(OSError) as error:
        service.create()
    assert error.value.errno == errno.ENOSPC
    assert len(handles) == 1 and handles[0].closed
    assert list(service.backup_dir.iterdir()) == [existing]
    assert existing.read_bytes() == original


def test_backup_open_fd_keeps_destination_inode_and_rejects_source_symlink(tmp_path):
    import os
    import tempfile
    from inktime.app.services.backups import _copy_file_to_open_fd

    source = tmp_path / "source"
    source.write_bytes(b"durable source")
    descriptor, name = tempfile.mkstemp(dir=tmp_path)
    try:
        inode = os.fstat(descriptor).st_ino
        _copy_file_to_open_fd(source, descriptor)
        assert Path(name).stat().st_ino == inode
        assert Path(name).read_bytes() == source.read_bytes()
        link = tmp_path / "symlink"
        link.symlink_to(source)
        with pytest.raises(OSError):
            _copy_file_to_open_fd(link, descriptor)
    finally:
        os.close(descriptor)


def test_real_backup_restore_preserves_paid_state_after_database_restart(tmp_path):
    from scripts.ci.persistence_fixture import seed as seed_paid, verify as verify_paid

    database, service = make_service(tmp_path)
    seed(database)
    with sqlite3.connect(database.path) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        seed_paid(connection)
    device_id, device_token = DeviceRepository(database, "paid-restore-pepper").create("paid-restore-device")
    archive = service.create()
    manifest = service.validate(archive)
    for table in ("billable_operations", "budget_reservations", "provider_quota_state"):
        assert manifest["important_table_counts"][table] == 1
    with database.transaction() as connection:
        connection.execute("UPDATE devices SET name='changed' WHERE id=?", (device_id,))
        connection.execute("UPDATE settings SET value_json='99' WHERE key='backup.retention'")
        connection.execute("DELETE FROM api_usage")
        connection.execute("DELETE FROM billable_operations")
        connection.execute("DELETE FROM budget_reservations")
        connection.execute("DELETE FROM provider_quota_state")
        connection.execute("UPDATE photo_analysis SET caption='changed'")
    service.restore(archive)
    restarted = Database(database.path)
    assert DeviceRepository(restarted, "paid-restore-pepper").authenticate(device_token, "203.0.113.20")
    with sqlite3.connect(restarted.path) as connection:
        assert connection.execute("SELECT name FROM devices WHERE id=?", (device_id,)).fetchone()[0] == "paid-restore-device"
        assert connection.execute("SELECT value_json FROM settings WHERE key='backup.retention'").fetchone()[0] == "14"
        verify_paid(connection)
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert connection.execute("SELECT caption FROM photo_analysis WHERE photo_id='photo'").fetchone()[0] == "重要分析"


def test_automatic_retention_preserves_manual_and_legacy_archives(tmp_path):
    import os
    _, service = make_service(tmp_path)
    service.backup_dir.mkdir(exist_ok=True)
    names = ["inktime-backup-legacy.zip", "inktime-backup-manual.zip",
             "inktime-backup-auto-old.zip", "inktime-backup-auto-new.zip"]
    for index, name in enumerate(names):
        path = service.backup_dir / name
        path.write_bytes(b"fixture archive")
        os.utime(path, (1000 + index, 1000 + index))
    assert service.enforce_retention(1) == 1
    assert not (service.backup_dir / "inktime-backup-auto-old.zip").exists()
    assert (service.backup_dir / "inktime-backup-auto-new.zip").exists()
    assert (service.backup_dir / "inktime-backup-legacy.zip").exists()
    assert (service.backup_dir / "inktime-backup-manual.zip").exists()


def test_same_version_restore_stops_before_replacement_on_orphan(tmp_path):
    import sqlite3

    database, service = make_service(tmp_path)
    seed(database)
    orphan = tmp_path / "untrusted.sqlite3"
    with database.session() as source, sqlite3.connect(orphan) as target:
        source.backup(target)
        target.execute("PRAGMA foreign_keys=OFF")
        target.execute("UPDATE photos SET library_id='missing' WHERE id='photo'")
        target.commit()
    target.close()
    with pytest.raises(ValueError, match="外鍵"):
        service._validate_restore_database(orphan)
    with database.session() as connection:
        assert connection.execute("SELECT library_id FROM photos WHERE id='photo'").fetchone()[0] == "lib"


def test_restore_rejects_missing_login_table_before_swap(tmp_path):
    import sqlite3
    from contextlib import closing

    database, service = make_service(tmp_path)
    invalid = tmp_path / "missing-users.sqlite3"
    with database.session() as source, closing(sqlite3.connect(invalid)) as target:
        source.backup(target)
        target.execute("DROP TABLE users")
        target.commit()
    with pytest.raises(ValueError, match="users"):
        service.restore_sqlite_snapshot(invalid)
    with database.session() as connection:
        connection.execute("SELECT username FROM users LIMIT 1")
    assert not database.path.with_suffix(database.path.suffix + ".paid-reconciliation-required").exists()


def test_restore_to_empty_volume_and_insufficient_space(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import shutil

    database, service = make_service(tmp_path)
    archive = service.create()
    target = Database(tmp_path / "fresh.db")
    restore = BackupService(target, service.backup_dir)
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
        with pytest.raises(ValueError, match="BACKUP-004"):
            restore.restore(archive)
        assert not target.path.exists()
    assert restore.restore(archive)["safety_copy"] is None
    assert target.schema_version() == database.schema_version()
    assert target.integrity_check(full=True) == "ok"


def test_backup_space_includes_pages_waiting_in_wal(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import shutil

    database, service = make_service(tmp_path)
    with database.session() as connection:
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("CREATE TABLE backup_wal_space_fixture (payload BLOB)")
        connection.execute("INSERT INTO backup_wal_space_fixture VALUES (zeroblob(2097152))")
        logical_bytes = connection.execute("PRAGMA page_count").fetchone()[0] * connection.execute(
            "PRAGMA page_size"
        ).fetchone()[0]
        physical_bytes = database.path.stat().st_size
        assert logical_bytes > physical_bytes
        monkeypatch.setattr(shutil, "disk_usage", lambda _path: SimpleNamespace(free=2 * physical_bytes))
        with pytest.raises(ValueError, match="BACKUP-004"):
            service.create(include_secrets=True)
        assert not list(service.backup_dir.glob("inktime-backup-*.zip"))
        assert connection.execute("SELECT length(payload) FROM backup_wal_space_fixture").fetchone()[0] == 2097152


def test_migration_backup_is_published_only_after_file_is_synced(tmp_path, monkeypatch):
    import stat
    from inktime.app.db import migrations

    database, service = make_service(tmp_path)
    first = migrations.backup_database(database, service.backup_dir)
    assert first is not None
    assert stat.S_IMODE(first.stat().st_mode) == 0o600
    before = first.read_bytes()

    def fail_sync(_descriptor):
        raise OSError("simulated snapshot sync failure")

    with monkeypatch.context() as patch:
        patch.setattr(migrations.os, "fsync", fail_sync)
        with pytest.raises(OSError, match="sync failure"):
            migrations.backup_database(database, service.backup_dir)
    assert list(service.backup_dir.glob("*-pre-migration-*.sqlite3")) == [first]
    assert not list(service.backup_dir.glob(".pre-migration-*.tmp"))
    assert first.read_bytes() == before
    assert database.integrity_check(full=True) == "ok"
