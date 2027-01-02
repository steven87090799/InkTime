from __future__ import annotations

import json
from hashlib import sha256
import os
from types import SimpleNamespace

import pytest

from PIL import Image

from inktime.app.domain.analysis.plan import fingerprint
from inktime.app.domain.photos import PhotoPreprocessor
from inktime.app.providers.base import ProviderResponse, Usage, VisionProvider
from inktime.app.repositories.analysis_batches import AnalysisBatchRepository
from inktime.app.repositories.photos import PhotoRepository
from inktime.app.repositories.settings import SETTING_DEFINITIONS
from inktime.app.workers.runner import WorkerRunner
from inktime.app.workers.scanner import PhotoScanner
from tests.unit.test_batch_analysis_lifecycle import FakeBatchProvider, _prepare_photos, _wire_fake
from tests.unit.test_analysis_schema import valid_result


class FrozenPlanProvider(VisionProvider):
    name = "Frozen Plan Provider"
    provider_id = "frozen-provider"

    def __init__(self):
        self.calls: list[dict] = []

    def analyze(self, **kwargs):
        self.calls.append(kwargs)
        return ProviderResponse(json.dumps(valid_result(), ensure_ascii=False), Usage(100, 20, 0))

    def repair_json(self, **_kwargs):
        raise AssertionError("valid result must not require repair")

    def submit_batch(self, requests, completion_window="24h"):
        return "batch"

    def poll_batch(self, batch_id):
        return {"status": "completed"}

    def cancel_batch(self, batch_id):
        return {"status": "cancelled"}

    def estimate_cost(self, model, usage):
        return 0.0

    def validate_config(self):
        return True, "ok"


def test_worker_idle_backoff_is_bounded_and_resets_after_work(monkeypatch):
    assert WorkerRunner.IDLE_BACKOFF_SECONDS == (15.0, 30.0, 60.0)
    assert max(WorkerRunner.IDLE_BACKOFF_SECONDS) <= 60.0

    class FakeStop:
        def __init__(self):
            self.run_count = 0
            self.waits = []

        def is_set(self):
            return self.run_count >= 6

        def wait(self, timeout):
            self.waits.append(timeout)

    class FakeSettings:
        def get(self, _key, default):
            if _key == "worker.poll_seconds":
                return 15
            return default

    class FakeApp:
        extensions = {"inktime_settings_repository": FakeSettings()}

    monkeypatch.setattr("inktime.app.workers.runner.configure_logging", lambda **_kwargs: None)
    runner = WorkerRunner(FakeApp())
    stop = FakeStop()
    runner.stop = stop
    results = iter((0, 0, 0, 0, 1, 0))

    def run_once():
        stop.run_count += 1
        return next(results)

    monkeypatch.setattr(runner, "run_once", run_once)
    runner.run_forever()

    assert stop.waits == [15.0, 30.0, 60.0, 60.0, 15.0]


def test_worker_legacy_poll_value_never_exceeds_idle_cap(monkeypatch):
    heartbeats = []

    class FakeStop:
        def __init__(self):
            self.run_count = 0
            self.waits = []

        def is_set(self):
            return self.run_count >= 2

        def wait(self, timeout):
            self.waits.append(timeout)

    class FakeApp:
        extensions = {
            "inktime_settings_repository": object(),
            "inktime_observability_service": SimpleNamespace(heartbeat=heartbeats.append),
        }

    monkeypatch.setattr("inktime.app.workers.runner.configure_logging", lambda **_kwargs: None)
    runner = WorkerRunner(FakeApp())
    stop = FakeStop()
    runner.stop = stop

    def run_once():
        stop.run_count += 1
        return 0

    monkeypatch.setattr(runner, "run_once", run_once)
    runner.run_forever(poll_seconds=300)

    assert stop.waits == [60.0, 60.0]
    assert heartbeats == ["worker", "worker"]


def test_worker_poll_setting_matches_the_runtime_backoff_ceiling():
    definition = SETTING_DEFINITIONS["worker.poll_seconds"]
    assert definition["max"] == 60
    assert "15→30→60" in definition["description"]


