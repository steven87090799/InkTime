from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import subprocess
import json

import pytest

from inktime.app.core.security import redact
from inktime.app.db import Database, migrate
from inktime.app.repositories import settings as settings_module
from inktime.app.repositories.settings import SettingsRepository
from inktime.app.repositories.devices import DeviceRepository
from inktime.app.services.diagnostics import DiagnosticsService
from inktime.app.services.observability import ObservabilityService


def _service(tmp_path):
    database = Database(tmp_path / "db.sqlite")
    migrate(database)
    settings = SettingsRepository(database)
    settings.ensure_defaults()
    return database, settings, ObservabilityService(database, settings, None)


def _legacy_device_watchdog(tmp_path):
    database, _, service = _service(tmp_path)
    now = datetime(2026, 10, 23, 12, tzinfo=timezone.utc)
    service._now = lambda: now
    device, _ = DeviceRepository(database, "test-pepper").create("Watchdog fixture")
    assigned = (now - timedelta(days=3)).isoformat()
    downloaded = (now - timedelta(hours=4)).isoformat()
    with database.session() as c:
        c.execute("INSERT INTO releases(id,display_type,width,height,pixel_format,manifest_json,status,created_at) "
                  "VALUES ('legacy-release','epd',480,800,'2bpp','{}','published',?)", (assigned,))
        c.execute("INSERT INTO device_render_releases(device_id,release_id,assigned_at) VALUES (?,'legacy-release',?)",
                  (device, assigned))
        c.execute("UPDATE devices SET last_release_id='legacy-release',last_download_at=?,config_version=2,acked_config_version=2 WHERE id=?",
                  (downloaded, device))
    return database, service, device, now


@pytest.mark.parametrize("mode", ["inktime_offline_schedule", "stock_compat"])
def test_queue_mode_retires_only_legacy_delivery_alerts_without_fabricating_ack(tmp_path, mode):
    database, service, device, now = _legacy_device_watchdog(tmp_path)
    for code in ("DEVICE-DOWNLOAD-OVERDUE", "DEVICE-VERIFY-OVERDUE", "DEVICE-ACK-OVERDUE"):
        service.alert("device", code, "old pointer", subject=f"{device}:legacy-release")
    service.alert("device", "DEVICE-DISPLAY-FAILED", "legacy failures", subject=device)
    with database.session() as c:
        c.execute("UPDATE devices SET delivery_mode=?,offline_prefetch_allowed=?,acked_config_version=1,download_failure_count=4 WHERE id=?",
                  (mode, int(mode == "inktime_offline_schedule"), device))
    service._check_devices(now)
    with database.session() as c:
        unresolved = {r[0] for r in c.execute("SELECT error_code FROM job_errors WHERE resolved_at IS NULL")}
        assert unresolved == {"DEVICE-CONFIG-ACK-OVERDUE"}
        notes = [r[0] for r in c.execute("SELECT resolution_note FROM job_errors WHERE resolved_at IS NOT NULL")]
        assert len(notes) == 4 and all("舊版 Release 警告已不適用" in note for note in notes)
        assert c.execute("SELECT count(*) FROM device_events").fetchone()[0] == 0
        assert c.execute("SELECT last_release_id FROM devices WHERE id=?", (device,)).fetchone()[0] == "legacy-release"


def test_legacy_delivery_still_requires_matching_verification_and_keeps_old_evidence(tmp_path):
    database, service, device, now = _legacy_device_watchdog(tmp_path)
    service._check_devices(now)
    with database.session() as c:
        assert c.execute("SELECT error_code FROM job_errors WHERE resolved_at IS NULL").fetchone()[0] == "DEVICE-VERIFY-OVERDUE"
        for index in range(26):
            details = {"release_id": "legacy-release" if index == 0 else "other-release",
                       "payload_sha256_verified": True, "display_updated": True}
            c.execute("INSERT INTO device_events(device_id,level,event,message,details_json,created_at) "
                      "VALUES (?,'info','status_report','fixture',?,?)",
                      (device, json.dumps(details), (now - timedelta(hours=3) + timedelta(minutes=index)).isoformat()))
        c.execute("INSERT INTO device_events(device_id,level,event,message,details_json,created_at) "
                  "VALUES (?,'info','status_report','legacy malformed','{bad}',?)", (device, now.isoformat()))
    service._check_devices(now)
    with database.session() as c:
        assert c.execute("SELECT count(*) FROM job_errors WHERE resolved_at IS NULL").fetchone()[0] == 0


