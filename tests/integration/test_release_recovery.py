from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image

from inktime.app.domain.rendering import release as release_module
from inktime.app.domain.analysis.scoring import SEMANTIC_SCORE_KIND
from tests.conftest import create_admin, csrf, login
from tests.unit.test_analysis_schema import valid_result
from tests.security.test_device_release_authorization import certified_release_metadata


def _stage(publisher, profile: str, metadata=None):
    return publisher.publish(
        [("photo", Image.new("RGB", (480, 800), "white"))],
        profile_key=profile,
        metadata=metadata,
        activate=False,
    )


def _rollback_pair(app):
    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    first = _stage(publisher, "safe_4c", certified_release_metadata(app))
    coordinator.publish([first], created_by="test", photo_ids=[])
    second = _stage(publisher, "safe_4c", certified_release_metadata(app))
    coordinator.publish([second], created_by="test", photo_ids=[])
    return publisher, coordinator, first, second


@pytest.mark.parametrize("corruption", ["manifest", "payload", "profile", "device_test"])
def test_rollback_rejects_invalid_target_before_changing_pointers_or_database(app, corruption):
    publisher, coordinator, first, second = _rollback_pair(app)
    before = publisher.pointer_snapshot(["safe_4c"])
    path = publisher.root / first["release_id"] / "manifest.json"
    if corruption == "manifest":
        path.write_text("{broken", encoding="utf-8")
    elif corruption == "payload":
        (path.parent / first["files"][0]["name"]).write_bytes(b"corrupt")
    else:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["render_profile" if corruption == "profile" else "release_kind"] = (
            "safe_6c" if corruption == "profile" else "device_test"
        )
        path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError):
        coordinator.rollback(first["release_id"])
    assert publisher.pointer_snapshot(["safe_4c"]) == before
    assert not (publisher.root / ".rollback-intent.json").exists()
    with coordinator.database.session() as connection:
        assert connection.execute("SELECT status FROM releases WHERE id=?", (second["release_id"],)).fetchone()[0] == "published"


def test_rollback_rejects_replaced_source_before_activation(app):
    publisher, coordinator, first, _ = _rollback_pair(app)
    before = publisher.pointer_snapshot(["safe_4c"])
    with coordinator.database.transaction() as connection:
        connection.execute("UPDATE photos SET sha256=?", ("a" * 64,))
    with pytest.raises(ValueError, match="RENDER-012"):
        coordinator.rollback(first["release_id"])
    assert publisher.pointer_snapshot(["safe_4c"]) == before
    assert not (publisher.root / ".rollback-intent.json").exists()


@pytest.mark.parametrize("failure", ["database", "pointer"])
def test_rollback_failure_restores_original_pointers_and_statuses(app, monkeypatch, failure):
    publisher, coordinator, first, second = _rollback_pair(app)
    before = publisher.pointer_snapshot(["safe_4c"])
    if failure == "database":
        with coordinator.database.transaction() as connection:
            connection.execute("CREATE TRIGGER reject_rollback BEFORE UPDATE OF published_at ON releases "
                               "BEGIN SELECT RAISE(ABORT,'injected rollback failure'); END")
    else:
        original = publisher._write_pointer
        calls = 0

        def fail_once(name, release_id):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("injected pointer failure")
            original(name, release_id)

        monkeypatch.setattr(publisher, "_write_pointer", fail_once)
    with pytest.raises((sqlite3.IntegrityError, OSError)):
        coordinator.rollback(first["release_id"])
    assert publisher.pointer_snapshot(["safe_4c"]) == before
    with coordinator.database.session() as connection:
        assert connection.execute("SELECT status FROM releases WHERE id=?", (second["release_id"],)).fetchone()[0] == "published"
    assert not (publisher.root / ".rollback-intent.json").exists()


