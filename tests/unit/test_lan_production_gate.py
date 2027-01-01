from __future__ import annotations

from contextlib import contextmanager
from io import BytesIO
import json

import pytest
import subprocess
import sys
from pathlib import Path

from inktime.app.db.migrations import MIGRATIONS
from inktime.app.services.device_releases import DeviceReleaseService
from scripts.ci.persistence_fixture import LAN_SOURCE_ID, seed_lan_release_source


ROOT_DIR = Path(__file__).resolve().parents[2]


def test_compose_wait_covers_scheduler_cycle_and_rejects_stale_heartbeats():
    from datetime import datetime, timedelta, timezone

    from inktime.app.workers.scheduler import OBSERVABILITY_HEARTBEAT_INTERVAL_SECONDS
    from scripts.ci.scheduler_heartbeat import SCHEDULER_WAIT_SECONDS, fresh_scheduler

    assert SCHEDULER_WAIT_SECONDS > OBSERVABILITY_HEARTBEAT_INTERVAL_SECONDS
    now = datetime.now(timezone.utc)
    started = now - timedelta(seconds=OBSERVABILITY_HEARTBEAT_INTERVAL_SECONDS)

    def detail(stamp):
        return {"service_heartbeats": {"scheduler": stamp.isoformat()}}

    assert fresh_scheduler(detail(now), started)
    assert not fresh_scheduler(detail(now), now)
    assert not fresh_scheduler(detail(now - timedelta(seconds=91)), started)
    assert not fresh_scheduler(detail(now + timedelta(minutes=1)), started)
    assert not fresh_scheduler({}, started)


def test_lan_production_gate_loads_without_application_site_packages():
    completed = subprocess.run(  # noqa: S603 - fixed interpreter and repository-owned script.
        [
            sys.executable,
            "-S",
            "-c",
            (
                "import runpy; "
                "gate = runpy.run_path('scripts/lan_production_gate.py'); "
                "print(gate['EXPECTED_MIGRATION_VERSION'])"
            ),
        ],
        cwd=ROOT_DIR,
        check=True,
        capture_output=True,
        text=True,
    )

    # Compare the dependency-free script with the application's migration registry.
    expected_version = max(migration.version for migration in MIGRATIONS)
    assert completed.stdout.strip() == str(expected_version)


def test_lan_source_uses_current_v6_authorization_and_still_rechecks_exclusion(app, tmp_path):
    database = app.extensions["inktime_database"]
    source = tmp_path / "source"
    with database.transaction() as connection:
        digest = seed_lan_release_source(connection, source, runtime_root=str(source))
    manifest = {"render_options": {
        "render_plans": [{"primary_photo_id": LAN_SOURCE_ID, "primary_sha256": digest}],
        "photo_orientations": [{"photo_id": LAN_SOURCE_ID, "orientation": {"rotation_degrees": 0}}],
    }}
    service = DeviceReleaseService(database, tmp_path / "releases")
    assert service._formal_content_is_current(manifest)
    with database.transaction() as connection:
        connection.execute("UPDATE photos SET never_display=1 WHERE id=?", (LAN_SOURCE_ID,))
    assert not service._formal_content_is_current(manifest)


class BackupJobBrowser:
    def __init__(self, jobs):
        self.jobs = iter(jobs)
        self.paths = []

    @contextmanager
    def request(self, path):
        self.paths.append(path)
        yield BytesIO(json.dumps(next(self.jobs)).encode())


def test_background_backup_waits_for_worker_result_and_returns_archive(monkeypatch):
    import scripts.lan_production_gate as gate
    monkeypatch.setattr(gate.time, "sleep", lambda _seconds: None)
    browser = BackupJobBrowser([{"status": "running"},
        {"status": "completed", "result": {"backup": "inktime-backup-manual.zip"}}])
    assert gate._completed_backup_name(browser, "backup-job") == "inktime-backup-manual.zip"
    assert browser.paths == ["/api/v1/jobs/backup-job"] * 2


@pytest.mark.parametrize("job", [
    {"status": "failed"}, {"status": "completed_with_errors"},
    {"status": "completed", "result": None},
    {"status": "completed", "result": {"backup": "../outside.zip"}},
])
def test_background_backup_never_accepts_failed_or_missing_archive(job):
    import scripts.lan_production_gate as gate
    with pytest.raises(RuntimeError, match="background backup"):
        gate._completed_backup_name(BackupJobBrowser([job]), "backup-job")


def test_lan_release_passes_production_reconciliation(tmp_path):
    from inktime.app.domain.rendering.release import AtomicReleasePublisher
    from scripts.lan_production_gate import RELEASE_ID, _release_fixture

    manifest, payload = _release_fixture("2026-12-31T12:00:00+00:00")
    directory = tmp_path / RELEASE_ID
    directory.mkdir()
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (directory / "photo_1.bin").write_bytes(payload)
    assert AtomicReleasePublisher(tmp_path).validate(RELEASE_ID) == manifest