def test_a_different_release_download_cannot_satisfy_the_legacy_assignment(tmp_path):
    database, service, device, now = _legacy_device_watchdog(tmp_path)
    with database.session() as c:
        c.execute("UPDATE devices SET last_release_id='other-release' WHERE id=?", (device,))
    service._check_devices(now)
    with database.session() as c:
        assert {r[0] for r in c.execute("SELECT error_code FROM job_errors WHERE resolved_at IS NULL")} == {"DEVICE-DOWNLOAD-OVERDUE"}


def test_alert_escalation_bypasses_throttle_and_does_not_silently_downgrade(tmp_path):
    database, _settings, service = _service(tmp_path)
    now = datetime.now(timezone.utc)
    service._now = lambda: now
    service.alert("provider", "AI-PROVIDER-UNAVAILABLE", "failure", severity="ERROR", subject="fixture")
    now += timedelta(seconds=1)
    service.alert("provider", "AI-PROVIDER-UNAVAILABLE", "escalated", severity="CRITICAL", subject="fixture")
    service.alert("provider", "AI-PROVIDER-UNAVAILABLE", "lower", severity="WARNING", subject="fixture")
    with database.session() as connection:
        error = connection.execute("SELECT severity,occurrences,message FROM job_errors WHERE resolved_at IS NULL").fetchone()
        assert tuple(error) == ("critical", 2, "escalated")
        assert [row[0] for row in connection.execute("SELECT severity FROM activity_events WHERE event='alert' ORDER BY id")] == ["ERROR", "CRITICAL"]


def test_cleanup_handles_legacy_mixed_case_and_preserves_unresolved_events(tmp_path):
    database, _settings, service = _service(tmp_path)
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=30)).isoformat()
    with database.transaction() as connection:
        for index, severity in enumerate(("info", "INFO", "iNfO", "debug", "wArNiNg", "error", "critical")):
            connection.execute("INSERT INTO activity_events(source,source_id,severity,component,event,message,error_code,created_at) "
                               "VALUES ('fixture',?,?,'fixture','fixture','fixture','KEEP',?)", (str(index), severity, old))
        connection.execute("INSERT INTO job_errors(component,error_code,fingerprint,severity,message,first_seen_at,last_seen_at) "
                           "VALUES ('fixture','KEEP','keep','error','unresolved',?,?)", (old, old))
        plan = connection.execute("EXPLAIN QUERY PLAN SELECT id FROM activity_events WHERE severity COLLATE NOCASE='INFO' ORDER BY id LIMIT 500").fetchall()
        assert any("idx_activity_events_severity_nocase_id" in str(row[3]) for row in plan)
    service.cleanup(now)
    with database.session() as connection:
        assert {row[0] for row in connection.execute("SELECT severity FROM activity_events WHERE source='fixture'")} == {"wArNiNg", "error", "critical"}