@pytest.mark.parametrize("committed", [False, True])
def test_restart_reconciles_durable_rollback_intent_with_database_commit_marker(app, committed):
    from inktime.app.services.release_coordinator import ReleaseCoordinator

    publisher, coordinator, first, second = _rollback_pair(app)
    marker = "2099-01-01T00:00:00+00:00"
    coordinator._write_rollback_intent({"version": 1, "release_id": first["release_id"],
                                       "profile": "safe_4c", "published_at": marker,
                                       "pointers": publisher.pointer_snapshot(["safe_4c"])})
    publisher.activate_manifests([first])
    if committed:
        with coordinator.database.transaction() as connection:
            connection.execute("UPDATE releases SET status='superseded' WHERE id=?", (second["release_id"],))
            connection.execute("UPDATE releases SET status='published',published_at=? WHERE id=?",
                               (marker, first["release_id"]))
    restarted = ReleaseCoordinator(coordinator.database, publisher)
    assert restarted.reconcile()["rollback_recovered"] == 1
    expected = first["release_id"] if committed else second["release_id"]
    assert publisher.pointer_snapshot(["safe_4c"]) == {"latest": expected, "latest.safe_4c": expected}
    assert not (publisher.root / ".rollback-intent.json").exists()
    assert "rollback_recovered" not in restarted.reconcile()


def _gc_candidate(app, *, activate_pointers: bool = False, status: str = "superseded"):
    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    manifest = _stage(publisher, "safe_4c")
    coordinator.publish(
        [manifest],
        created_by="test",
        photo_ids=[],
        activate_pointers=activate_pointers,
    )
    old = "2020-01-01T00:00:00+00:00"
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE releases SET status=?,created_at=? WHERE id=?",
            (status, old, manifest["release_id"]),
        )
    return manifest["release_id"]


def _add_history_photo(app, tmp_path, release_id: str) -> str:
    root = tmp_path / f"history-{release_id}"
    root.mkdir()
    photo_id = f"history-{release_id[:12]}"
    Image.new("RGB", (32, 32), "white").save(root / "history.jpg")
    photos = app.extensions["inktime_photo_repository"]
    library_id = photos.ensure_library("GC 歷史測試", root)
    now = "2026-08-01T00:00:00+00:00"
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            """
            INSERT INTO photos(
                id,library_id,relative_path,status,captured_at,captured_date,
                captured_month_day,capture_date_status,eligible,lifecycle_status,
                local_candidate_score,local_features_status,created_at,updated_at
            ) VALUES (?,?,'history.jpg','analyzed','2020-08-01T10:00:00','2020-08-01',
                      '08-01','valid',1,'active',80,'complete',?,?)
            """,
            (photo_id, library_id, now, now),
        )
        connection.execute(
            """
            INSERT INTO display_history(
                photo_id,history_date,selection_method,release_id,displayed_at,metadata_json
            ) VALUES (?,'2020-08-01','gc-regression',?,?,'{}')
            """,
            (photo_id, release_id, now),
        )
    photos.save_analysis(
        photo_id,
        None,
        "test-ai",
        "local",
        "gc-regression",
        valid_result(
            caption="這是一段 GC 歷史測試說明文字。",
            types=["日常"],
            memory_score=80,
            visual_score=80,
            side_caption="GC 歷史測試短句。",
        ),
        "{}",
        score_kind=SEMANTIC_SCORE_KIND,
        ranking_score=80,
        final_ranking_score=80,
    )
    return photo_id


def test_second_profile_activation_failure_restores_all_old_pointers(app, monkeypatch):
    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    first = _stage(publisher, "safe_4c")
    second = _stage(publisher, "gdep073e01_6c")

    def fail_after_first(manifests):
        pointer = publisher.root / "latest.safe_4c"
        pointer.write_text(str(manifests[0]["release_id"]), encoding="utf-8")
        raise OSError("fault injection: second profile")

    monkeypatch.setattr(publisher, "activate_manifests", fail_after_first)
    with pytest.raises(OSError, match="second profile"):
        coordinator.publish([first, second], created_by="test", photo_ids=[], history=None)
    assert not (publisher.root / "latest.safe_4c").exists()
    with app.extensions["inktime_database"].session() as connection:
        statuses = {
            str(row["status"])
            for row in connection.execute(
                "SELECT status FROM releases WHERE id IN (?,?)",
                (first["release_id"], second["release_id"]),
            )
        }
    assert statuses == {"staged_failed"}