def test_worker_runner_finishes_stale_terminal_batch_import_as_a_noop(app, tmp_path, monkeypatch):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    batches = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "batch_ids"
    ][0]
    batches.update_batch(
        batch_id,
        status="failed",
        remote_status="failed",
        completed_at="2026-08-02T00:00:00+00:00",
        cleanup_status="not_required",
        input_file_id=None,
        output_file_id=None,
        error_file_id=None,
        remote_batch_id=None,
    )
    parent_batch = dict(batches.get(batch_id))
    parent_job_id = str(parent_batch["job_id"])
    import_job_id = service._enqueue_import(batch_id)
    with app.extensions["inktime_database"].transaction() as connection:
        connection.execute(
            "UPDATE jobs SET analysis_spec_json='{',status='retrying',completed_at=NULL WHERE id=?",
            (parent_job_id,),
        )
        connection.execute("UPDATE jobs SET status='retrying',completed_at=NULL WHERE id=?", (import_job_id,))
        parent_job_before = dict(
            connection.execute("SELECT * FROM jobs WHERE id=?", (parent_job_id,)).fetchone()
        )
        parent_items_before = [
            dict(row)
            for row in connection.execute("SELECT * FROM job_items WHERE job_id=?", (parent_job_id,))
        ]
    provider_calls = 0

    def build_provider(*_args, **_kwargs):
        nonlocal provider_calls
        provider_calls += 1
        return fake

    monkeypatch.setattr(service, "_provider", build_provider)
    monkeypatch.setattr(
        service,
        "_read_results",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("worker replay must not import results")
        ),
    )

    runner = WorkerRunner(app)
    assert runner.run_once() == 1
    import_job = app.extensions["inktime_job_repository"].get(import_job_id)
    assert import_job["status"] == "completed"
    assert import_job["completed_items"] == 1
    assert app.extensions["inktime_job_repository"].list_items(import_job_id)[0]["status"] == "completed"
    assert runner.run_once() == 0
    assert provider_calls == 0
    assert fake.downloads == 0
    assert dict(batches.get(batch_id)) == parent_batch
    with app.extensions["inktime_database"].session() as connection:
        assert (
            dict(connection.execute("SELECT * FROM jobs WHERE id=?", (parent_job_id,)).fetchone())
            == parent_job_before
        )
        assert [
            dict(row)
            for row in connection.execute("SELECT * FROM job_items WHERE job_id=?", (parent_job_id,))
        ] == parent_items_before


def test_production_runner_completes_local_job_without_provider(app, tmp_path, monkeypatch):
    root = tmp_path / "photos"
    root.mkdir()
    Image.new("RGB", (200, 150), "blue").save(root / "a.jpg")
    photos = PhotoRepository(app.extensions["inktime_database"])
    PhotoScanner(photos, PhotoPreprocessor(), app.extensions["inktime_thumbnail_cache"]).scan("照片", root)
    with app.extensions["inktime_database"].session() as connection:
        photo_id = connection.execute("SELECT id FROM photos").fetchone()[0]
    service = app.extensions["inktime_job_service"]
    monkeypatch.setattr(
        app.extensions["inktime_provider_service"],
        "build_router",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("local job must not load Provider secrets")
        ),
    )
    job_id = service.create_analysis_job(
        name="本地工作",
        strategy="local",
        settings={},
        created_by="tester",
        budget_limit=0,
        photo_ids=[photo_id],
    )
    service.start(job_id)
    assert WorkerRunner(app).run_once() == 1
    job = app.extensions["inktime_job_repository"].get(job_id)
    assert job["status"] == "completed"
    assert job["completed_items"] == 1