def test_diagnostics_caches_git_revision_per_service(tmp_path, monkeypatch):
    database = Database(tmp_path / "db.sqlite")
    migrate(database)
    settings = SettingsRepository(database)
    settings.ensure_defaults()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    thumbnail_dir = tmp_path / "thumbnails"
    thumbnail_dir.mkdir()
    service = DiagnosticsService(database, data_dir, thumbnail_dir, settings_repository=settings)
    calls = []

    monkeypatch.delenv("INKTIME_GIT_REVISION", raising=False)
    monkeypatch.setattr("inktime.app.services.diagnostics.shutil.which", lambda _name: "/usr/bin/git")

    real_run = subprocess.run

    def fake_run(*args, **kwargs):
        # macOS platform.platform() may also invoke `file`; mock only the Git
        # query this regression owns, preserving bytes/text behavior elsewhere.
        if args and args[0] == ["/usr/bin/git", "rev-parse", "--short", "HEAD"]:
            calls.append((args, kwargs))
            return SimpleNamespace(stdout="abc123\n")
        return real_run(*args, **kwargs)

    monkeypatch.setattr("inktime.app.services.diagnostics.subprocess.run", fake_run)

    first = service.snapshot()
    second = service.snapshot()

    assert first["git_revision"] == "abc123"
    assert second["git_revision"] == "abc123"
    git_revision_calls = [
        call
        for call in calls
        if call[0] and call[0][0] == ["/usr/bin/git", "rev-parse", "--short", "HEAD"]
    ]
    assert len(git_revision_calls) == 1


def test_diagnostics_quick_check_and_inventory_are_cached_between_snapshots(tmp_path, monkeypatch):
    database = Database(tmp_path / "db.sqlite")
    migrate(database)
    settings = SettingsRepository(database)
    settings.ensure_defaults()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    thumbnail_dir = tmp_path / "thumbnails"
    thumbnail_dir.mkdir()
    service = DiagnosticsService(database, data_dir, thumbnail_dir, settings_repository=settings)
    quick_checks = []
    monkeypatch.setattr(
        database,
        "integrity_check",
        lambda: quick_checks.append("quick") or "ok",
    )

    service.snapshot()
    service.snapshot()
    service.snapshot(force_integrity=True)
    service.bundle()

    assert quick_checks == ["quick", "quick", "quick"]


def test_settings_runtime_cache_does_not_capture_caller_fallbacks(tmp_path):
    database = Database(tmp_path / "db.sqlite")
    migrate(database)
    settings = SettingsRepository(database)
    settings.ensure_defaults()

    assert settings.get("missing.runtime.key", "first") == "first"
    assert settings.get("missing.runtime.key", "second") == "second"


def test_settings_runtime_cache_replaces_generation_after_partial_miss(tmp_path, monkeypatch):
    database = Database(tmp_path / "db.sqlite")
    migrate(database)
    cached_settings = SettingsRepository(database)
    cached_settings.ensure_defaults()
    writer_settings = SettingsRepository(database)
    writer_settings.ensure_defaults()
    clock = [0.0]
    monkeypatch.setattr(settings_module.time, "monotonic", lambda: clock[0])

    assert cached_settings.get("worker.poll_seconds") == 15
    writer_settings.update(
        "worker.poll_seconds",
        30,
        changed_by="cache-test",
        source_ip="127.0.0.1",
    )
    clock[0] = 1.0
    assert cached_settings.get("worker.poll_seconds") == 15
    clock[0] = 4.0
    assert cached_settings.get("worker.progress_items") == 50
    clock[0] = 8.0
    assert cached_settings.get("worker.progress_seconds") == 300
    clock[0] = 12.0

    assert cached_settings.get("worker.poll_seconds") == 30


def test_lightweight_observability_tick_leaves_platform_diagnostics_to_platform_tick(tmp_path, monkeypatch):
    _database, _settings, service = _service(tmp_path)
    platform_calls = []
    monkeypatch.setattr(service, "_check_platform", lambda now: platform_calls.append(now))

    service.tick(include_platform=False, include_cleanup=False)
    assert platform_calls == []

    service.platform_tick()
    assert len(platform_calls) == 1