def test_display_history_failure_restores_pointer_and_recovery_marks_staged(app):
    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    old = publisher.publish([("old", Image.new("RGB", (480, 800), "black"))], profile_key="safe_4c")
    staged = _stage(publisher, "safe_4c")
    with pytest.raises(sqlite3.IntegrityError):
        coordinator.publish(
            [staged],
            created_by="test",
            photo_ids=["missing-photo"],
            history={"history_date": "2026-07-22", "selection_method": "fault"},
        )
    assert (publisher.root / "latest.safe_4c").read_text() == old["release_id"]

    another = _stage(publisher, "gdep073e01_6c")
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            """
            INSERT INTO releases(id,display_type,width,height,pixel_format,manifest_json,status,
                                 created_at,created_by,render_profile,verified_at)
            VALUES (?,?,?,?,?,?,'staged',?,?,?,datetime('now'))
            """,
            (
                another["release_id"],
                another["display_type"],
                another["width"],
                another["height"],
                another["pixel_format"],
                json.dumps(another),
                another["created_at"],
                "test",
                another["render_profile"],
            ),
        )
    assert coordinator.reconcile()["staged"] >= 1


def test_reconciliation_restores_missing_profile_pointer_to_latest_complete_release(app):
    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    first = _stage(publisher, "safe_4c")
    coordinator.publish([first], created_by="test", photo_ids=[])
    second = _stage(publisher, "safe_4c")
    coordinator.publish([second], created_by="test", photo_ids=[])
    pointer = publisher.root / "latest.safe_4c"
    pointer.write_text("missing-release", encoding="utf-8")

    result = coordinator.reconcile()

    assert result["pointer_recovered"] == 1
    assert pointer.read_text(encoding="utf-8") == second["release_id"]