def test_runner_permanently_rejects_a_frozen_disabled_analysis_plan(app, tmp_path, monkeypatch):
    root = tmp_path / "disabled"
    root.mkdir()
    Image.new("RGB", (200, 150), "blue").save(root / "a.jpg")
    photos = PhotoRepository(app.extensions["inktime_database"])
    PhotoScanner(photos, PhotoPreprocessor(), app.extensions["inktime_thumbnail_cache"]).scan("照片", root)
    with app.extensions["inktime_database"].session() as connection:
        photo_id = str(connection.execute("SELECT id FROM photos").fetchone()[0])
    settings = app.extensions["inktime_settings_repository"]
    settings.update("analysis.execution_mode", "disabled", changed_by="test", source_ip="test")
    plan = app.extensions["inktime_analysis_service"].build_plan(
        strategy="high_quality",
        provider_route=[],
        scoring_profile_id=str(app.extensions["inktime_scoring_repository"].current()["id"]),
    )
    monkeypatch.setattr(
        app.extensions["inktime_analysis_service"],
        "analyze_photo",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("disabled job must not analyze")),
    )
    monkeypatch.setattr(
        app.extensions["inktime_provider_service"],
        "build_router",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("disabled job must not build router")),
    )
    jobs = app.extensions["inktime_job_service"]
    job_id = jobs.create_analysis_job(
        name="frozen disabled",
        strategy="high_quality",
        settings={},
        created_by="tester",
        budget_limit=None,
        photo_ids=[photo_id],
        analysis_fingerprint=fingerprint(plan),
        analysis_spec=plan,
    )
    jobs.start(job_id)
    assert WorkerRunner(app).run_once() == 1
    item = app.extensions["inktime_job_repository"].list_items(job_id)[0]
    assert item["status"] == "failed"
    assert item["error_code"] == "ANALYSIS-DISABLED"
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM photo_analysis").fetchone()[0] == 0


def test_cloud_job_with_an_empty_frozen_route_fails_without_discovering_provider(app, tmp_path):
    app.extensions["inktime_settings_repository"].update(
        "analysis.ai_mode", "eligible", changed_by="test", source_ip="test"
    )
    app.extensions["inktime_settings_repository"].update(
        "analysis.execution_mode", "automatic_ai", changed_by="test", source_ip="127.0.0.1"
    )
    root = tmp_path / "photos"
    root.mkdir()
    Image.effect_noise((900, 600), 90).convert("RGB").save(root / "a.jpg")
    photos = PhotoRepository(app.extensions["inktime_database"])
    PhotoScanner(photos, PhotoPreprocessor(), app.extensions["inktime_thumbnail_cache"]).scan("照片", root)
    with app.extensions["inktime_database"].session() as connection:
        photo_id = str(connection.execute("SELECT id FROM photos").fetchone()[0])
        connection.execute("UPDATE photos SET eligible=1,exclusion_status='eligible' WHERE id=?", (photo_id,))
    analysis = app.extensions["inktime_analysis_service"]
    plan = analysis.build_plan(
        strategy="high_quality",
        provider_route=[],
        scoring_profile_id=str(app.extensions["inktime_scoring_repository"].current()["id"]),
    )
    jobs = app.extensions["inktime_job_service"]
    job_id = jobs.create_analysis_job(
        name="empty frozen route",
        strategy="high_quality",
        settings={},
        created_by="tester",
        budget_limit=None,
        photo_ids=[photo_id],
        analysis_fingerprint=fingerprint(plan),
        analysis_spec=plan,
    )
    jobs.start(job_id)
    assert WorkerRunner(app).run_once() == 1
    item = app.extensions["inktime_job_repository"].list_items(job_id)[0]
    assert item["status"] == "failed"
    with app.extensions["inktime_database"].session() as connection:
        error = connection.execute(
            "SELECT error_code,message FROM job_errors WHERE job_item_id=? ORDER BY id DESC LIMIT 1",
            (item["id"],),
        ).fetchone()
    assert error["error_code"] == "VLM-008"
    assert "尚未設定可用 Provider" in error["message"]