def test_diagnostics_excludes_stopped_jobs_from_runnable_queue(tmp_path):
    database = Database(tmp_path / "db.sqlite")
    migrate(database)
    settings = SettingsRepository(database)
    settings.ensure_defaults()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    thumbnail_dir = tmp_path / "thumbnails"
    thumbnail_dir.mkdir()
    now = datetime.now(timezone.utc).isoformat()
    with database.session() as connection:
        connection.execute(
            "INSERT INTO jobs(id,kind,name,status,strategy,settings_json,created_at,heartbeat_at) VALUES ('stopped','analysis','舊工作','budget_exceeded','single','{}',?,?)",
            (now, now),
        )
        connection.execute(
            "INSERT INTO job_items(id,job_id,status,stage,available_at) VALUES ('stopped-item','stopped','pending','queued',?)",
            (now,),
        )
        connection.execute(
            "INSERT INTO jobs(id,kind,name,status,strategy,settings_json,created_at,heartbeat_at) VALUES ('active','analysis','執行中','running','single','{}',?,?)",
            (now, now),
        )
        connection.execute(
            "INSERT INTO job_items(id,job_id,status,stage,available_at) VALUES ('active-item','active','pending','queued',?)",
            (now,),
        )

    snapshot = DiagnosticsService(
        database, data_dir, thumbnail_dir, settings_repository=settings
    ).snapshot()

    assert snapshot["queue_length"] == 1
    assert snapshot["blocked_queue_length"] == 1


def test_debug_is_off_by_default_and_sensitive_values_are_redacted(tmp_path):
    database, settings, service = _service(tmp_path)
    assert settings.get("observability.debug_enabled") is False
    assert service.record("DEBUG", "test", "detail", "Bearer secret-token") is False
    hidden = redact(
        {"api_key": "abc", "payload": "data:image/jpeg;base64," + "a" * 300, "gps": "25.033000,121.565400"}
    )
    assert hidden["api_key"] == "[已遮蔽]" and "已遮蔽" in hidden["payload"] and "已遮蔽" in hidden["gps"]