def test_gc_filesystem_quarantine_runs_without_sqlite_writer_lock(app, monkeypatch):
    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    database = app.extensions["inktime_database"]
    release_id = _gc_candidate(app)
    observed = []

    def writer_lock_available():
        descriptor = os.open(database.writer_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            return True
        finally:
            os.close(descriptor)

    original_fsync = release_module.fsync_directory

    def checked_slow_fsync(path):
        observed.append(writer_lock_available())
        time.sleep(0.02)
        return original_fsync(path)

    monkeypatch.setattr(release_module, "fsync_directory", checked_slow_fsync)
    result = coordinator.gc_unreferenced_releases(retention_days=1, max_items=1)

    assert result["deleted"] == 1
    assert observed == [True, True]
    assert not (publisher.root / release_id).exists()
    with database.session() as connection:
        state = connection.execute(
            "SELECT reconciliation_status FROM releases WHERE id=?", (release_id,)
        ).fetchone()
    assert state["reconciliation_status"] == "payload_pruned"


def test_gc_database_rollback_restores_quarantined_payload(app):
    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    database = app.extensions["inktime_database"]
    release_id = _gc_candidate(app)
    with database.session() as connection:
        connection.execute(
            "CREATE TRIGGER gc_test_reject_update BEFORE UPDATE OF reconciliation_status ON releases "
            "WHEN NEW.reconciliation_status='payload_pruned' "
            "BEGIN SELECT RAISE(ABORT, 'gc rollback'); END"
        )
    try:
        result = coordinator.gc_unreferenced_releases(retention_days=1, max_items=1)
    finally:
        with database.session() as connection:
            connection.execute("DROP TRIGGER gc_test_reject_update")

    assert result == {"deleted": 0, "skipped": 1}
    assert (publisher.root / release_id).is_dir()
    with database.session() as connection:
        row = connection.execute(
            "SELECT reconciliation_status FROM releases WHERE id=?", (release_id,)
        ).fetchone()
    assert row["reconciliation_status"] == "skipped"
    assert publisher.list_gc_quarantines() == []


def test_gc_purge_failure_leaves_orphan_for_next_maintenance(app, monkeypatch):
    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    database = app.extensions["inktime_database"]
    release_id = _gc_candidate(app)
    with monkeypatch.context() as context:
        context.setattr(publisher, "_purge_verified_quarantine", lambda _path: False)
        result = coordinator.gc_unreferenced_releases(retention_days=1, max_items=1)

    assert result == {"deleted": 1, "skipped": 1}
    assert (publisher.root / release_id).exists() is False
    with database.session() as connection:
        row = connection.execute(
            "SELECT reconciliation_status FROM releases WHERE id=?", (release_id,)
        ).fetchone()
    assert row["reconciliation_status"] == "payload_pruned"
    quarantines = publisher.list_gc_quarantines()
    assert len(quarantines) == 1
    assert quarantines[0][0] == release_id

    second = coordinator.gc_unreferenced_releases(retention_days=1, max_items=1)

    assert second["deleted"] == 0
    assert publisher.list_gc_quarantines() == []


def test_display_history_keeps_metadata_while_old_payload_is_pruned_and_gc_is_idempotent(
    app, tmp_path
):
    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    database = app.extensions["inktime_database"]
    release_id = _gc_candidate(app)
    photo_id = _add_history_photo(app, tmp_path, release_id)

    first = coordinator.gc_unreferenced_releases(retention_days=1, max_items=1)
    second = coordinator.gc_unreferenced_releases(retention_days=1, max_items=1)

    assert first["deleted"] == 1
    assert second["deleted"] == 0
    assert not (publisher.root / release_id).exists()
    with database.session() as connection:
        release = connection.execute(
            "SELECT id,manifest_json,reconciliation_status FROM releases WHERE id=?", (release_id,)
        ).fetchone()
        history = connection.execute(
            "SELECT photo_id,release_id,selection_method FROM display_history WHERE release_id=?",
            (release_id,),
        ).fetchone()
    assert release["id"] == release_id
    assert json.loads(release["manifest_json"])["release_id"] == release_id
    assert release["reconciliation_status"] == "payload_pruned"
    assert tuple(history) == (photo_id, release_id, "gc-regression")
    reconciliation = coordinator.reconcile()
    assert reconciliation["payload_missing"] == 0
    assert not (publisher.root / release_id).exists()


@pytest.mark.parametrize(
    "reference_kind",
    [
        "current_pointer",
        "last_known_good",
        "fallback",
        "queue",
        "rollout",
        "rollout_frozen_fallback",
        "device_assignment",
        "custom_assignment",
        "staged_publication",
    ],
)
def test_gc_preserves_every_active_release_reference(app, reference_kind):
    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    database = app.extensions["inktime_database"]
    release_id = _gc_candidate(
        app,
        activate_pointers=reference_kind == "current_pointer",
        status="published",
    )
    devices = app.extensions["inktime_device_repository"]
    device_id, _token = devices.create(f"gc-{reference_kind}")

    if reference_kind in {"last_known_good", "fallback"}:
        app.extensions["inktime_resilience_repository"].ensure_queue(device_id)
        column = (
            "last_known_good_release_id"
            if reference_kind == "last_known_good"
            else "emergency_fallback_release_id"
        )
        with database.session() as connection:
            connection.execute(
                f"UPDATE device_content_queues SET {column}=? WHERE device_id=?",  # noqa: S608 - fixed test-only column set
                (release_id, device_id),
            )
    elif reference_kind == "queue":
        repository = app.extensions["inktime_resilience_repository"]
        repository.ensure_queue(device_id)
        repository.enqueue_release(device_id=device_id, release_id=release_id)
    elif reference_kind == "rollout":
        app.extensions["inktime_resilience_repository"].create_rollout(
            release_id=release_id,
            name="GC protection",
            user_id="test",
        )
    elif reference_kind == "rollout_frozen_fallback":
        candidate_id = _gc_candidate(app, status="published")
        campaign = app.extensions["inktime_resilience_repository"].create_rollout(
            release_id=candidate_id, name="frozen fallback", user_id="test",
        )
        with database.transaction() as connection:
            connection.execute("INSERT INTO rollout_targets(rollout_id,device_id,rollback_release_id,updated_at) VALUES (?,?,?,?)",
                               (campaign["campaign"]["id"], device_id, release_id, datetime.now(timezone.utc).isoformat()))
    elif reference_kind == "device_assignment":
        with database.session() as connection:
            connection.execute(
                "INSERT INTO device_render_releases(device_id,release_id,assigned_at) VALUES (?,?,?)",
                (device_id, release_id, datetime.now(timezone.utc).isoformat()),
            )
    elif reference_kind == "custom_assignment":
        app.extensions["inktime_device_release_service"].test_store.assign(
            device_id,
            release_id,
            profile_key="safe_4c",
            delivery="next_wake",
            one_time=True,
            restore_formal=True,
        )
    elif reference_kind == "staged_publication":
        with database.session() as connection:
            connection.execute("UPDATE releases SET status='staged' WHERE id=?", (release_id,))

    result = coordinator.gc_unreferenced_releases(retention_days=1, max_items=1)

    assert result["deleted"] == 0
    assert (publisher.root / release_id).is_dir()
    with database.session() as connection:
        state = connection.execute(
            "SELECT reconciliation_status FROM releases WHERE id=?", (release_id,)
        ).fetchone()
    assert state["reconciliation_status"] == ("ok" if reference_kind == "current_pointer" else "skipped")


def test_gc_preserves_committed_offline_schedule_payload(custom_device_schedule, app):
    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    release_id = _gc_candidate(app, status="published")
    tomorrow = (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()
    device_id, _token = app.extensions["inktime_device_repository"].create(
        "gc-offline",
        delivery_mode="inktime_offline_schedule",
        offline_prefetch_allowed=True,
        schedule_times=["08:00"],
    )
    app.extensions["inktime_offline_schedule_repository"].prepare_day(
        device_id=device_id,
        target_date=tomorrow,
        release_ids=[release_id],
    )

    result = coordinator.gc_unreferenced_releases(retention_days=1, max_items=1)

    assert result["deleted"] == 0
    assert (publisher.root / release_id).is_dir()


def test_pruned_payload_download_fails_closed_and_history_query_still_works(
    client, app, tmp_path
):
    release_id = _gc_candidate(app, status="published")
    _add_history_photo(app, tmp_path, release_id)
    coordinator = app.extensions["inktime_release_coordinator"]
    assert coordinator.gc_unreferenced_releases(retention_days=1, max_items=1)["deleted"] == 1

    device_id, token = app.extensions["inktime_device_repository"].create("gc-pruned-download")
    download = client.get(
        f"/api/device/v1/releases/{release_id}/files/photo_1.bin",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert download.status_code == 410
    assert download.json["error_code"] == "DEVICE-010"
    assert "Payload 已依保留政策移除" in download.json["message"]

    queue = app.extensions["inktime_resilience_repository"]
    queue.ensure_queue(device_id)
    with pytest.raises(ValueError, match="Release 不存在或不是已發布狀態"):
        queue.enqueue_release(device_id=device_id, release_id=release_id)
    with pytest.raises(ValueError, match="Release 不存在或不是已發布狀態"):
        queue.create_rollout(release_id=release_id, name="pruned", user_id="test")
    assert coordinator.reconcile()["payload_missing"] == 0

    create_admin(app)
    login(client)
    history = client.post(
        "/api/v1/rendering/history/select",
        json={},
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert history.status_code == 200
    assert history.json["status"] == "ok"


def test_failed_publication_cannot_compensate_over_another_publication(app, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event
    from inktime.app.services import release_coordinator as coordinator_module
    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    first, second = _stage(publisher, "safe_4c"), _stage(publisher, "safe_4c")
    activated, second_waiting, release_first = Event(), Event(), Event()
    original_activate = publisher.activate_manifests
    original_guard = coordinator_module.release_metadata_guard
    @contextmanager
    def observed_guard(root):
        if activated.is_set():
            second_waiting.set()
        with original_guard(root):
            yield
    def activation(manifests):
        original_activate(manifests)
        if manifests[0]["release_id"] == first["release_id"]:
            activated.set()
            assert release_first.wait(5)
            raise OSError("fixture activation commit failure")
    monkeypatch.setattr(coordinator_module, "release_metadata_guard", observed_guard)
    monkeypatch.setattr(publisher, "activate_manifests", activation)
    with ThreadPoolExecutor(max_workers=2) as executor:
        one = executor.submit(coordinator.publish, [first], created_by="test", photo_ids=[])
        assert activated.wait(5)
        two = executor.submit(coordinator.publish, [second], created_by="test", photo_ids=[])
        try:
            assert second_waiting.wait(5)
            assert not two.done()
        finally:
            release_first.set()
        with pytest.raises(OSError, match="commit failure"):
            one.result(timeout=5)
        two.result(timeout=5)
    assert (publisher.root / "latest.safe_4c").read_text().strip() == second["release_id"]
    with app.extensions["inktime_database"].session() as connection:
        statuses = dict(connection.execute("SELECT id,status FROM releases WHERE id IN (?,?)", (first["release_id"], second["release_id"])).fetchall())
    assert statuses[first["release_id"]] == "staged_failed"
    assert statuses[second["release_id"]] == "published"


def test_reconciliation_cannot_revert_publication_between_pointer_and_database_commit(app, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event
    from inktime.app.services import release_coordinator as coordinator_module

    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    previous = _stage(publisher, "safe_4c")
    coordinator.publish([previous], created_by="test", photo_ids=[])
    incoming = _stage(publisher, "safe_4c")
    activated, repair_waiting, release_publication = Event(), Event(), Event()
    original_activate = publisher.activate_manifests
    original_guard = coordinator_module.release_metadata_guard

    @contextmanager
    def observed_guard(root):
        if activated.is_set():
            repair_waiting.set()
        with original_guard(root):
            yield

    def activation(manifests):
        original_activate(manifests)
        activated.set()
        assert release_publication.wait(5)

    monkeypatch.setattr(coordinator_module, "release_metadata_guard", observed_guard)
    monkeypatch.setattr(publisher, "activate_manifests", activation)
    with ThreadPoolExecutor(max_workers=2) as executor:
        publication = executor.submit(coordinator.publish, [incoming], created_by="test", photo_ids=[])
        assert activated.wait(5)
        repair = executor.submit(coordinator.reconcile)
        try:
            assert repair_waiting.wait(5)
            assert not repair.done()
        finally:
            release_publication.set()
        publication.result(timeout=5)
        repair.result(timeout=5)
    assert (publisher.root / "latest.safe_4c").read_text().strip() == incoming["release_id"]
    assert (publisher.root / "latest").read_text().strip() == incoming["release_id"]


def test_reconciliation_discards_snapshot_if_publication_completes_during_payload_hashing(app, monkeypatch):
    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    previous = _stage(publisher, "safe_4c")
    coordinator.publish([previous], created_by="test", photo_ids=[])
    incoming = _stage(publisher, "safe_4c")
    original_validate = publisher.validate
    published = False

    def validate(release_id):
        nonlocal published
        manifest = original_validate(release_id)
        if release_id == previous["release_id"] and not published:
            published = True
            coordinator.publish([incoming], created_by="test", photo_ids=[])
        return manifest

    monkeypatch.setattr(publisher, "validate", validate)
    result = coordinator.reconcile()
    assert published
    assert result["deferred"] == 1
    assert result["pointer_recovered"] == 0
    assert (publisher.root / "latest.safe_4c").read_text().strip() == incoming["release_id"]
    assert (publisher.root / "latest").read_text().strip() == incoming["release_id"]


def test_reconcile_does_not_promote_unactivated_publication(app):
    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    first = _stage(publisher, "safe_4c")
    coordinator.publish([first], created_by="test", photo_ids=[], activate_pointers=False)
    with pytest.raises(ValueError, match="RENDER-012"):
        coordinator.rollback(first["release_id"])
    assert not next(item for item in coordinator.release_history()
                    if item["release_id"] == first["release_id"])["can_rollback"]
    coordinator.reconcile()
    assert not (publisher.root / "latest").exists()
    assert not (publisher.root / "latest.safe_4c").exists()


def test_gc_preserves_quarantine_without_commit_evidence(app):
    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    release_id = _stage(publisher, "safe_4c")["release_id"]
    quarantine = publisher.quarantine_release(release_id)
    assert quarantine is not None
    result = coordinator.gc_unreferenced_releases(retention_days=1, max_items=1)
    assert result["deleted"] == 0
    assert (quarantine / "manifest.json").is_file()


def test_only_exact_restored_manifest_clears_missing_payload(app):
    publisher = app.extensions["inktime_release_publisher"]
    coordinator = app.extensions["inktime_release_coordinator"]
    manifest = _stage(publisher, "safe_4c")
    coordinator.publish([manifest], created_by="test", photo_ids=[])
    release_id = manifest["release_id"]
    path = publisher.root / release_id / "manifest.json"
    original = path.read_bytes()
    path.unlink()
    assert coordinator.reconcile()["payload_missing"] == 1
    replacement = json.loads(original)
    replacement["created_at"] = "2001-01-01T00:00:00+00:00"
    path.write_text(json.dumps(replacement), encoding="utf-8")
    assert coordinator.reconcile()["payload_missing"] == 1
    path.write_bytes(original)
    assert coordinator.reconcile()["payload_missing"] == 0
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute(
            "SELECT reconciliation_status FROM releases WHERE id=?", (release_id,)
        ).fetchone()[0] == "ok"


def test_interrupted_publication_restores_all_pointer_slots_and_retains_staged_files(app, monkeypatch):
    from inktime.app.services.release_coordinator import ReleaseCoordinator

    publisher, coordinator, _, _ = _rollback_pair(app)
    before = publisher.pointer_snapshot(["safe_4c", "gdep073e01_6c"])
    incoming = [_stage(publisher, key) for key in ("safe_4c", "gdep073e01_6c")]
    write_pointer = publisher._write_pointer

    def interrupted(name, release_id):
        write_pointer(name, release_id)
        if name == "latest.safe_4c":
            raise SystemExit("simulated abrupt stop")

    with monkeypatch.context() as patch:
        patch.setattr(publisher, "_write_pointer", interrupted)
        with pytest.raises(SystemExit, match="abrupt stop"):
            coordinator.publish(incoming, created_by="test", photo_ids=[])
    assert (publisher.root / ".rollback-intent.json").is_file()
    restarted = ReleaseCoordinator(coordinator.database, publisher)
    assert restarted.reconcile()["rollback_recovered"] == 1
    assert publisher.pointer_snapshot(["safe_4c", "gdep073e01_6c"]) == before
    with coordinator.database.session() as connection:
        for manifest in incoming:
            release_id = manifest["release_id"]
            status = connection.execute(
                "SELECT status,reconciliation_status FROM releases WHERE id=?", (release_id,)
            ).fetchone()
            assert tuple(status) == ("staged_failed", "aborted")
            assert publisher.validate(release_id)["release_id"] == release_id


def test_reconcile_keeps_active_pointer_if_mount_is_temporarily_unavailable(app, monkeypatch):
    publisher, coordinator, _, _ = _rollback_pair(app)
    before = publisher.pointer_snapshot(["safe_4c"])

    def not_readable(_release_id):
        raise PermissionError("simulated NAS mount error")

    monkeypatch.setattr(publisher, "validate", not_readable)
    assert coordinator.reconcile()["deferred"] == 1
    assert publisher.pointer_snapshot(["safe_4c"]) == before