@pytest.mark.parametrize("disable_ai", [False, True])
def test_runner_uses_the_frozen_job_plan_after_settings_change(app, tmp_path, monkeypatch, disable_ai):
    root = tmp_path / "photos"
    root.mkdir()
    Image.effect_noise((900, 600), 100).convert("RGB").save(root / "a.jpg")
    photos = PhotoRepository(app.extensions["inktime_database"])
    PhotoScanner(photos, PhotoPreprocessor(), app.extensions["inktime_thumbnail_cache"]).scan("照片", root)
    with app.extensions["inktime_database"].session() as connection:
        photo_id = str(connection.execute("SELECT id FROM photos").fetchone()[0])
        connection.execute(
            "UPDATE photos SET eligible=1,exclusion_status='eligible',manual_override=0 WHERE id=?",
            (photo_id,),
        )
    settings = app.extensions["inktime_settings_repository"]
    settings.update("analysis.ai_mode", "eligible", changed_by="test", source_ip="127.0.0.1")
    analysis = app.extensions["inktime_analysis_service"]
    route = [
        {"provider_id": "frozen-provider", "display_name": "Frozen", "priority": 1, "config_revision": "v1"}
    ]
    plan = analysis.build_plan(
        strategy="high_quality",
        provider_route=route,
        scoring_profile_id=str(app.extensions["inktime_scoring_repository"].current()["id"]),
    )
    provider = FrozenPlanProvider()
    routed = []

    def build_router(snapshot, *, scoring_rules=None):
        routed.append((snapshot, scoring_rules))
        return provider

    monkeypatch.setattr(app.extensions["inktime_provider_service"], "build_router", build_router)
    job_service = app.extensions["inktime_job_service"]
    job_id = job_service.create_analysis_job(
        name="frozen plan",
        strategy="high_quality",
        settings={},
        created_by="tester",
        budget_limit=None,
        photo_ids=[photo_id],
        analysis_fingerprint=fingerprint(plan),
        analysis_spec=plan,
    )
    if disable_ai:
        settings.update("analysis.ai_mode", "off", changed_by="test", source_ip="127.0.0.1")
    settings.update("model.analysis_model", "changed-after-queue", changed_by="test", source_ip="127.0.0.1")
    job_service.start(job_id)

    assert WorkerRunner(app).run_once() == 1
    assert app.extensions["inktime_job_repository"].get(job_id)["status"] == "completed"
    assert routed == [(route, plan["scoring_rules"])]
    if disable_ai:
        assert not provider.calls
    else:
        assert provider.calls and provider.calls[0]["model"] == plan["model"]
    with app.extensions["inktime_database"].session() as connection:
        row = connection.execute(
            "SELECT analysis_fingerprint,analysis_spec_json FROM photo_analysis WHERE photo_id=? ORDER BY id DESC LIMIT 1",
            (photo_id,),
        ).fetchone()
    identity_plan = dict(plan)
    identity_plan.pop("caption_display_controls", None)
    identity_plan.pop("repair_policy", None)
    assert row["analysis_fingerprint"] == fingerprint(identity_plan)
    assert json.loads(row["analysis_spec_json"]) == plan


def test_drain_worker_exits_after_current_queue(app):
    repository = app.extensions["inktime_job_repository"]
    job_id = repository.create_maintenance(kind="cleanup", name="快取清理", settings={}, created_by="tester")
    app.extensions["inktime_job_service"].start(job_id)
    assert WorkerRunner(app).run_drain() == 1
    assert repository.get(job_id)["status"] == "completed"


@pytest.mark.parametrize("raw_settings", ['{"concurrency": {}}', '[]', 'null', '{broken'])
def test_invalid_persisted_settings_do_not_starve_healthy_work(app, raw_settings):
    repository = app.extensions["inktime_job_repository"]
    bad = repository.create_maintenance(
        kind="cleanup", name="invalid legacy settings", settings={"concurrency": {}}, created_by="tester"
    )
    good = repository.create_maintenance(kind="cleanup", name="healthy", settings={}, created_by="tester")
    for job_id in (bad, good):
        app.extensions["inktime_job_service"].start(job_id)
    with app.extensions["inktime_database"].transaction() as connection:
        connection.execute("UPDATE jobs SET settings_json=? WHERE id=?", (raw_settings, bad))
    assert WorkerRunner(app).run_once() == 1
    assert repository.get(bad)["status"] == "failed"
    assert repository.get(bad)["completed_at"]
    assert repository.get(bad)["failed_items"] == 1
    assert repository.list_items(bad)[0]["error_code"] == "JOB-001"
    assert repository.get(good)["status"] == "completed"
    assert WorkerRunner(app).run_once() == 0


def test_invalid_settings_quarantine_preserves_running_item_ownership(app):
    repository = app.extensions["inktime_job_repository"]
    job_id = repository.create_maintenance(kind="cleanup", name="owned", settings={}, created_by="tester")
    app.extensions["inktime_job_service"].start(job_id)
    item = repository.claim(job_id, "existing-worker", 1)[0]
    assert repository.fail_invalid_settings(job_id) is False
    retained = repository.list_items(job_id)[0]
    assert retained["id"] == item["id"]
    assert retained["worker_id"] == "existing-worker"
    assert retained["status"] == "running"