def test_stale_job_alert_is_aggregated(tmp_path):
    database, _settings, service = _service(tmp_path)
    with database.session() as connection:
        connection.execute(
            "INSERT INTO jobs(id,kind,name,status,strategy,settings_json,created_at,heartbeat_at) VALUES ('job','analysis','測試','running','local','{}',?,?)",
            (
                datetime.now(timezone.utc).isoformat(),
                (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(),
            ),
        )
    service.tick()
    service.tick()
    with database.session() as connection:
        row = connection.execute(
            "SELECT occurrences FROM job_errors WHERE error_code='JOB-HEARTBEAT-STALE'"
        ).fetchone()
    assert row[0] == 1


def test_debug_expiry_disables_once(tmp_path):
    database, settings, service = _service(tmp_path)
    settings.update("observability.debug_enabled", True, changed_by="test", source_ip="test")
    with database.session() as connection:
        connection.execute(
            "UPDATE settings SET updated_at=? WHERE key='observability.debug_enabled'",
            ((datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),),
        )
    service.tick()
    service.tick()
    with database.session() as connection:
        events = connection.execute(
            "SELECT COUNT(*) FROM activity_events WHERE event='debug_auto_disabled'"
        ).fetchone()[0]
    assert settings.get("observability.debug_enabled") is False
    assert events == 1


def test_provider_and_release_incidents_recover_after_existing_data_recovers(tmp_path):
    database, _settings, service = _service(tmp_path)
    now = datetime.now(timezone.utc)
    with database.session() as connection:
        connection.executemany(
            "INSERT INTO api_usage(provider,model,request_type,started_at,completed_at,status,error_code) VALUES ('vision','model','analysis',?,?,?,?)",
            [(now.isoformat(), now.isoformat(), "failed", "timeout") for _ in range(3)],
        )
        connection.execute(
            "INSERT INTO releases(id,display_type,width,height,pixel_format,manifest_json,status,created_at) VALUES ('release','epd',480,800,'2bpp','{}','staged',?)",
            ((now - timedelta(minutes=30)).isoformat(),),
        )
    service.tick()
    with database.session() as connection:
        codes = {
            row[0]
            for row in connection.execute("SELECT error_code FROM job_errors WHERE resolved_at IS NULL")
        }
        completed = datetime.now(timezone.utc).isoformat()
        connection.execute(
            "INSERT INTO api_usage(provider,model,request_type,started_at,completed_at,status) "
            "VALUES ('vision','model','analysis',?,?,'completed')", (completed, completed),
        )
        connection.execute(
            "UPDATE releases SET status='published',published_at=? WHERE id='release'", (now.isoformat(),)
        )
    assert {"AI-PROVIDER-TIMEOUT", "RELEASE-STUCK"} <= codes
    service.tick()
    with database.session() as connection:
        unresolved = {
            row[0]
            for row in connection.execute("SELECT error_code FROM job_errors WHERE resolved_at IS NULL")
        }
    assert "AI-PROVIDER-TIMEOUT" not in unresolved
    assert "RELEASE-STUCK" not in unresolved


def test_retention_50000_rows_is_batched_and_preserves_unresolved_errors(tmp_path):
    database, settings, service = _service(tmp_path)
    settings.update("observability.activity_max_rows", 1000, changed_by="test", source_ip="test")
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=30)).isoformat()
    rows = []
    for index in range(50_000):
        severity = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")[index % 5]
        code = "KEEP" if severity in {"ERROR", "CRITICAL"} else "OLD"
        rows.append(("synthetic", str(index), severity, "test", "synthetic", "合成事件", code, "{}", old))
    with database.session() as connection:
        connection.executemany(
            "INSERT INTO activity_events(source,source_id,severity,component,event,message,error_code,details_json,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            rows,
        )
        connection.execute(
            "INSERT INTO job_errors(component,error_code,fingerprint,severity,message,first_seen_at,last_seen_at) VALUES ('test','KEEP','keep','critical','保留',?,?)",
            (old, old),
        )
    before = database.path.stat().st_size
    service.cleanup(now)
    with database.session() as connection:
        remaining = int(connection.execute("SELECT COUNT(*) FROM activity_events").fetchone()[0])
        kept = int(
            connection.execute("SELECT COUNT(*) FROM activity_events WHERE error_code='KEEP'").fetchone()[0]
        )
        first_counts = {
            row[0]: int(row[1])
            for row in connection.execute("SELECT severity,COUNT(*) FROM activity_events GROUP BY severity")
        }
        connection.execute(
            "UPDATE observability_state SET updated_at=? WHERE key='cleanup'",
            ((now - timedelta(hours=2)).isoformat(),),
        )
    service.cleanup(now)
    with database.session() as connection:
        after = int(connection.execute("SELECT COUNT(*) FROM activity_events").fetchone()[0])
        unresolved = int(
            connection.execute(
                "SELECT COUNT(*) FROM job_errors WHERE error_code='KEEP' AND resolved_at IS NULL"
            ).fetchone()[0]
        )
        second_counts = {
            row[0]: int(row[1])
            for row in connection.execute("SELECT severity,COUNT(*) FROM activity_events GROUP BY severity")
        }
        plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM activity_events WHERE severity='ERROR' ORDER BY id DESC LIMIT 200"
        ).fetchall()
    wal = database.path.with_name(database.path.name + "-wal")
    # Capacity is still reclaimable. Do not alert while a later pass can make progress.
    assert remaining == 48_000 and after == 46_000
    assert first_counts["DEBUG"] < first_counts["INFO"]
    assert second_counts["DEBUG"] < first_counts["DEBUG"]
    assert kept == 20_000 and unresolved == 1
    assert database.path.stat().st_size >= before and (
        not wal.exists() or wal.stat().st_size < 64 * 1024 * 1024
    )
    assert any("idx_activity_events" in str(tuple(row)) for row in plan)