def test_scan_requested_by_ui_runs_as_background_job(client, app, tmp_path):
    from tests.conftest import create_admin, csrf, login

    root = app.extensions["inktime_runtime_config"].photo_dir / "ui-photos"
    root.mkdir(parents=True)
    Image.new("RGB", (100, 80), "green").save(root / "new.jpg")
    create_admin(app)
    login(client)
    response = client.post(
        "/api/v1/maintenance/scan",
        json={"library_name": "NAS", "root_path": str(root), "build_thumbnails": True},
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert response.status_code == 202
    job_id = response.get_json()["id"]
    assert app.extensions["inktime_job_repository"].get(job_id)["status"] == "running"
    WorkerRunner(app).run_once()
    assert app.extensions["inktime_job_repository"].get(job_id)["status"] == "completed"
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 1


def test_release_requested_by_ui_runs_as_background_job(client, app, monkeypatch):
    from tests.conftest import create_admin, csrf, login

    published = []

    def publish(photo_ids, created_by):
        published.append((photo_ids, created_by))
        return {"release_id": "test-release"}

    monkeypatch.setattr(app.extensions["inktime_render_service"], "publish", publish)
    create_admin(app)
    login(client)
    response = client.post(
        "/api/v1/releases",
        json={},
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert response.status_code == 202
    job_id = response.get_json()["id"]
    WorkerRunner(app).run_once()
    assert app.extensions["inktime_job_repository"].get(job_id)["status"] == "completed"
    assert published and published[0][0] == []


@pytest.mark.parametrize("mode,has_content", [("photo_only", True), ("photo_caption", False)])
def test_virtual_display_inbox_scans_and_previews_without_provider_or_formal_release(
    client, app, tmp_path, mode, has_content,
):
    from tests.conftest import create_admin, csrf, login

    root = tmp_path / "simulation-photos"
    root.mkdir()
    Image.effect_noise((800, 480), 100).convert("RGB").save(root / "receiver-test.png")
    app.config["INKTIME_PHOTO_DIR"] = root
    create_admin(app)
    login(client)

    publisher = app.extensions["inktime_release_publisher"]
    settings = app.extensions["inktime_settings_repository"]
    settings.update("render.content_mode", mode, changed_by="test", source_ip="test")
    settings.update("render.profile", "safe_4c", changed_by="test", source_ip="test")
    old_release = publisher.publish(
        [("formal", Image.new("RGB", (480, 800), "gold"))],
        profile_key="safe_4c", dither="none", color_distance="rgb", dither_strength=0,
    )
    old_release_id = old_release["release_id"]
    pointers = publisher.pointer_snapshot(["safe_4c"])

    response = client.post(
        "/api/v1/maintenance/virtual-display",
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert response.status_code == 202
    job_id = response.json["id"]
    assert response.json["receiver_url"] == f"/virtual-display?job_id={job_id}"
    assert client.get(response.json["receiver_url"]).status_code == 200
    assert client.get(response.json["detail_url"]).status_code == 200
    manifest_url = f"/api/v1/virtual-display/manifest?job_id={job_id}"
    pending = client.get(manifest_url)
    assert pending.status_code == 202
    assert pending.json["preview_status"] == "pending"
    assert "release_id" not in pending.json

    assert WorkerRunner(app).run_once() == 1
    job = app.extensions["inktime_job_repository"].get(job_id)
    assert job["status"] == "completed"
    assert publisher.pointer_snapshot(["safe_4c"]) == pointers
    formal = client.get("/api/v1/virtual-display/manifest?profile=safe_4c")
    assert formal.json["release_id"] == old_release_id

    manifest = client.get(manifest_url)
    assert manifest.status_code == 200
    with app.extensions["inktime_database"].session() as connection:
        item = connection.execute("SELECT result_json,attempts FROM job_items WHERE job_id=?", (job_id,)).fetchone()
        assert connection.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0] == 0
        for table in ("releases", "display_history", "photo_selection_runs", "device_render_releases"):
            assert connection.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] == 0  # noqa: S608
    result = json.loads(item["result_json"])
    if has_content:
        release_id = result["preview_release_id"]
        assert release_id == manifest.json["release_id"] != old_release_id
        assert not (publisher.root / release_id).exists()
        entry = manifest.json["files"][0]
        assert entry["sha256"] != old_release["files"][0]["sha256"]
        payload = client.get(manifest.json["download_base_url"] + entry["name"])
        assert payload.status_code == 200
        assert sha256(payload.data).hexdigest() == entry["sha256"]
        assert len(payload.data) == 96_000
        store = app.extensions["inktime_virtual_preview_store"]
        archived_dir = store.release_directory(release_id)
        os.utime(archived_dir, (1, 1))
        assert client.get(manifest_url).status_code == 410
        assert store.cleanup() == 1
        assert not archived_dir.exists()
        assert publisher.pointer_snapshot(["safe_4c"]) == pointers
    else:
        assert result["outcome"] == "no_content"
        assert manifest.json["preview_status"] == "no_content"
        assert "v6 AI 安全分析" in manifest.json["message"]
        assert "release_id" not in manifest.json
        assert "掃描完成，但這次沒有產生虛擬畫面" in client.get(response.json["detail_url"]).text
    assert item["attempts"] == 1
    assert WorkerRunner(app).run_once() == 0


def test_worker_isolates_setup_failure_and_throttles_only_that_job(app, monkeypatch):
    import inktime.app.workers.runner as module

    repository = app.extensions["inktime_job_repository"]
    ids = []
    for label in ("bad", "good"):
        job_id = repository.create_maintenance(
            kind="cleanup", name=label, settings={"label": label}, created_by="tester"
        )
        app.extensions["inktime_job_service"].start(job_id)
        ids.append(job_id)
    original = module.validate_worker_settings
    attempts = []

    def validate(settings):
        if settings.get("label") == "bad":
            attempts.append(1)
            raise RuntimeError("transient setup failure")
        return original(settings)

    monkeypatch.setattr(module, "validate_worker_settings", validate)
    runner = WorkerRunner(app)
    assert runner.run_once() == 1
    assert repository.get(ids[1])["status"] == "completed"
    assert runner.current is None
    assert runner.run_once() == 0
    assert len(attempts) == 1
    with pytest.raises(RuntimeError, match="transient setup"):
        runner.run_once(only_job_id=ids[0])
    monkeypatch.setattr(module, "validate_worker_settings", original)
    assert runner.run_once(only_job_id=ids[0]) == 1


@pytest.mark.parametrize("status", ["paused", "budget_exceeded"])
def test_preview_capacity_includes_resumable_jobs(app, status):
    from inktime.app.repositories.jobs import PreviewCapacityError

    jobs = app.extensions["inktime_job_repository"]
    options = dict(kind="render_preview", name="preview", settings={}, created_by="tester",
                   priority=6, per_user_limit=1, system_limit=1)
    first = jobs.create_maintenance_with_capacity(**options)
    with app.extensions["inktime_database"].transaction() as connection:
        connection.execute("UPDATE jobs SET status=? WHERE id=?", (status, first))
    assert jobs.active_count("render_preview", created_by="tester") == 1
    with pytest.raises(PreviewCapacityError, match="user"):
        jobs.create_maintenance_with_capacity(**options)
    with pytest.raises(PreviewCapacityError, match="system"):
        jobs.create_maintenance_with_capacity(**{**options, "created_by": "other"})


def test_analysis_snapshot_mismatch_rolls_back_job_and_items(app, tmp_path):
    photo_ids = _prepare_photos(app, tmp_path, count=2)
    jobs = app.extensions["inktime_job_repository"]
    with app.extensions["inktime_database"].session() as connection:
        expected = dict(connection.execute("SELECT id,sha256 FROM photos"))
        before = connection.execute("SELECT COUNT(*) FROM job_items").fetchone()[0]
    expected[photo_ids[-1]] = "0" * 64
    with pytest.raises(ValueError, match="IMG-CHANGED"):
        jobs.create(name="changed snapshot", strategy="single", settings={}, created_by="tester",
                    photo_ids=photo_ids, expected_hashes=expected)
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM job_items").fetchone()[0] == before
        assert connection.execute("SELECT 1 FROM jobs WHERE name='changed snapshot'").fetchone() is None
